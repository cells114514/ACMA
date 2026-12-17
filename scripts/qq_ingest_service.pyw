import contextlib
from pathlib import Path
import sys
import ipaddress
import os
import subprocess
import time
import traceback


def switch_address():
    exe = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    command = ("Get-NetIPAddress -InterfaceAlias 'vEthernet (Default Switch)' "
               "-AddressFamily IPv4 -AddressState Preferred -ErrorAction SilentlyContinue | "
               "Select-Object -ExpandProperty IPAddress")
    for attempt in range(6):
        if attempt:
            time.sleep(5)
        result = subprocess.run([str(exe), '-NoProfile', '-NonInteractive', '-Command', command],
                                capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        addresses = result.stdout.split()
        if result.returncode == 0 and len(addresses) == 1:
            address = ipaddress.IPv4Address(addresses[0].decode('ascii'))
            if any(address in ipaddress.ip_network(cidr) for cidr in
                   ('172.16.0.0/12', '192.168.0.0/16', '10.0.0.0/8')):
                return str(address)
    raise RuntimeError('No unique private Default Switch IPv4 address')


def main() -> int:
    repo = Path(__file__).resolve().parents[1]
    log = repo / "runtime" / "qq-ingest" / "service.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(repo / "src"))
    with log.open("a", encoding="utf-8", buffering=1) as stream:
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            try:
                from acma.qq_ingest import main as run_receiver

                if '--default-switch' in sys.argv:
                    if '--host' in sys.argv:
                        raise ValueError('Conflicting bind options')
                    sys.argv.remove('--default-switch')
                    sys.argv.extend(['--host', switch_address()])
                return run_receiver()
            except Exception:
                traceback.print_exc()
                return 1


if __name__ == "__main__":
    raise SystemExit(main())
