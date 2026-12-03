"""web-token 验收 runner 的离线契约（fake API，不触达实机）。"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (str(ROOT / "scripts"),):
    if path not in sys.path:
        sys.path.insert(0, path)

import samg_web_runner as web  # noqa: E402


class _Api:
    def __init__(self, ready=None, status=None):
        self._ready = ready or {"controller": "paused", "worker_ready": True,
                                "model_loop": {"state": "free"}}
        self._status = status or {"inflight": {"actions": 0, "claimed": 0, "runs": 0},
                                  "acceptance": {"active": False}}
        self.armed = False

    def live_ready(self):
        return dict(self._ready)

    def live_status(self):
        return dict(self._status)

    def live_arm(self, *a, **k):
        self.armed = True
        return {"tasks": ["A", "B"], "acceptance": {"batch_id": "batch-x"}}


GOOD = (True, "ready", {"acma-fx-a": {}, "acma-fx-b": {}, "b_button": {}})


class ClickModeTests(unittest.TestCase):
    def test_accepts_explicit_token_control(self):
        ok, reason = web.classify_click({"action_id": "a1", "token": "t1",
                                         "control": {"mode": "token"}})
        self.assertEqual((ok, reason), (True, "ok"))

    def test_missing_mode_is_not_treated_as_token(self):
        self.assertEqual(web.classify_click({"action_id": "a1", "token": "t1"})[1],
                         "click_mode_missing")

    def test_rejects_coordinate_mode_from_control(self):
        ok, reason = web.classify_click({"action_id": "a1", "token": "t1",
                                         "control": {"mode": "capture_coordinates"}})
        self.assertFalse(ok)
        self.assertIn("click_mode_not_token", reason)

    def test_rejects_cached_or_conflicted(self):
        self.assertEqual(web.classify_click({"action_id": "a1", "token": "t1",
                                             "control": {"mode": "token", "cached": True}})[1],
                         "click_evidence_stale")
        self.assertEqual(web.classify_click({"action_id": "a1", "token": "t1",
                                             "control": {"mode": "token"},
                                             "run_conflict": True})[1],
                         "click_run_conflict")

    def test_rejects_missing_token_or_action(self):
        self.assertEqual(web.classify_click({"action_id": "a1",
                                             "control": {"mode": "token"}})[1],
                         "click_token_missing")
        self.assertEqual(web.classify_click({"token": "t1",
                                             "control": {"mode": "token"}})[1],
                         "click_action_id_missing")
        self.assertEqual(web.classify_click(None)[1], "click_evidence_missing")

    def test_live_flag_is_hard_refused_before_side_effects(self):
        class _Boom:
            def __getattr__(self, name):
                raise AssertionError("live path touched API: " + name)
        report = web.run(api=_Boom(), preflight=lambda: GOOD, argv=["--live"])
        self.assertEqual(report["refused"], "web_monitor_not_implemented")
        self.assertEqual(report["side_effects"], "none")

    def test_offline_without_preflight_does_not_probe(self):
        report = web.run(api=None, preflight=None, argv=[])
        self.assertEqual(report["fixture_gate"]["reason"], "not_probed_offline")


class ArmGateTests(unittest.TestCase):
    def test_idle_state_passes(self):
        api = _Api()
        self.assertEqual(web.validate_arm(api.live_ready(), api.live_status()), (True, "ok"))

    def test_rejects_busy_or_non_free_lease(self):
        api = _Api(status={"inflight": {"actions": 1, "claimed": 0, "runs": 0},
                           "acceptance": {"active": False}})
        self.assertEqual(web.validate_arm(api.live_ready(), api.live_status())[1],
                         "inflight_not_zero")
        api = _Api(ready={"controller": "paused", "worker_ready": True,
                          "model_loop": {"state": "held"}})
        self.assertEqual(web.validate_arm(api.live_ready(), api.live_status())[1],
                         "lease_not_free")

    def test_rejects_active_batch(self):
        api = _Api(status={"inflight": {"actions": 0, "claimed": 0, "runs": 0},
                           "acceptance": {"active": True}})
        self.assertEqual(web.validate_arm(api.live_ready(), api.live_status())[1],
                         "acceptance_already_active")


class RunTests(unittest.TestCase):
    def test_offline_default_does_not_arm(self):
        api = _Api()
        report = web.run(api=api, preflight=lambda: GOOD, argv=[])
        self.assertEqual(report["mode"], "offline")
        self.assertEqual(report["gate"], "dry_run_only")
        self.assertFalse(api.armed)

    def test_fixture_gate_reported_but_live_still_refused(self):
        api = _Api()
        report = web.run(api=api, preflight=lambda: (False, "already_clicked", {}), argv=["--live"])
        self.assertEqual(report["refused"], "web_monitor_not_implemented")
        self.assertFalse(api.armed)

    def test_validate_arm_rejects_busy_controller(self):
        api = _Api(status={"inflight": {"actions": 2, "claimed": 0, "runs": 0},
                           "acceptance": {"active": False}})
        self.assertEqual(web.validate_arm(api.live_ready(), api.live_status())[1],
                         "inflight_not_zero")


if __name__ == "__main__":
    unittest.main()

GATE = {
    "ready": True, "reason": "observability_confirmed",
    "a_window": {"pid": 10804, "window_id": 787206},
    "b_window": {"pid": 10804, "window_id": 1770232},
    "b_button": {"label": "点击我", "enabled": True, "has_token": True},
}


class _FakeApi:
    def __init__(self, gate_ok=True, batch="b-1", tasks=("A", "B"), staged=True,
                 pause_ok=True, monitor_raises=False, current_batch=None):
        self.calls = []
        self._gate_ok = gate_ok
        self._batch = batch
        self._tasks = list(tasks)
        self._staged = staged
        self._pause_ok = pause_ok
        self._monitor_raises = monitor_raises
        self._current = current_batch if current_batch is not None else batch

    def live_ready(self):
        self.calls.append("ready")
        return {"controller": "paused", "worker_ready": True, "active_task": None,
                "model_loop": {"state": "free"}}

    def live_status(self):
        self.calls.append("status")
        armed = any(isinstance(c, tuple) and c[0] == "arm" for c in self.calls)
        return {"inflight": {"actions": 0, "claimed": 0, "runs": 0},
                "acceptance": {"active": armed,
                               "batch_id": self._batch if armed else None,
                               "tasks": list(self._tasks) if armed else []}}

    def live_arm(self, goals, **kwargs):
        self.calls.append(("arm", tuple(goals), kwargs))
        return {"tasks": list(self._tasks),
                "verification": {"acceptance": {"batch_id": self._batch,
                                                "tasks": list(self._tasks)}},
                "samg4_fixture": {"staged": self._staged, "batch_id": self._batch,
                                  "goal_a": self._tasks[0], "goal_b": self._tasks[1]}}

    def live_resume(self):
        self.calls.append("resume")

    def monitor(self, directory, tasks, **kwargs):
        self.calls.append(("monitor", tuple(tasks), kwargs))
        if self._monitor_raises:
            raise RuntimeError("monitor blew up")
        return {"verdict": "passed"}

    def live_pause(self):
        self.calls.append("pause")
        if not self._pause_ok:
            raise RuntimeError("pause failed")
        return {"paused": True}

    def live_status_paused(self):
        return {"controller": {"controller": "paused", "worker_ready": True,
                               "model_loop": {"state": "free"}},
                "inflight": {"actions": 0, "claimed": 0, "runs": 0},
                "acceptance": {"active": True, "batch_id": self._current}}

    def live_disarm(self):
        self.calls.append("disarm")
        return {"active": False}


class ExecuteTests(unittest.TestCase):
    def test_cleanup_does_not_pause_a_different_batch(self):
        api = _FakeApi()
        api.live_status = lambda: {"acceptance": {"active": True, "batch_id": "other",
                                                  "tasks": ["A", "B"]}}
        owner = {"batch_id": "b-1", "tasks": ["A", "B"]}
        result = web.cleanup(api, owner, lambda *_args, **_kwargs: None)
        self.assertTrue(result["skipped"])
        self.assertNotIn("pause", api.calls)
        self.assertNotIn("disarm", api.calls)

    def test_cleanup_does_not_disarm_when_inflight_never_drains(self):
        api = _FakeApi()
        api.live_status = lambda: {"acceptance": {"active": True, "batch_id": "b-1",
                                                  "tasks": ["A", "B"]},
                                   "inflight": {"actions": 0, "claimed": 0, "runs": 1}}
        owner = {"batch_id": "b-1", "tasks": ["A", "B"]}
        ticks = [0.0]
        result = web.cleanup(api, owner, lambda *_args, **_kwargs: None,
                             clock=lambda: ticks[0],
                             sleep=lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                             limit=2.0)
        self.assertEqual(result["reason"], "not_idle:inflight_not_zero")
        self.assertIn("pause", api.calls)
        self.assertNotIn("disarm", api.calls)

    def test_zero_remaining_service_budget_does_not_resume(self):
        api = _FakeApi()
        live_status = api.live_status

        def expired_status():
            status = live_status()
            status["acceptance"]["remaining_seconds"] = 0
            return status

        api.live_status = expired_status
        report = web.execute(api, GATE)
        self.assertTrue(report.get("budget_exhausted_before_resume"), report)
        self.assertNotIn("resume", api.calls)
        self.assertIn("disarm", api.calls)

    def test_resume_time_counts_against_shorter_service_budget(self):
        api = _FakeApi()
        live_status = api.live_status
        live_resume = api.live_resume
        ticks = [0.0]

        def short_budget_status():
            status = live_status()
            status["acceptance"]["remaining_seconds"] = 5
            return status

        def slow_resume():
            live_resume()
            ticks[0] += 6

        api.live_status = short_budget_status
        api.live_resume = slow_resume
        report = web.execute(api, GATE, seconds=600, clock=lambda: ticks[0])
        self.assertTrue(report.get("budget_exhausted_before_monitor"), report)
        self.assertNotIn("monitor", [call[0] for call in api.calls if isinstance(call, tuple)])
        self.assertTrue(report["cleanup"]["disarmed"])

    def test_cleanup_runs_when_resume_raises(self):
        api = _FakeApi()

        def fail_resume():
            raise RuntimeError("resume failed")

        api.live_resume = fail_resume
        report = web.execute(api, GATE)
        self.assertIn("resume failed", report["run_error"])
        self.assertTrue(report["cleanup"]["disarmed"])
        self.assertNotIn("monitor", [call[0] for call in api.calls if isinstance(call, tuple)])

    def test_success_sequence_uses_web_goals_and_kwargs(self):
        api = _FakeApi()
        report = web.execute(api, GATE, total_calls=45, seconds=600, directory="tmp")
        self.assertEqual(report["verdict"], "passed")
        arm = [c for c in api.calls if isinstance(c, tuple) and c[0] == "arm"][0]
        self.assertIn("网页验收任务 A", arm[1][0])
        self.assertIn("网页验收任务 B", arm[1][1])
        self.assertEqual(arm[2]["total_calls"], 45)
        self.assertEqual(arm[2]["seconds"], 600)
        self.assertIs(arm[2]["samg4_fixture"], True)
        mon = [c for c in api.calls if isinstance(c, tuple) and c[0] == "monitor"][0]
        kw = mon[2]
        self.assertEqual(kw["b_marker"], "已点击")
        self.assertEqual(kw["a_marker"], "ACMA-FX-A-68")
        self.assertEqual(kw["page_marker"], "ACMA-FX-B-68")
        self.assertEqual(kw["button_name"], "点击我")
        self.assertEqual(kw["button_role"], "Button")
        self.assertIs(kw["require_third_switch"], True)
        self.assertEqual(kw["switch_after_calls"], 15)
        self.assertEqual(kw["settle_grace"], 60)
        self.assertEqual(kw["web_fixture"],
                         {"b_pid": 10804, "b_window_id": 1770232, "b_title": "ACMA-FX-B-68",
                          "a_pid": 10804, "a_window_id": 787206})
        self.assertGreater(kw["timeout"], 0)
        self.assertLessEqual(kw["timeout"], 600)
        self.assertEqual(kw["poll"], 5)
        self.assertEqual(report["cleanup"]["skipped"], False)

    def test_invalid_budget_does_not_arm(self):
        api = _FakeApi()
        report = web.execute(api, GATE, total_calls=0, seconds=600)
        self.assertEqual(report["budget"]["reason"], "total_calls_invalid")
        self.assertEqual([c for c in api.calls if c == "arm"], [])

    def test_gate_missing_fields_does_not_arm(self):
        api = _FakeApi()
        bad = dict(GATE)
        bad["a_window"] = {"pid": 10804, "window_id": 787206}
        bad["b_window"] = {"pid": 10804, "window_id": 787206}
        report = web.execute(api, bad)
        self.assertEqual(report["web_gate"]["reason"], "web_gate_windows_not_distinct")
        self.assertFalse(any(isinstance(c, tuple) and c[0] == "arm" for c in api.calls))

    def test_arm_gate_missing_fields_does_not_arm(self):
        api = _FakeApi()
        api.live_status = lambda: {"inflight": {"actions": 0, "claimed": 0}}
        report = web.execute(api, GATE)
        self.assertIn(report["arm_gate"]["reason"], ("inflight_not_zero", "inflight_missing"))

    def test_owner_lost_before_resume_does_not_resume(self):
        api = _FakeApi(current_batch="other")
        def _status():
            armed = any(isinstance(c, tuple) and c[0] == "arm" for c in api.calls)
            return {"inflight": {"actions": 0, "claimed": 0, "runs": 0},
                    "acceptance": {"active": armed,
                                   "batch_id": "other" if armed else None}}
        api.live_status = _status
        report = web.execute(api, GATE)
        self.assertTrue("owner_lost_before_resume" in report or "run_error" in report)
        self.assertNotIn("resume", api.calls)
        self.assertIn("cleanup", report)

    def test_unverified_arm_does_not_resume(self):
        api = _FakeApi(staged=False)
        report = web.execute(api, GATE)
        self.assertTrue(report.get("arm_unverified"))
        self.assertNotIn("resume", api.calls)

    def test_monitor_exception_still_cleans_up(self):
        api = _FakeApi(monitor_raises=True)
        report = web.execute(api, GATE)
        self.assertIn("run_error", report)
        self.assertIn("cleanup", report)

    def test_offline_default_never_touches_api(self):
        report = web.offline([])
        self.assertEqual(report["gate"], "dry_run_only")

    def test_live_flag_refused(self):
        report = web.offline(["--live"])
        self.assertEqual(report["refused"], "live_disabled_pending_codex_review")



class _LedgerApi(_FakeApi):
    """monitor 下沉真实 runner.monitor（临时账本），其余为假接口。"""

    def __init__(self, directory, **kwargs):
        super().__init__(**kwargs)
        self._dir = directory

    def monitor(self, directory, tasks, **kwargs):
        import samg_acceptance_run as live
        self.calls.append(("monitor", tuple(tasks), kwargs))
        return live.monitor(directory or self._dir, list(tasks), **kwargs)


class PipelineTests(unittest.TestCase):
    def _chain(self):
        from tests.test_acceptance_monitor_terminal import A, B, RemainingFixtureMonitorTests
        case = RemainingFixtureMonitorTests(
            'test_web_opt_in_accepts_edge_titles_and_verified_token_from_ledger')
        case.setUp()
        self.addCleanup(case.tearDown)
        case.build_three_switch_chain()
        fixture = case.prepare_web_fixture_ledger()
        return case.dir, fixture, (A, B)

    def _read(self, fixture):
        a_win = {"pid": fixture["a_pid"], "window_id": fixture["a_window_id"]}
        b_win = {"pid": fixture["b_pid"], "window_id": fixture["b_window_id"]}
        edge = " - 个人 - Microsoft\u200b Edge"

        def read(tool, arguments):
            if tool == "list_windows":
                return {"windows": [
                    {"pid": a_win["pid"], "window_id": a_win["window_id"],
                     "title": "ACMA-FX-A-68" + edge, "app_name": "msedge.exe"},
                    {"pid": b_win["pid"], "window_id": b_win["window_id"],
                     "title": "ACMA-FX-B-68" + edge, "app_name": "msedge.exe"}]}
            if tool == "get_window_state":
                return dict(arguments, window_title="ACMA-FX-B-68" + edge,
                            elements=[{"role": "Button", "label": "点击我",
                                       "enabled": True, "element_token": "tok"}])
            raise ValueError("tool_not_allowed:%s" % tool)

        return read

    def test_pipeline_passes_with_real_monitor_and_preflight_gate(self):
        directory, fixture, tasks = self._chain()
        api = _LedgerApi(directory, tasks=tasks, batch="batch-1")

        def unexpected_poll(_seconds):
            self.fail("The complete ledger should pass on the first monitor sample")

        report = web.offline_pipeline(api, self._read(fixture), directory=directory,
                                      total_calls=45, seconds=600, sleep=unexpected_poll)
        self.assertEqual(report.get("verdict"), "passed", report)
        self.assertEqual(report["gate_source"], "inspect_fixture:web")
        mon = [c for c in api.calls if isinstance(c, tuple) and c[0] == "monitor"][0]
        self.assertEqual(mon[1], tuple(report["arm"]["tasks"]))
        self.assertEqual(report["arm"]["batch_id"], "batch-1")
        self.assertEqual(report["cleanup"]["disarmed"], True)

    def _coordinate_pipeline_fixture(self, *, competing=False):
        from tests.test_acceptance_monitor_terminal import A, B, RemainingFixtureMonitorTests

        case = RemainingFixtureMonitorTests('test_coordinates_pass_with_exact_capture_and_no_second_input')
        case.setUp()
        self.addCleanup(case.tearDown)
        case.build_three_switch_chain(coordinates={"competing": competing})
        fixture = case.prepare_web_fixture_ledger()
        a_win = {"pid": fixture["a_pid"], "window_id": fixture["a_window_id"]}
        b_win = {"pid": fixture["b_pid"], "window_id": fixture["b_window_id"]}
        button = {"role": "Button", "label": "点击我", "enabled": True,
                  "screenshot_frame": {"x": 24, "y": 118, "w": 75, "h": 26}}
        captured = {**b_win, "window_title": "ACMA-NFX-B-68", "fresh": True,
                    "snapshot_id": "snap-capture", "screenshot_width": 640,
                    "screenshot_height": 480, "elements": [button]}

        case.ledger.write(
            "UPDATE events SET data=json_set(data, '$.result', json(?), "
            "'$.arguments.include_screenshot', json('true')) WHERE task_id=? "
            "AND kind='tool_result' AND json_extract(data, '$.action_id')='act-capture'",
            (json.dumps(captured), B))
        native_capture = {**captured, 'capture': 'act-capture', 'receipt': {
            **b_win, 'action_id': 'act-capture', 'state': 'succeeded', 'tool': 'get_window_state'}}
        case.ledger.write(
            "UPDATE events SET data=json_set(data, '$.result', json(?)) WHERE task_id=? "
            "AND kind='native_tool_result' AND json_extract(data, '$.result.receipt.action_id')='act-pre'",
            (json.dumps(native_capture), B))
        case.ledger.write(
            "UPDATE events SET data=json_set(data, '$.result.window_title', ?, "
            "'$.result.app_name', ?) WHERE task_id=? AND kind='native_tool_result' "
            "AND json_extract(data, '$.result.receipt.action_id')=?",
            ('ACMA-NFX-A-68', 'acma-fx-a.exe', A, 'act-a1'))
        for action in ('act-read', 'act-b2-read'):
            case.ledger.write(
                "UPDATE events SET data=json_set(data, '$.result.window_title', '已点击', "
                "'$.result.app_name', 'acma-fx-b.exe') WHERE task_id=? AND kind='native_tool_result' "
                "AND json_extract(data, '$.result.receipt.action_id')=?", (B, action))

        def read(tool, arguments):
            if tool == "list_windows":
                if arguments.get("app") == "acma-fx-a.exe":
                    return {"windows": [{**a_win, "title": "ACMA-NFX-A-68", "app_name": "acma-fx-a.exe"}]}
                self.assertEqual(arguments.get("app"), "acma-fx-b.exe")
                return {"windows": [{**b_win, "title": "ACMA-NFX-B-68", "app_name": "acma-fx-b.exe"}]}
            self.assertEqual(tool, "get_window_state")
            self.assertIs(arguments.get("include_screenshot"), True)
            return {**captured, "raw_screenshot": True}

        return case, read, (A, B)

    def test_coordinate_pipeline_passes_with_real_monitor_and_preflight_gate(self):
        case, read, tasks = self._coordinate_pipeline_fixture()

        def unexpected_poll(_seconds):
            self.fail("The complete coordinate ledger should pass on the first monitor sample")

        api = _LedgerApi(case.dir, tasks=tasks, batch="batch-1")
        report = web.offline_pipeline(api, read, profile="coordinate", directory=case.dir,
                                      sleep=unexpected_poll)
        self.assertEqual(report.get("verdict"), "passed", report)
        self.assertEqual(report["gate_source"], "inspect_fixture:coordinate")
        control = report["monitor"]["checks"]["b_evidence"]["click"]["control"]
        self.assertEqual(control["mode"], "capture_coordinates")
        self.assertEqual(control["capture_action"], "act-capture")
        self.assertTrue(report["cleanup"]["disarmed"])

    def test_coordinate_pipeline_requires_fresh_bound_a_recovery_read(self):
        for mode in ('wrong_window', 'cached', 'missing_with_fourth_switch'):
            with self.subTest(mode=mode):
                case, read, tasks = self._coordinate_pipeline_fixture()
                a, b = tasks
                if mode == 'wrong_window':
                    case.ledger.write(
                        "UPDATE events SET data=json_set(data, '$.arguments.window_id', 999) "
                        "WHERE task_id=? AND kind='tool_result' "
                        "AND json_extract(data, '$.action_id')='act-a1'", (a,))
                    case.ledger.write(
                        "UPDATE events SET data=json_set(data, '$.result.window_id', 999, "
                        "'$.result.receipt.window_id', 999) WHERE task_id=? AND kind='native_tool_result' "
                        "AND json_extract(data, '$.result.receipt.action_id')='act-a1'", (a,))
                elif mode == 'cached':
                    case.ledger.write(
                        "UPDATE events SET data=json_set(data, '$.result.cached', json('true')) "
                        "WHERE task_id=? AND kind='native_tool_result' "
                        "AND json_extract(data, '$.result.receipt.action_id')='act-a1'", (a,))
                else:
                    case.ledger.write(
                        "DELETE FROM events WHERE task_id=? AND kind='native_tool_result' "
                        "AND json_extract(data, '$.result.receipt.action_id')='act-a1'", (a,))
                    case.add_switch(b, a, 's-4', created='2026-11-25T14:12:30', wake_event='wake-a3')

                api = _LedgerApi(case.dir, tasks=tasks, batch='batch-1')
                elapsed = [0.0]

                def advance(seconds):
                    elapsed[0] += seconds

                report = web.offline_pipeline(api, read, profile='coordinate', directory=case.dir,
                                              seconds=10, clock=lambda: elapsed[0], sleep=advance)
                self.assertIn('monitor', report, report)
                self.assertNotEqual(report.get('verdict'), 'passed', report)
                monitor = report['monitor']
                self.assertIn('a_read_binding_missing', monitor['gaps'], monitor)
                self.assertIsNone(monitor['checks']['a_evidence']['read'])
                self.assertTrue(report['cleanup']['disarmed'])

    def test_coordinate_pipeline_rejects_unbound_capture_or_input(self):
        cases = {
            "wrong_capture": ("tool_result", "act-coordinate", "$.arguments.capture", "other-capture"),
            "prior_run": ("native_tool_result", "act-capture", "$.call_id", "prior-run:call_0"),
            "wrong_window": ("native_tool_result", "act-capture", "$.result.window_id", 999),
            "cached": ("native_tool_result", "act-capture", "$.result.cached", True),
            "failed_native_read": ("native_tool_result", "act-capture", "$.result.receipt.state", "refused"),
            "screen_coordinates": ("tool_result", "act-coordinate", "$.arguments.coordinate_space", "screen"),
            "native_frame_missing": ("native_tool_result", "act-capture", "$.result.elements[0].screenshot_frame", None),
            "outside_frame": ("tool_result", "act-coordinate", "$.arguments.x", 500),
            "token_with_coordinates": ("tool_result", "act-coordinate", "$.arguments.element_token", "token"),
            "pointer_refused": ("tool_result", "act-coordinate", "$.result", {
                'effect': 'refused', 'error': 'Pointer hit/occlusion validation failed',
                'pointer_verification': {'confirmed': False,
                                         'reason': 'hit_test_identity_occlusion_or_label_mismatch'}}),
            "competing_input": None,
        }
        for name, mutation in cases.items():
            with self.subTest(name=name):
                case, read, tasks = self._coordinate_pipeline_fixture(competing=mutation is None)
                if mutation is not None:
                    kind, action, path, value = mutation
                    action_path = ('$.action_id' if kind == 'tool_result' else
                                   '$.result.receipt.action_id')
                    case.ledger.write(
                        "UPDATE events SET data=json_set(data, ?, json(?)) "
                        "WHERE task_id=? AND kind=? AND json_extract(data, ?)=?",
                        (path, json.dumps(value), tasks[1], kind, action_path, action))
                    if name == 'pointer_refused':
                        case.ledger.write(
                            "UPDATE events SET data=json_set(data, '$.state', 'refused') "
                            "WHERE task_id=? AND kind='tool_result' "
                            "AND json_extract(data, '$.action_id')='act-coordinate'", (tasks[1],))
                api = _LedgerApi(case.dir, tasks=tasks, batch="batch-1")
                elapsed = [0.0]

                def advance(seconds):
                    elapsed[0] += seconds

                report = web.offline_pipeline(api, read, profile="coordinate", directory=case.dir,
                                              seconds=10, clock=lambda: elapsed[0], sleep=advance)
                self.assertIn("monitor", report, report)
                self.assertNotEqual(report.get("verdict"), "passed", report)
                self.assertIn("b_click_target_unproven", report["monitor"]["gaps"])
                self.assertTrue(report["cleanup"]["disarmed"])

    def test_injected_coordinate_pipeline_requires_raw_token_and_matching_audit(self):
        class InjectionApi(_LedgerApi):
            def live_arm(self, goals, **kwargs):
                result = super().live_arm(goals, **kwargs)
                if 'coordinate_token_injection' in kwargs:
                    result['samg4_fixture']['coordinate_token_injection'] = kwargs['coordinate_token_injection']
                return result

        for audit_mode in ('matching', 'missing', 'wrong_batch', 'wrong_action', 'natural_profile'):
            with self.subTest(audit_mode=audit_mode):
                case, read, tasks = self._coordinate_pipeline_fixture()
                target = dict(case.TARGET)
                mark = {'scope': {**target, 'batch_id': 'batch-1', 'task_id': tasks[1], 'run_id': 'run-b1'},
                        'action_id': 'act-capture', 'capture': 'act-capture', 'original_had_token': True}
                case.ledger.write('UPDATE events SET seq=1000000+100*seq')
                case.ledger.write(
                    "UPDATE events SET seq=(SELECT seq-2 FROM events WHERE task_id=? AND kind='native_tool_result' "
                    "AND json_extract(data, '$.result.receipt.action_id')='act-capture'), "
                    "data=json_set(data, '$.result.elements[0].element_token', 'raw-fixture-token', "
                    "'$.result.elements[0].frame', json('{\"x\":24,\"y\":118,\"w\":75,\"h\":26}')) "
                    "WHERE task_id=? AND kind='tool_result' AND json_extract(data, '$.action_id')='act-capture'",
                    (tasks[1], tasks[1]))
                case.ledger.write(
                    "UPDATE events SET data=json_set(data, '$.result.coordinate_token_injected', json(?), "
                    "'$.result.elements[0].frame', json('{\"x\":24,\"y\":118,\"w\":75,\"h\":26}')) "
                    "WHERE task_id=? AND kind='native_tool_result' "
                    "AND json_extract(data, '$.result.receipt.action_id')='act-capture'",
                    (json.dumps(mark), tasks[1]))
                if audit_mode != 'missing':
                    audit = {'kind': 'coordinate_token_injected', **mark}
                    if audit_mode == 'wrong_batch':
                        audit['scope'] = {**mark['scope'], 'batch_id': 'different-batch'}
                    elif audit_mode == 'wrong_action':
                        audit['action_id'] = 'different-action'
                    case.ledger.write(
                        "INSERT INTO events(seq, time, task_id, kind, data) "
                        "SELECT seq-1, time, task_id, 'coordinate_token_injected', ? FROM events "
                        "WHERE task_id=? AND kind='native_tool_result' "
                        "AND json_extract(data, '$.result.receipt.action_id')='act-capture'",
                        (json.dumps(audit), tasks[1]))

                def raw_read(tool, arguments):
                    result = read(tool, arguments)
                    if tool == 'get_window_state':
                        button, = result['elements']
                        result['elements'] = [{**button, 'element_token': 'raw-fixture-token',
                                               'frame': button['screenshot_frame']}]
                    return result

                api = InjectionApi(case.dir, tasks=tasks, batch='batch-1')
                elapsed = [0.0]

                def advance(seconds):
                    elapsed[0] += seconds

                injected = audit_mode != 'natural_profile'
                profile = 'coordinate_injected' if injected else 'coordinate'
                report = web.offline_pipeline(api, raw_read if injected else read, profile=profile,
                                              directory=case.dir, seconds=10,
                                              clock=lambda: elapsed[0], sleep=advance)
                self.assertIn('monitor', report, report)
                self.assertTrue(report['cleanup']['disarmed'])
                if audit_mode == 'matching':
                    self.assertEqual(report['verdict'], 'passed', report)
                    control = report['monitor']['checks']['b_evidence']['click']['control']
                    self.assertIs(control['injected'], True)
                    self.assertIsNone(control.get('token'))
                else:
                    self.assertNotEqual(report['verdict'], 'passed', report)
                    self.assertIn('b_click_target_unproven', report['monitor']['gaps'])


if __name__ == '__main__':
    unittest.main()
