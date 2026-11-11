"""Recovery must reject wrong identities, missing evidence and repeated actions."""
import json
from pathlib import Path
import platform
import shutil
import subprocess
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(platform.system() == "Windows" and shutil.which("pwsh"), "Windows required")
class RecoveryGuardTests(unittest.TestCase):
    def reject(self, modify, message):
        run_id = uuid.uuid4().hex[:12]
        folder = ROOT / "artifacts/p0" / ("recovery-" + run_id)
        folder.mkdir(parents=True)
        path = folder / "state.json"
        state = {"run_id": run_id, "vm_id": "00000000-0000-0000-0000-000000000001",
                 "vm_name": "ACMA", "marker_verified": True, "actions": {}}
        modify(state)
        original = json.dumps(state).encode()
        path.write_bytes(original)
        try:
            result = subprocess.run(
                [shutil.which("pwsh"), "-NoProfile", "-File",
                 str(ROOT / "scripts/restore_p0_checkpoint.ps1"),
                 "-RunId", run_id, "-Phase", "RestoreAndStart"],
                capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(message.encode(), result.stdout + result.stderr)
            self.assertEqual(path.read_bytes(), original)
        finally:
            path.unlink()
            folder.rmdir()

    def test_wrong_vm_cannot_reach_management_api(self):
        self.reject(lambda s: s.update(vm_id="not-acma"), "Run/VM identity mismatch")

    def test_restore_requires_marker_evidence(self):
        self.reject(lambda s: s.update(marker_verified=False), "Observed marker evidence required")

    def test_unknown_previous_restore_is_not_repeated(self):
        self.reject(lambda s: s["actions"].update(RestoreAndStart={"status": "unknown"}),
                    "Action already journaled")
