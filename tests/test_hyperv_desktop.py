"""Reject unsafe plans before privilege checks or any virtualization API call."""
import json
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(platform.system() == "Windows" and shutil.which("pwsh"), "Windows PowerShell host required")
class DesktopPlanBoundaryTests(unittest.TestCase):
    def reject(self, action, expected, vm_id="00000000-0000-0000-0000-000000000001"):
        (ROOT / 'artifacts/p0').mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", dir=ROOT / "artifacts/p0",
                                         encoding="utf-8", delete=False) as handle:
            json.dump({"vm_id": vm_id, "vm_name": "ACMA", "actions": [action]}, handle)
            path = Path(handle.name)
        try:
            result = subprocess.run(
                [shutil.which("pwsh"), "-NoProfile", "-File", str(ROOT / "scripts/hyperv_desktop.ps1"),
                 "-PlanPath", str(path)], capture_output=True, timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(expected.encode(), result.stderr + result.stdout)
            self.assertFalse(path.with_suffix(".result.json").exists())
        finally:
            path.unlink()

    def test_unregistered_vm_is_rejected_before_access(self):
        self.reject({"op": "key", "code": 13}, "Unregistered VM target", "not-acma")

    def test_coordinates_cannot_target_host_or_outside_guest(self):
        self.reject({"op": "move", "x": 1024, "y": 0}, "Coordinates outside baseline")

    def test_unknown_actions_are_rejected(self):
        self.reject({"op": "host-command"}, "Unknown action")

    def test_large_text_is_rejected_before_send(self):
        self.reject({"op": "text", "text": "a" * 257}, "Text exceeds")

    def test_invalid_fault_injection_does_not_send_input(self):
        self.reject({"op": "drag", "x": 0, "y": 0, "to_x": 1, "to_y": 1,
                     "interrupt_after_step": 0}, "Invalid P0 drag fault point")
