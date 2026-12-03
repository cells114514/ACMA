"""真实 live_arm 的 payload 断言（mock _request/_opener，无网络、无实机）。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (str(ROOT / "scripts"), str(ROOT / "src")):
    if path not in sys.path:
        sys.path.insert(0, path)

import samg_acceptance_run as live  # noqa: E402


class LiveArmPayloadTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self._opener = live._opener
        self._request = live._request
        live._opener = lambda base: "OPENER"
        live._request = lambda opener, base, path, payload=None, **kw: (
            self.sent.append((path, dict(payload or {}))) or {"verification": {}})

    def tearDown(self):
        live._opener = self._opener
        live._request = self._request

    def test_injection_field_passes_through_verbatim(self):
        scope = {"pid": 7124, "window_id": 2164002}
        live.live_arm(["A", "B"], total_calls=45, seconds=600, samg4_fixture=True,
                      coordinate_token_injection=scope)
        path, payload = self.sent[-1]
        self.assertEqual(path, "/api/acceptance/arm")
        self.assertEqual(payload["coordinate_token_injection"], scope)
        self.assertIs(payload["samg4_fixture"], True)
        self.assertEqual(payload["total_calls"], 45)
        self.assertEqual(payload["seconds"], 600)

    def test_default_omits_injection_and_fixture(self):
        live.live_arm(["A", "B"], total_calls=8, seconds=300)
        path, payload = self.sent[-1]
        self.assertNotIn("coordinate_token_injection", payload)
        self.assertNotIn("samg4_fixture", payload)


if __name__ == "__main__":
    unittest.main()
