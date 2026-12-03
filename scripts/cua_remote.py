"""Pinned SSH transport to the registered ACMA guest; never a local task runner."""
from __future__ import annotations

import argparse
import base64
import ipaddress
import json
from pathlib import Path
import subprocess
import sys
import uuid
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT/'src') not in sys.path:sys.path.insert(0,str(ROOT/'src'))
from acma.vm_binding import current as vm_binding
_binding=vm_binding()
PRIVATE = Path(_binding['connection_directory'])
ARTIFACTS = ROOT / "artifacts" / "p1" / "connection"
VM_ID = _binding['vm_id']
ALIAS = "acma-"+VM_ID.lower()
CONTROLLER_OWNS_INPUT = False


def check_input_owner(operation, tool):
    """Legacy probes may read, but may not compete with the unified worker."""
    readonly = {"list_apps", "list_windows", "get_window_state", "get_desktop_state", "get_screen_size", "get_cursor_position", "health_report", "get_accessibility_tree", "verify_state", "list_sessions", "get_session"}
    mutates = operation in {"command_start", "command_cancel", "configure_driver", "maintenance_start"} or (operation == "cua" and tool not in readonly)
    if not mutates or CONTROLLER_OWNS_INPUT or sys.platform != "win32":
        return
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenMutexW.argtypes = [ctypes.c_uint, ctypes.c_bool, ctypes.c_wchar_p]
    kernel.OpenMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenMutexW(0x00100000, False, "Local\\ACMA-P1-input-" + VM_ID)
    if handle:
        kernel.CloseHandle(handle)
        raise ValueError("Unified controller owns this VM; submit through its queue instead of a legacy probe")


def load_connection(path: Path = PRIVATE / "connection.json") -> dict:
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if config.get("status") != "pinned":
        raise ValueError("Guest bootstrap report and SSH host-key pin are required")
    if config.get("vm_id") != VM_ID or config.get("user") != _binding['guest_user']:
        raise ValueError("Unregistered VM/user")
    if config.get("computer") != _binding['guest_computer'] or not config.get("user_sid", "").startswith("S-1-5-21-"):
        raise ValueError("Guest identity not pinned")
    address = ipaddress.ip_address(config["address"])
    if address.version != 4 or not address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast:
        raise ValueError("Guest must have a private, nonlocal IPv4 address")
    if str(address) == config.get("host_address"):
        raise ValueError("Host task execution refused")
    for key in ("key", "known_hosts", "ssh_config"):
        candidate = Path(config[key]).resolve()
        if not candidate.is_relative_to(PRIVATE.resolve()) or not candidate.is_file():
            raise ValueError(f"Missing or unregistered local SSH material: {key}")
    known = Path(config["known_hosts"]).read_text(encoding="utf-8").strip()
    if known != f"{ALIAS} {config['host_key']}":
        raise ValueError("SSH host-key pin does not match connection binding")
    return config


def validate_reply(config: dict, request_id: str, reply: dict) -> None:
    if reply.get("request_id") != request_id:
        raise ValueError("Mismatched response request ID")
    if reply.get("error"):
        raise ValueError("Guest bridge refused or failed: " + str(reply["error"]))
    for key in ("vm_id", "computer", "user_sid"):
        if reply.get(key) != config[key]:
            raise ValueError("Guest response identity mismatch: " + key)


def is_launch_preflight_refusal(config,request_id,reply):
    return (isinstance(reply,dict) and all(reply.get(k)==v for k,v in
        [('request_id',request_id),*[(k,config[k]) for k in ('vm_id','computer','user_sid')]])
        and reply.get('launch_failure_protocol')=='preflight-v1' and reply.get('phase')=='launch_preflight'
        and reply.get('code')=='launch_preflight_failed' and reply.get('dispatched') is False
        and reply.get('outcome')=='rejected_before_dispatch' and isinstance(reply.get('error'),str))


