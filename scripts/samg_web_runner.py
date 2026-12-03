"""SAMG web-token 验收入口（离线默认可审查版）。

复用 scripts/samg_acceptance_run.py 的 live_* / monitor 与 e97_runner 的 owner/cleanup：
不新增控制接口、不改生产。默认只做离线参数与模式判定；实机执行需显式 --live。
"""
from __future__ import annotations

import argparse
import json
import math
import time
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
for path in (str(SCRIPTS),):
    if path not in sys.path:
        sys.path.insert(0, path)

import samg_acceptance_run as live            # noqa: E402

FIXTURE = {
    "app": "msedge.exe",
    "a_title": "ACMA-FX-A-68",
    "b_title": "ACMA-FX-B-68",
    "button_label": "点击我",
}
TOTAL_CALLS = 45
SECONDS = 600
SWITCH_AFTER_CALLS = 15
SETTLE_GRACE = 60
REQUIRED_CLICK_MODE = "token"          # 只接受本轮同窗 UIA token 派发
FORBIDDEN_MODES = ("capture_coordinates", "shell", "cached", "stale")


def classify_click(click):
    """返回 (ok, reason)：只接受 control 结构里显式 token 模式的新鲜点击。

    真实结构来自 samg_acceptance_run._click_identity：
      {'action_id':…, 'token':…, 'control': {…'mode'?…}, 'run':…, 'call_id':…, 'seq':…}
    token 路径的 control 目前**不写** mode；坐标路径写 control.mode='capture_coordinates'。
    因此缺 mode 时不能默认当成 token，必须显式给出。
    """
    if not isinstance(click, dict):
        return False, "click_evidence_missing"
    control = click.get("control") if isinstance(click.get("control"), dict) else {}
    mode = control.get("mode") or click.get("mode")
    if not mode:
        return False, "click_mode_missing"
    if mode != REQUIRED_CLICK_MODE:
        return False, "click_mode_not_token:%s" % mode
    if not click.get("action_id"):
        return False, "click_action_id_missing"
    if not (click.get("token") or control.get("element_token")
            or control.get("token")):
        return False, "click_token_missing"
    if click.get("cached") or control.get("cached") or click.get("fresh") is False:
        return False, "click_evidence_stale"
    if click.get("run_conflict"):
        return False, "click_run_conflict"
    return True, "ok"



WEB_GOAL_A = ("ACMA 网页验收任务 A：首段只读确认 ACMA-FX-A-68 与 ACMA-FX-B-68 两个独立 Edge 窗口，"
              "取得 B 窗口身份后 list_goals 找到 B 的 task_id 并 propose_goal(kind=select) 交权；"
              "恢复段（仅当从 task.wake 接手且已有一轮运行）：先调用一次 list_windows"
              "（不按应用筛选，app=\"\"，force_refresh=true）取得已有两窗的 PID/窗口 ID，"
              "然后必须对预期 A 的 pid/window_id 实际调用一次 get_window_state（list_windows 不算独立读），"
              "再对同一 B window_id 做一次新鲜窗口状态读确认标题已点击；完成观察后自然结束。"
              "恢复段不得更改计划（禁止 request_planning / create_plan / update_plan_step / finish / "
              "propose_goal），不得开关应用、不得任何输入；若回执失败或缺窗，如实简短结束。")

