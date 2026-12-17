import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from acma.console_service import Console, command_ack_fixture_script, create_app
from acma.control import Store, VM_ID, Worker
from acma.conversation import ConversationStore
from fastapi.testclient import TestClient


class GuestTransport:
    def __init__(self):
        self.starts = []

    def request(self, operation, tool=None, arguments=None):
        if operation == "command_capabilities":
            return {"command_api_version": 2}
        if operation == "command_start":
            self.starts.append(arguments["job_id"])
            return {"command": {"job_id": arguments["job_id"], "state": "starting"},
                    "request_id": "ack-request", "response_file": "ack-response.json"}
        raise AssertionError(f"Unexpected transport call: {operation}")


class CommandAcknowledgementFixtureTests(unittest.TestCase):
    def test_unknown_mode_claims_only_explicit_continuation_for_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            control = Store(base / "control")
            console = Console(ConversationStore(base / "history"), control)
            other = console.submit("Unrelated queued task")
            task = console.submit("Task with unknown action")
            event = console.runtime.claim_task(task, "before")
            run = console.runtime.begin(task, event["id"], 60, owner="before")
            console.runtime.finish(task, run, "waiting_event", {"task_id": task})
            control.set_mode("running")
            action = control.submit({"vm_id": VM_ID, "kind": "command", "script": "test",
                                     "command_v2": True}, task)
            self.assertEqual(control.claim()[0], action)
            control.finish(action, "unknown", {"no_retry": True})
            route = console.runtime.route(task)
            resumed = console.continue_task(task, version=route["version"], request_id="explicit")
            self.assertEqual(console._unknown_recovery_tasks(), {task})
            with patch.object(console, "launch_task", autospec=True) as launch:
                self.assertTrue(console.wake_if_idle()["woke"])
            claimed = launch.call_args.args[1]
            self.assertEqual(claimed["id"], resumed["event_id"])
            self.assertTrue(claimed["unknown_recovery_read_only"])
            self.assertEqual(console.runtime.route(other)["state"], "queued")
            self.assertEqual(control.mode(), "unknown")

    def test_exact_command_is_the_only_fault_and_raw_ack_is_linked(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            control = Store(base / "control")
            history = ConversationStore(base / "history")
            console = Console(history, control)
            nonce = "cdef0123456789ab"
            script = command_ack_fixture_script(nonce)
            with TestClient(create_app(console, start_worker=False, token="test-token")) as client:
                client.cookies.set("acma_console", "test-token")
                payload = {"goals": [f"Test {script}", "Second goal"], "command_ack_fault_nonce": nonce}
                self.assertEqual(client.post("/api/acceptance/arm", json={
                    **payload, "goals": ["First goal", f"Test {script}"]
                }).status_code, 409)
                armed = client.post("/api/acceptance/arm", json=payload)
                self.assertEqual(armed.status_code, 200, armed.text)
                task = armed.json()["tasks"][0]
            transport = GuestTransport()
            worker = Worker(control, transport, host_control=True)
            worker.command_start_fault = console._drop_fixture_command_ack
            control.set_mode("running")
            action_id = control.submit({"vm_id": VM_ID, "kind": "command", "script": script,
                                        "command_v2": True, "background": False, "timeout_ms": 3000}, task)
            self.assertTrue(worker.tick())
            receipt = control.get(action_id)
            self.assertEqual(receipt["state"], "unknown")
            self.assertEqual(transport.starts, [action_id])
            audit = receipt["result"]["fault_injection"]
            self.assertEqual(audit["raw_response_file"], "ack-response.json")
            self.assertEqual(audit["guest_job_id"], action_id)
            self.assertEqual(control.mode(), "unknown")
            with history.db() as db:
                observed = db.execute(
                    "SELECT data FROM events WHERE task_id=? AND kind='p3_command_ack_fault_injected'",
                    (task,),
                ).fetchall()
            self.assertEqual(len(observed), 1)
            self.assertEqual(json.loads(observed[0][0])["action_id"], action_id)
            self.assertIsNone(console._drop_fixture_command_ack(
                receipt, {"script": script, "command_api_version": 2, "persistent": False, "env": {}},
                {"command": {"job_id": action_id, "state": "starting"},
                 "response_file": "ack-response.json", "request_id": "ack-request"},
            ))