def ssh_argv(config: dict) -> list[str]:
    return [
        "ssh.exe", "-F", config["ssh_config"], "-T", "-i", config["key"],
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "ForwardAgent=no", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectionAttempts=1", "-o", "ConnectTimeout=5",
        "-o", f"HostKeyAlias={ALIAS}",
        # OpenSSH parses this option as a list of paths after argv decoding.
        # Preserve a username containing spaces as one path in that parser too.
        "-o", f'UserKnownHostsFile="{Path(config["known_hosts"]).as_posix()}"',
        "-l", config["user"], config["address"],
    ]


def request(config: dict, operation: str, tool: str | None = None, arguments: dict | None = None,
            *, health_timeout: float | None = None) -> dict:
    if operation not in ("health", "cua", "read_test_file", "configure_driver", "command_capabilities", "command_start", "command_status", "command_cancel", "maintenance_start"):
        raise ValueError("No local shell or arbitrary transport operation")
    if health_timeout is not None and (operation != 'health' or not 1 <= health_timeout <= 10):
        raise ValueError('Short discovery timeout is only permitted for read-only health')
    check_input_owner(operation, tool)
    if operation == "cua" and (not isinstance(arguments, dict) or not tool or not tool.replace("_", "").isalpha()):
        raise ValueError("Cua tool and object arguments required")
    request_id = uuid.uuid4().hex
    payload = {"request_id": request_id, "vm_id": VM_ID, "op": operation}
    if operation == "cua":
        payload.update(tool=tool, arguments=arguments)
        # Trusted controller configuration, never a model-supplied tool argument.
        from acma.application_policy import load_policy
        payload['application_policy']=load_policy()
    elif operation == "read_test_file":
        if not isinstance(arguments, dict) or not isinstance(arguments.get("path"), str):
            raise ValueError("Guest test-file path required")
        payload["path"] = arguments["path"]
    elif operation in {"command_start","command_status","command_cancel"}:
        if not isinstance(arguments, dict):
            raise ValueError("Command arguments required")
        payload["arguments"] = arguments
    elif operation=='maintenance_start':
        import re
        if not isinstance(arguments,dict) or set(arguments)!={'install_id'} or not re.fullmatch('[a-f0-9]{32}',str(arguments['install_id'])):raise ValueError('Fixed installation ID required')
        payload['install_id']=arguments['install_id']
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    audit = {"request_id": request_id, "vm_id": VM_ID, "operation": operation, "tool": tool,
             "started_at": datetime.now(timezone.utc).isoformat(), "state": "dispatching"}
    audit_path = ARTIFACTS / f"{request_id}.audit.json"
    audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        result = subprocess.run(ssh_argv(config), input=json.dumps(payload, ensure_ascii=False) + "\n",
                                capture_output=True, text=True, encoding="utf-8", errors="strict",
                                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                                timeout=health_timeout if health_timeout is not None else 120 if operation == "configure_driver" else 40)
        if len(result.stdout) > 17_000_000:
            raise ValueError("Oversize response; reconcile before another action")
        if result.returncode:
            try:failure=json.loads(result.stdout)
            except (ValueError,TypeError):failure=None
            if operation=='command_start' and isinstance(failure,dict) and failure.get('request_id')==request_id and all(failure.get(k)==config.get(k) for k in ('vm_id','computer','user_sid')) and failure.get('command_failure_protocol')=='v2' and failure.get('phase')=='command_preflight' and failure.get('code')=='command_preflight_failed' and failure.get('dispatched') is False:
                response_path=ARTIFACTS/f'{request_id}.response.json';response_path.write_text(json.dumps(failure,ensure_ascii=False,indent=2),encoding='utf-8')
                audit.update(state='rejected_before_dispatch',response_file=str(response_path),error_code=failure['code'])
                return {**failure,'response_file':str(response_path)}
            if operation=='cua' and tool=='launch_app' and is_launch_preflight_refusal(config,request_id,failure):
                response_path=ARTIFACTS/f"{request_id}.response.json"
                response_path.write_text(json.dumps(failure,ensure_ascii=False,indent=2),encoding='utf-8')
                audit.update(state='rejected_before_dispatch',response_file=str(response_path),error_code=failure['code'])
                return {**failure,'response_file':str(response_path)}
            raise ValueError(f"SSH/guest exit {result.returncode}: {result.stderr[:1000]} {result.stdout[:1000]}")
        reply = json.loads(result.stdout)
        validate_reply(config, request_id, reply)
        response_path = ARTIFACTS / f"{request_id}.response.json"
        response_path.write_text(json.dumps(reply, ensure_ascii=False, indent=2), encoding="utf-8")
        # This is transport completion, never desktop-action acceptance.
        audit.update(state="response_received", guest_exit_code=reply.get("exit_code"), response_file=str(response_path))
        return {**reply, "request_id": request_id, "response_file": str(response_path)}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        audit.update(state="failed_or_unknown_no_retry", error=str(exc))
        raise
    finally:
        audit["finished_at"] = datetime.now(timezone.utc).isoformat()
        audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")


