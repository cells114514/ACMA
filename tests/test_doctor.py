import sys
from pathlib import Path
import plistlib
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from acma.doctor import GIB, disk_details, evaluate, probe, windows_inventory, report_timestamp
from zoneinfo import ZoneInfoNotFoundError


class DoctorBoundaryTests(unittest.TestCase):
    def test_active_windows_hypervisor_overrides_masked_cpu_flags(self):
        with patch("acma.doctor.probe", return_value={"status": "observed", "value":
                '{"hypervisor_present":true,"firmware_virtualization":false,"slat":false}'}):
            self.assertEqual(windows_inventory()["hypervisor_support"]["value"], "1")

    def test_windows_denied_inventory_stays_unknown(self):
        with patch("acma.doctor.probe", return_value={"status": "unknown"}):
            self.assertNotIn("hypervisor_support", windows_inventory())

    def test_windows_timezone_without_iana_database(self):
        with patch("acma.doctor.ZoneInfo", side_effect=ZoneInfoNotFoundError):
            self.assertTrue(report_timestamp("Asia/Shanghai").endswith("+08:00"))

    def test_disk_probe_resolves_mount_with_spaces(self):
        metadata = plistlib.dumps({"Writable": True, "FilesystemType": "apfs"}).decode()
        replies = [
            {"status": "observed", "value": "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/disk9 100 20 80 20% /Volumes/VM Data"},
            {"status": "observed", "value": metadata},
        ]
        with patch("acma.doctor.platform.system", return_value="Darwin"), \
             patch("acma.doctor.shutil.disk_usage", return_value=SimpleNamespace(total=200*GIB, free=150*GIB)), \
             patch("acma.doctor.probe", side_effect=replies) as mock:
            result = disk_details(Path("/Volumes/VM Data/project"))
        self.assertEqual(mock.call_args.args[0][-1], "/Volumes/VM Data")
        self.assertTrue(result["filesystem_metadata"]["Writable"])

    def test_denied_probe_never_becomes_observed(self):
        denied = subprocess.CompletedProcess(["sysctl"], 1, "", "Operation not permitted")
        with patch("acma.doctor.subprocess.run", return_value=denied):
            result = probe(["/usr/sbin/sysctl", "-n", "kern.hv_support"])
        self.assertEqual(result["status"], "unknown")
        self.assertNotIn("value", result)

    def test_large_read_only_disk_fails_writability(self):
        disk = {"free_bytes": 200 * GIB, "free_gib": 200,
                "filesystem_metadata": {"Writable": False}}
        gates = {g["id"]: g for g in evaluate(disk, 110, {}, {})}
        self.assertEqual(gates["storage_capacity"]["status"], "pass")
        self.assertEqual(gates["storage_writable"]["status"], "fail")

    def test_installed_runtime_does_not_prove_hardware_support(self):
        disk = {"free_bytes": 200 * GIB, "free_gib": 200,
                "filesystem_metadata": {"Writable": True}}
        hardware = {"hypervisor_support": {"status": "unknown"}}
        gates = {g["id"]: g for g in evaluate(disk, 110, hardware, {"utmctl": "/example/utmctl"})}
        self.assertEqual(gates["vm_runtime_installed"]["status"], "pass")
        self.assertEqual(gates["hardware_virtualization"]["status"], "unknown")

    def test_sparse_disk_plan_still_requires_physical_capacity(self):
        disk = {"free_bytes": 38 * GIB, "free_gib": 38,
                "filesystem_metadata": {"Writable": True}}
        gates = {g["id"]: g for g in evaluate(disk, 110, {}, {})}
        self.assertEqual(gates["storage_capacity"]["status"], "fail")


if __name__ == "__main__":
    unittest.main()