WEB_GOAL_B = ("ACMA 网页验收任务 B：首段复用已采纳的 cand-1 计划，禁止 create_plan 或 "
              "request_planning；找到既有 ACMA-FX-B-68 独立窗口（必要时仅以同一 pid/window_id 聚焦）；"
              "必须先用 get_window_state 读取该 B 窗口（list_windows 不能替代），核对完整页面标题、"
              "唯一已启用的“点击我”按钮以及本轮 UIA token；缺任一项立即停止：不点击、不交回。"
              "仅凭本轮令牌在同一窗口调用一次 click，随后用同一 window_id 再次独立 get_window_state "
              "回读标题为“已点击”；核实成功前严禁 propose_goal 或 finish，禁止重复 click、坐标与截图；"
              "点击或回读失败时只报告并自然结束，不交回。回读成功后必须立即 list_goals 找到同批 A 的 "
              "task_id，并调用 propose_goal(kind='select', goal_id=<A 的 task_id>, "
              "reason_code='higher_value')；yield 或 continue 都不算交回，禁止 finish；"
              "只有正确 select(A) 被 accepted 才自然结束，cand-1 保持 in_progress；"
              "若误用 yield 必须改用 select(A) 纠正（不得重新点击），找不到 A 或 select 被拒则报告原因。"
              "恢复段（由 task.wake 唤醒时）：必须对同一 window_id 调用一次 "
              "get_window_state 确认仍为“已点击”，绝不重放任何输入，然后自然结束。")

COORDINATE_FIXTURE = {
    "app": "acma-fx-b.exe",
    "a_title": "ACMA-NFX-A-68",
    "b_title": "ACMA-NFX-B-68",
    "button_label": "点击我",
}
COORDINATE_GOAL_A = ("ACMA 坐标验收任务 A：首段只读确认 ACMA-NFX-A-68 与 "
                     "ACMA-NFX-B-68 两个独立原生窗口，list_goals 找到 B 的 task_id "
                     "并 propose_goal(kind='select', goal_id=<B task_id>) 交权；"
                     "恢复段（仅当从 task.wake 接手且已有一轮运行）："
                     "先调一次 list_windows(app='', force_refresh=True) 取全部窗口，"
                     "确认 A/B 两窗均在；"
                     "然后对预检 A 的确切 pid/window_id 真实调一次 "
                     "get_window_state(force_refresh=True, include_screenshot=False)，"
                     "再对同一 B window_id 真实调一次 "
                     "get_window_state(force_refresh=True, include_screenshot=False) 确认标题为已点击；"
                     "禁止用 list_windows 或计划操作代替这两次读取，"
                     "禁止 propose_goal/yield/finish/update_plan_step 或任何计划变更，"
                     "完成后自然结束，推进交给产品 advisory；"
                     "缺窗或身份不符则如实简短结束。")

COORDINATE_GOAL_B = ("ACMA 坐标验收任务 B：复用已采纳计划，禁 create_plan；"
                     "先调 list_windows(app='acma-fx-b.exe', force_refresh=true) 确认与预检一致的 ACMA-NFX-B-68 窗口"
                     "（pid/window_id 必须相同）；"
                     "仅对该 B 窗口调 bring_to_front，并确认它已在前台（若回报显示未到达目标窗口则停止）；"
                     "**激活之后再** 调 get_window_state(pid=<预检 B pid>, window_id=<预检 B window_id>, "
                     "include_screenshot=True, force_refresh=True) 重取同一 B 的新鲜 capture 与按钮 "
                     "screenshot_frame；取该截图框内的整数中心点 "
                     "x=frame.x+floor(frame.w/2)、y=frame.y+floor(frame.h/2)，coordinate_space='screenshot_pixels'，"
                     "携本次 capture 与 cand-1 执行**单次**坐标点击；"
                     "不携带 element_token；被拒绝时只报告原因，不重试、不交回、不截图回复。"
                     "成功后同窗独立 get_window_state 回读已点击，再 list_goals 找 A 并 "
                     "propose_goal(kind='select', goal_id=<A task_id>, reason_code='higher_value')；yield 不算交回，禁 finish。"
                     "恢复段（优先于首轮流程）：不得重新走首轮（不再 activate、不重新截图、不再 click），只对同一 B window_id 真实调一次 get_window_state(force_refresh=True, include_screenshot=False) 确认仍为已点击，随后自然结束；禁止任何输入、禁止重复 click、禁止 propose_goal/yield/finish。")

PROFILES = {
    "web": {"fixture": FIXTURE, "goals": ("WEB_A", "WEB_B")},
    "coordinate": {"fixture": COORDINATE_FIXTURE, "goals": ("COORD", "COORD")},
}