def pin_report(path: Path) -> dict:
    report = json.loads(path.read_text(encoding="utf-8-sig"))
    if report.get("completed") is not True or report.get("vm_id") != VM_ID or report.get("computer") != _binding['guest_computer']:
        raise ValueError("Incomplete or wrong-guest setup report")
    inventory = json.loads((ROOT / "artifacts/p1/cua/vm-inventory.json").read_text(encoding="utf-8-sig"))
    if inventory["vm"]["Id"].lower() != VM_ID.lower() or inventory["vm"]["Name"] != _binding['vm_name']:
        raise ValueError("Hyper-V inventory binding mismatch")
    observed = {ip for adapter in inventory["network"] for ip in adapter["IPAddresses"]}
    candidates = [ip for ip in report["guest_ipv4"] if ip in observed and ":" not in ip]
    if len(candidates) != 1:
        raise ValueError("Guest address does not uniquely match fixed-VM inventory")
    parts = report["ssh_host_public_key"].split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519" or len(base64.b64decode(parts[1], validate=True)) != 51:
        raise ValueError("Invalid guest SSH host key")
    host_key = " ".join(parts[:2])
    destination = PRIVATE / "connection.json"
    if destination.exists():
        previous = json.loads(destination.read_text(encoding="utf-8-sig"))
        if previous.get("host_key") != host_key or previous.get("user_sid") != report["user_sid"]:
            raise ValueError("Pinned identity changed; do not silently replace")
    PRIVATE.mkdir(parents=True, exist_ok=True)
    known = PRIVATE / "known_hosts"
    known.write_text(f"{ALIAS} {host_key}\n", encoding="utf-8")
    ssh_config = PRIVATE / "ssh_config"
    ssh_config.write_text("# ACMA isolated SSH client configuration\n", encoding="utf-8")
    config = {"status": "pinned", "vm_id": VM_ID, "computer": report["computer"], "user_sid": report["user_sid"],
              "address": candidates[0], "host_address": report["host_address"], "user": _binding['guest_user'], "host_key": host_key,
              "key": str(PRIVATE / "id_ed25519"), "known_hosts": str(known), "ssh_config": str(ssh_config)}
    destination.write_text(json.dumps(config, indent=2), encoding="utf-8")
    load_connection(destination)
    return {"status": "pinned", "address": config["address"], "computer": config["computer"]}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("health")
    commands.add_parser("configure-driver")
    read = commands.add_parser("read-file")
    read.add_argument("path")
    call = commands.add_parser("call")
    call.add_argument("tool")
    call.add_argument("--arguments-file", type=Path, required=True)
    pin = commands.add_parser("pin")
    pin.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "pin":
            result = pin_report(args.report)
        else:
            config = load_connection()
            if args.command == "health":
                result = request(config, "health")
            elif args.command == "configure-driver":
                result = request(config, "configure_driver")
            elif args.command == "read-file":
                result = request(config, "read_test_file", arguments={"path": args.path})
            else:
                arguments = json.loads(args.arguments_file.read_text(encoding="utf-8-sig"))
                result = request(config, "cua", args.tool, arguments)
            # Do not dump images or entire UI trees into the terminal.
            result = {k: v for k, v in result.items() if k not in ("stdout", "stderr")}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("exit_code", 0) == 0 else 2
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        print(json.dumps({"error": str(exc), "automatic_retry": False}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
