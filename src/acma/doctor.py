"""Read-only host preflight. Unknown information must never count as a pass."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[2]
GIB = 1024**3


def probe(argv: list[str]) -> dict:
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "unknown", "error": type(exc).__name__}
    if result.returncode:
        return {
            "status": "unknown",
            "exit_code": result.returncode,
            "error": result.stderr.strip()[:400],
        }
    return {"status": "observed", "value": result.stdout.strip()}


def sysctl_value(key: str) -> dict:
    return probe(["/usr/sbin/sysctl", "-n", key])


def windows_inventory() -> dict:
    result = probe(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "$s=Get-CimInstance Win32_ComputerSystem; "
        "$c=Get-CimInstance Win32_Processor | Select-Object -First 1; "
        "[pscustomobject]@{memory_bytes=$s.TotalPhysicalMemory; "
        "logical_cpus=$s.NumberOfLogicalProcessors; hypervisor_present=$s.HypervisorPresent; "
        "firmware_virtualization=$c.VirtualizationFirmwareEnabled; "
        "slat=$c.SecondLevelAddressTranslationExtensions; "
        "hyper_v_module=[bool](Get-Module -ListAvailable Hyper-V)} | ConvertTo-Json -Compress"])
    if result["status"] != "observed":
        return {"inventory": result}
    try:
        info = json.loads(result["value"])
        if not isinstance(info, dict):
            raise ValueError("Expected object")
    except (ValueError, TypeError):
        return {"inventory": {"status": "unknown", "error": "invalid_json"}}
    # An active hypervisor may mask CPU virtualization flags. Do not report
    # firmware disabled solely from those flags in that situation.
    supported = info.get("hypervisor_present") is True or (
        info.get("firmware_virtualization") is True and info.get("slat") is True)
    info["hypervisor_support"] = {
        "status": "observed" if supported else "unknown",
        "value": "1" if supported else None,
    }
    return info


def report_timestamp(zone: str) -> str:
    try:
        tz = ZoneInfo(zone)
    except ZoneInfoNotFoundError:
        # Windows Python need not ship an IANA database. Keep the current
        # project timezone usable without installing third-party packages.
        if zone != "Asia/Shanghai":
            raise
        tz = timezone(timedelta(hours=8), name="Asia/Shanghai")
    return datetime.now(tz).isoformat()


def disk_details(path: Path) -> dict:
    usage = shutil.disk_usage(path)
    result = {
        "path": str(path),
        "total_gib": round(usage.total / GIB, 2),
        "free_gib": round(usage.free / GIB, 2),
        "free_bytes": usage.free,
        "filesystem_metadata": {"status": "unknown"},
    }
    if platform.system() == "Darwin":
        # diskutil accepts a mount point/device, not an arbitrary project folder.
        mount_probe = probe(["/bin/df", "-P", str(path)])
        mount = str(path)
        if mount_probe["status"] == "observed":
            fields = mount_probe["value"].splitlines()[-1].split(None, 5)
            if len(fields) == 6:
                mount = fields[5]
        raw = probe(["/usr/sbin/diskutil", "info", "-plist", mount])
        if raw["status"] == "observed":
            try:
                info = plistlib.loads(raw["value"].encode())
                allowed = ("FilesystemType", "FilesystemName", "Writable", "MountPoint")
                result["filesystem_metadata"] = {
                    "status": "observed", **{k: info[k] for k in allowed if k in info}
                }
            except (ValueError, plistlib.InvalidFileException):
                result["filesystem_metadata"] = {"status": "unknown", "error": "invalid_plist"}
        else:
            result["filesystem_metadata"] = raw
    return result


def evaluate(storage: dict, required_gib: int, hardware: dict, tools: dict) -> list[dict]:
    space_ok = storage["free_bytes"] >= required_gib * GIB
    writable = storage["filesystem_metadata"].get("Writable")
    hv = hardware.get("hypervisor_support", {})
    vm_tool = any(tools.get(name) for name in ("qemu-system-x86_64", "utmctl", "vmrun", "VBoxManage", "prlctl", "hyper_v_module"))
    return [
        {"id": "storage_capacity", "status": "pass" if space_ok else "fail",
         "detail": f"free={storage['free_gib']} GiB, project_floor={required_gib} GiB"},
        {"id": "storage_writable", "status": "pass" if writable is True else "fail" if writable is False else "unknown",
         "detail": "Read-only metadata observation; no test file was written."},
        {"id": "hardware_virtualization", "status": "pass" if hv.get("status") == "observed" and hv.get("value") == "1" else "unknown",
         "detail": "Host capability only; actual accelerated VM boot remains unverified."},
        {"id": "vm_runtime_installed", "status": "pass" if vm_tool else "fail",
         "detail": "Tool/module discovery only; management permission and boot compatibility are unverified."},
    ]


def collect(storage_path: Path, config: dict) -> dict:
    hardware = {}
    if platform.system() == "Windows":
        hardware = windows_inventory()
    if platform.system() == "Darwin":
        for name, key in {
            "reported_model": "hw.model", "memory_bytes": "hw.memsize",
            "logical_cpus": "hw.ncpu", "hypervisor_support": "kern.hv_support",
            "cpu_brand": "machdep.cpu.brand_string",
        }.items():
            hardware[name] = sysctl_value(key)
    tool_names = (
        "git", "python", "python3", "uv", "brew", "qemu-system-x86_64", "qemu-img",
        "utmctl", "vmrun", "VBoxManage", "prlctl", "docker", "lume", "cua-driver",
    )
    tools = {name: shutil.which(name) for name in tool_names}
    if platform.system() == "Windows":
        tools["hyper_v_module"] = hardware.get("hyper_v_module", False)
    locations = {
        "utmctl": "/Applications/UTM.app/Contents/MacOS/utmctl",
        "vmrun": "/Applications/VMware Fusion.app/Contents/Library/vmrun",
    } if platform.system() == "Darwin" else {}
    if platform.system() == "Windows":
        locations = {
            "vmrun": "C:/Program Files (x86)/VMware/VMware Workstation/vmrun.exe",
            "VBoxManage": "C:/Program Files/Oracle/VirtualBox/VBoxManage.exe",
        }
    for name, location in locations.items():
        if not tools[name] and Path(location).is_file():
            tools[name] = location
    storage = disk_details(storage_path)
    gates = evaluate(storage, config["storage"]["minimum_free_gib"], hardware, tools)
    volumes = []
    if Path("/Volumes").is_dir():
        for path in sorted(Path("/Volumes").iterdir()):
            if path.is_dir() and not path.is_symlink():
                try:
                    volumes.append(disk_details(path))
                except OSError as exc:
                    volumes.append({"path": str(path), "status": "unknown", "error": type(exc).__name__})
    return {
        "schema_version": 1,
        "recorded_at": report_timestamp(config["timezone"]),
        "scope": "host_preflight_only",
        "host": {"system": platform.system(), "release": platform.release(),
                 "architecture": platform.machine(), "python": platform.python_version(),
                 "macos": platform.mac_ver()[0], "hardware": hardware},
        "storage": storage, "other_volumes": volumes, "tools": tools, "gates": gates,
        "preflight_ready": all(item["status"] == "pass" for item in gates),
        "p0_status": "in_progress",
        "guest_evidence": {"created": None, "boot": "not_inspected_by_host_preflight", "screenshot": "not_verified",
                           "keyboard_mouse_drag": "not_verified", "guest_command": "not_verified"},
        "note": "Read-only host preflight is not P0 acceptance. No guest command or desktop action was executed.",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ACMA P0 只读环境预检")
    parser.add_argument("--storage-path", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--require-ready", action="store_true")
    args = parser.parse_args(argv)
    if not args.storage_path.is_dir():
        parser.error("storage-path 必须是已存在的目录；不会自动创建或写入该位置")
    with (ROOT / "configs/project.toml").open("rb") as handle:
        config = tomllib.load(handle)
    report = collect(args.storage_path.resolve(), config)
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        output = args.output.resolve()
        if not output.is_relative_to(ROOT / "artifacts"):
            parser.error("报告只能写入本工程 artifacts 目录")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(payload, encoding="utf-8")
        print(f"报告：{output}")
    else:
        print(payload, end="")
    for gate in report["gates"]:
        print(f"{gate['status'].upper():7} {gate['id']}: {gate['detail']}", file=sys.stderr)
    return 2 if args.require_ready and not report["preflight_ready"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