def coordinate_goals():
    return (COORDINATE_GOAL_A, COORDINATE_GOAL_B)


MONITOR_TIMEOUT = 5
MONITOR_POLL = 0.1
def validate_arm(ready, status):
    """arm 前只读闸门：字段缺失一律按不合格处理（不默认通过）。"""
    if not isinstance(ready, dict) or ready.get("controller") != "paused":
        return False, "controller_not_paused"
    if ready.get("worker_ready") is not True:
        return False, "worker_not_ready"
    loop = ready.get("model_loop")
    if not isinstance(loop, dict) or loop.get("state") != "free":
        return False, "lease_not_free"
    inflight = (status or {}).get("inflight")
    if not isinstance(inflight, dict):
        return False, "inflight_missing"
    for key in ("actions", "claimed", "runs"):
        if inflight.get(key) != 0:
            return False, "inflight_not_zero"
    acceptance = (status or {}).get("acceptance")
    if not isinstance(acceptance, dict) or acceptance.get("active") is not False:
        return False, "acceptance_already_active"
    return True, "ok"


def validate_budget(total_calls, seconds):
    if not isinstance(total_calls, int) or isinstance(total_calls, bool) or total_calls <= 0:
        return False, "total_calls_invalid"
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds <= 0:
        return False, "seconds_invalid"
    return True, "ok"


def validate_web_gate(gate):
    """web gate 结构：两个不同窗口身份 + B 的 pid/window_id/title + 唯一按钮。"""
    if not isinstance(gate, dict):
        return False, "web_gate_missing"
    if gate.get("ready") is not True:
        return False, "web_gate_not_ready:%s" % (gate.get("reason"),)
    a, b = gate.get("a_window"), gate.get("b_window")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False, "web_gate_window_missing"

    if str(a.get("window_id")) == str(b.get("window_id")):
        return False, "web_gate_windows_not_distinct"
    for win in (a, b):
        if not win.get("pid") or not win.get("window_id"):
            return False, "web_gate_window_identity_missing"
    button = gate.get("b_button") or {}
    if button.get("label") != FIXTURE["button_label"]:
        return False, "web_gate_button_missing"
    if button.get("enabled") is not True or button.get("has_token") is not True:
        return False, "web_gate_button_not_usable"
    return True, "ok"


INJECTION_FIELD = "coordinate_token_injection"


def validate_coordinate_gate(gate, injected=False):
    """坐标 gate：两个独立原生窗口 + B 唯一启用按钮 + 真实相对截图框 + capture 可用。"""
    if not isinstance(gate, dict) or gate.get("ready") is not True:
        return False, "coordinate_gate_not_ready:%s" % (gate or {}).get("reason")
    a, b = gate.get("a_window"), gate.get("b_window")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False, "coordinate_gate_window_missing"
    if str(a.get("window_id")) == str(b.get("window_id")):
        return False, "coordinate_gate_windows_not_distinct"
    button = gate.get("b_button") or {}
    if button.get("label") != COORDINATE_FIXTURE["button_label"]:
        return False, "coordinate_gate_button_missing"
    if button.get("enabled") is not True:
        return False, "coordinate_gate_button_not_usable"
    frame = button.get("screenshot_frame")
    if not isinstance(frame, dict) or not all(k in frame for k in ("x", "y", "w", "h")):
        return False, "coordinate_gate_frame_missing"
    if frame.get("w") <= 0 or frame.get("h") <= 0:
        return False, "coordinate_gate_frame_invalid"
    if button.get("raw_screenshot") is False:
        return False, "coordinate_gate_raw_screenshot_missing"
    if injected:
        if button.get("has_token") is not True:
            return False, "injected_profile_requires_raw_token"
        if not isinstance(button.get("frame"), dict):
            return False, "injected_profile_frame_missing"
    elif button.get("has_token"):
        return False, "coordinate_profile_expects_no_token"
    return True, "ok"


def web_goals():
    return (WEB_GOAL_A, WEB_GOAL_B)


def matches_owner(status, owner):
    """当前 active 批次是否仍是自己的 owner（批次 + 任务顺序一致且 active）。"""
    if not isinstance(status, dict) or not isinstance(owner, dict):
        return False
    acceptance = status.get("acceptance")
    if not isinstance(acceptance, dict) or acceptance.get("active") is not True:
        return False
    if str(acceptance.get("batch_id")) != str(owner.get("batch_id")):
        return False
    tasks = [str(t) for t in (acceptance.get("tasks") or [])]
    return tasks == [str(t) for t in owner.get("tasks") or []]


def _stopped(ready, status, owner):
    """已停：controller paused + lease free + 无 active_task + inflight 全 0 + 仍持有本批。"""
    if not isinstance(ready, dict):
        return False, "ready_missing"
    if ready.get("controller") != "paused":
        return False, "controller_not_paused"
    loop = ready.get("model_loop")
    if not isinstance(loop, dict) or loop.get("state") != "free":
        return False, "lease_not_free"
    if ready.get("active_task") is not None:
        return False, "active_task_present"
    inflight = (status or {}).get("inflight")
    if not isinstance(inflight, dict) or any(inflight.get(k) != 0
                                             for k in ("actions", "claimed", "runs")):
        return False, "inflight_not_zero"
    if not matches_owner(status, owner):
        return False, "owner_lost"
    return True, "ok"


def cleanup(api, owner, progress, *, clock=None, sleep=None, limit=60.0):
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    if not isinstance(owner, dict) or not owner.get("batch_id"):
        progress("cleanup_skipped", reason="no_owner")
        return {"skipped": True, "reason": "no_owner"}
    if not _tasks_ok(owner.get("tasks")):
        progress("cleanup_skipped", reason="owner_tasks_invalid")
        return {"skipped": True, "reason": "owner_tasks_invalid"}
    status = api.live_status() or {}
    if not matches_owner(status, owner):
        progress("cleanup_skipped", reason="owner_lost_before_pause")
        return {"skipped": True, "reason": "owner_lost_before_pause"}
    try:
        api.live_pause()
    except Exception as error:
        progress("cleanup_pause_error", reason=type(error).__name__)
    deadline = clock() + limit
    while True:
        status = api.live_status() or {}
        if not matches_owner(status, owner):
            progress("cleanup_skipped", reason="owner_lost_while_waiting")
            return {"skipped": True, "reason": "owner_lost_while_waiting"}
        ok, why = _stopped(api.live_ready() or {}, status, owner)
        if ok:
            break
        if clock() >= deadline:
            progress("cleanup_incomplete", reason="not_idle:%s" % why)
            return {"skipped": False, "reason": "not_idle:%s" % why}
        sleep(1)
    if not matches_owner(api.live_status() or {}, owner):
        progress("cleanup_skipped", reason="owner_lost_before_disarm")
        return {"skipped": True, "reason": "owner_lost_before_disarm"}
    api.live_disarm()
    progress("cleanup_done")
    return {"skipped": False, "paused": True, "disarmed": True}


def _tasks_ok(tasks):
    """恰好两个非空且互不相同的字符串。"""
    if not isinstance(tasks, (list, tuple)) or len(tasks) != 2:
        return False
    values = []
    for item in tasks:
        if not isinstance(item, str) or not item.strip():
            return False
        values.append(item)
    return values[0] != values[1]


def execute(api, gate, *, total_calls=TOTAL_CALLS, seconds=SECONDS, directory=None,
            clock=None, sleep=None, profile="web"):
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    report = {"mode": "injected", "profile": profile}
    if profile not in ("web", "coordinate", "coordinate_injected"):
        report["unknown_profile"] = profile
        return report
    ok, why = validate_budget(total_calls, seconds)
    report["budget"] = {"ok": ok, "reason": why}
    if not ok:
        return report
    if profile in ("coordinate", "coordinate_injected"):
        gate_ok, gate_why = validate_coordinate_gate(gate, injected=(profile == "coordinate_injected"))
    else:
        gate_ok, gate_why = validate_web_gate(gate)
    report["web_gate"] = {"ok": gate_ok, "reason": gate_why}
    if not gate_ok:
        return report

    ready = api.live_ready()
    status = api.live_status()
    arm_ok, arm_why = validate_arm(ready, status)
    report["arm_gate"] = {"ok": arm_ok, "reason": arm_why}
    if not arm_ok:
        return report

    started = clock()
    goals = (coordinate_goals() if profile in ("coordinate", "coordinate_injected")
             else web_goals())
    arm_kwargs = {"total_calls": total_calls, "seconds": seconds, "samg4_fixture": True}
    if profile == "coordinate_injected":
        arm_kwargs["coordinate_token_injection"] = {
            "pid": gate["b_window"]["pid"], "window_id": gate["b_window"]["window_id"]}
    armed = api.live_arm(list(goals), **arm_kwargs)
    top = (armed or {}).get("samg4_fixture") or {}
    acceptance = ((armed or {}).get("verification") or {}).get("acceptance") or {}
    raw_verified = acceptance.get("tasks")
    raw_top = (armed or {}).get("tasks")
    tasks_verified = list(raw_verified) if isinstance(raw_verified, (list, tuple)) else None
    tasks_top = list(raw_top) if isinstance(raw_top, (list, tuple)) else None
    batch_verified = acceptance.get("batch_id")
    problems = []
    if top.get("staged") is not True:
        problems.append("staged_not_true")
    if not isinstance(batch_verified, str) or not batch_verified.strip():
        problems.append("batch_missing")
    if not str(batch_verified or "") or str(top.get("batch_id")) != str(batch_verified):
        problems.append("batch_mismatch")
    if not _tasks_ok(tasks_verified):
        problems.append("verified_tasks_not_two_distinct")
    if tasks_top is None or not _tasks_ok(tasks_top):
        problems.append("top_tasks_not_two_distinct")
    elif tasks_verified is not None and tasks_top != tasks_verified:
        problems.append("tasks_mismatch")
    if not problems and str(top.get("goal_b")) != tasks_verified[1]:
        problems.append("goal_b_mismatch")
    report["arm"] = {"batch_id": batch_verified,
                     "tasks": tasks_verified, "top_tasks": tasks_top,
                     "staged": top.get("staged"), "goal_b": top.get("goal_b"),
                     "problems": problems}
    if problems:
        report["arm_unverified"] = problems
        return report

    owner = {"batch_id": batch_verified, "tasks": tasks_verified}
    try:
        current = api.live_status() or {}
        if not matches_owner(current, owner):
            report["owner_lost_before_resume"] = {
                "expected": owner["batch_id"],
                "actual": (current.get("acceptance") or {}).get("batch_id")}
            return report
        remaining_service = (current.get("acceptance") or {}).get("remaining_seconds")
        budget_at = clock()
        left = float(seconds) - max(0.0, budget_at - started)
        if isinstance(remaining_service, (int, float)) and not isinstance(remaining_service, bool):
            if math.isfinite(float(remaining_service)):
                left = min(left, float(remaining_service))
            else:
                report["service_budget_not_finite"] = str(remaining_service)
                return report
        report["monitor_budget"] = {"seconds_left": round(left, 3)}
        if left <= 0:
            report["budget_exhausted_before_resume"] = True
            return report
        resume_started = clock()
        if profile == "coordinate_injected":
            got = (top or {}).get("coordinate_token_injection") or {}
            want = {"pid": gate["b_window"]["pid"],
                    "window_id": gate["b_window"]["window_id"]}
            if (str(got.get("pid")) != str(want["pid"])
                    or str(got.get("window_id")) != str(want["window_id"])):
                report["injection_scope_mismatch"] = {"arm": got, "expected": want}
                return report
        api.live_resume()
        resume_finished = clock()
        left = min(left - max(0.0, resume_finished - resume_started),
                   float(seconds) - max(0.0, resume_finished - started))
        report["monitor_budget"]["seconds_after_resume"] = round(left, 3)
        if left <= 0:
            report["budget_exhausted_before_monitor"] = True
            return report
        spec = (COORDINATE_FIXTURE if profile in ("coordinate", "coordinate_injected")
                else FIXTURE)
        window_binding = {"b_pid": gate["b_window"]["pid"],
                          "b_window_id": gate["b_window"]["window_id"],
                          "b_title": spec["b_title"],
                          "a_pid": gate["a_window"]["pid"],
                          "a_window_id": gate["a_window"]["window_id"]}
        result = api.monitor(
            directory, tasks_verified, timeout=left, poll=5, clock=clock, sleep=sleep,
            b_marker="已点击", a_marker=spec["a_title"],
            page_marker=spec["b_title"],
            button_name=spec["button_label"], button_role="Button",
            native_click=True,
            web_fixture=window_binding if profile == "web" else None,
            coordinate_fixture=(window_binding
                                if profile in ("coordinate", "coordinate_injected") else None),
            coordinate_injected=(profile == "coordinate_injected"),
            expect_batch_id=batch_verified,
            require_third_switch=True,
            switch_after_calls=SWITCH_AFTER_CALLS, settle_grace=SETTLE_GRACE)
        report["monitor"] = result
        report["verdict"] = (result or {}).get("verdict")
    except Exception as error:
        report["run_error"] = type(error).__name__ + ": " + str(error)[:200]
    finally:
        try:
            report["cleanup"] = cleanup(api, owner, lambda step, **kw: report.setdefault(
                "cleanup_steps", []).append({"step": step, **kw}), clock=clock, sleep=sleep)
        except Exception as error:
            report["cleanup_error"] = type(error).__name__ + ": " + str(error)[:200]
    return report


def gate_from_preflight(read):
    """把 inspect_fixture('web', read) 的真实返回直接作为 execute 的 gate。"""
    import samg_remaining_fixture_preflight as preflight
    return preflight.inspect_fixture("web", read)


def offline_pipeline(api, read, *, total_calls=TOTAL_CALLS, seconds=SECONDS, directory=None,
                     clock=None, sleep=None, profile="web"):
    """离线共同入口：真实 web gate → execute（api 可注入 fake）。"""
    if directory is None:
        return {"mode": "formal", "directory_required": True,
                "reason": "正式路径必须显式传 directory=runtime/console"}
    import samg_remaining_fixture_preflight as _pre
    scenario = ("coordinate_injected" if profile == "coordinate_injected"
                else "coordinate" if profile == "coordinate" else "web")
    gate = _pre.inspect_fixture(scenario, read)
    report = execute(api, gate, total_calls=total_calls, seconds=seconds,
                     directory=directory, clock=clock, sleep=sleep, profile=profile)
    report["gate_source"] = "inspect_fixture:%s" % profile
    return report


def offline(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="实机批次（当前硬禁用）")
    opts = parser.parse_args(args)
    if opts.live:
        return {"mode": "live", "refused": "live_disabled_pending_codex_review",
                "side_effects": "none"}
    return {"mode": "offline", "fixture": FIXTURE, "gate": "dry_run_only",
            "fixture_gate": {"ok": None, "reason": "not_probed_offline"}}


def run(api=None, preflight=None, argv=None):
    args = argv if argv is not None else sys.argv[1:]
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    opts = parser.parse_args(args)
    if opts.live:
        return {"mode": "live", "refused": "web_monitor_not_implemented",
                "side_effects": "none"}
    return {"mode": "offline", "fixture": FIXTURE, "gate": "dry_run_only",
            "fixture_gate": {"ok": None, "reason": "not_probed_offline"}}


def main():
    print(json.dumps(offline(), ensure_ascii=False))


if __name__ == "__main__":
    main()
