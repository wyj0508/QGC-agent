"""E1 runner policy tests with local Runtime/PX4/QGC stubs only."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sitl_qgc_e1 as e1  # noqa: E402
from qgc_agent.control import ControlError  # noqa: E402


class FakeApi:
    base_url = "http://127.0.0.1/fake"
    def enqueue(self, *_args, **_kwargs):
        return None
    def close(self):
        return None


class FakeRelay:
    def __init__(self, *_args, **_kwargs):
        self.stats = {"qgc_to_px4": 2, "px4_to_qgc": 3, "injected": 0}
        self.stopped = False
    def start(self):
        return None
    def stop(self):
        self.stopped = True


class FakeProcess:
    def poll(self):
        return 0


class FakeControl:
    def __init__(self, callback):
        self.intent_generation = 0
        self.submitted = []
        self.results = {}
        self.active = None
        self.callback = callback
    def active_action_id(self):
        return self.active["action_id"] if self.active else None
    def preflight(self, _request):
        if len(self.submitted) < 2:
            raise ControlError("not_armed", "stub geometry preflight reject")
    def status(self, action_id=None):
        if action_id is not None:
            return self.results[action_id]
        return {"active": self.active, "recent": list(self.results.values())}


class FakeSkills:
    def __init__(self, runtime):
        self.runtime = runtime
        self.current = None
    def status(self, _skill_id):
        return {"enabled": True, "status": "running" if self.current else "enabled",
                "action_id": self.current}


class FakeRuntime:
    setup_outcomes = ()
    confirm_result = {"state": "failed", "error": {"code": "not_airborne", "message": "stub reject"}}
    target_valid = True
    def __init__(self, config, relay, telemetry, manage_link, socket_path, on_event):
        self.config, self.relay, self.telemetry = config, relay, telemetry
        self.on_event = on_event
        self.control = FakeControl(on_event)
        self.skills = FakeSkills(self)
        self.setup_outcomes = list(type(self).setup_outcomes)
        self.started = False
        self.stopped = False
        self.chat_calls = []
        self.square_preview_id = None
    def start(self, start_ipc=False):
        self.started = True
    def stop(self):
        self.stopped = True
    def skill_list(self):
        return [{"manifest": {"id": name}, "enabled": True}
                for name in ("qgc_ops", "geometry", "flight_check")]
    def vehicle_status(self, _vehicle):
        key = e1.KEY.to_dict() if type(self).target_valid else {
            "link_id": "other", "sysid": 1, "compid": 1}
        return {"key": key, "endpoint_qgc": [e1.QGC[0], e1.QGC[1]],
                "endpoint_px4": [e1.PX4[0], e1.PX4[1]], "armed": True,
                "position_ned": [0.0, 0.0, -5.0], "mode": "POSCTL"}
    def skill_start(self, params):
        instruction = params["parameters"]["instruction"]
        index = len(self.control.submitted) + 1
        action_id = f"setup-{index}"
        outcome = self.setup_outcomes.pop(0) if self.setup_outcomes else "completed"
        result = {"action_id": action_id, "state": outcome, "terminal": True,
                  "reason_code": "stub_failure" if outcome != "completed" else "",
                  "message": "raw stub result"}
        self.control.submitted.append(result)
        self.control.results[action_id] = result
        self.control.intent_generation += 1
        self.control.callback("control_submitted", result)
        self.skills.current = action_id
        self.skills.last_instruction = instruction
        return {"state": "running", "action_id": action_id}
    def skill_stop(self, _params):
        self.skills.current = None
        return {"ok": True}
    def chat_ask(self, params):
        text = params["text"]
        self.chat_calls.append(text)
        if "电量" in text:
            return {"state": "completed", "intent": "status", "fields": {
                "battery_percent": {}, "mode": {}, "altitude_m": {}}, "sent_controls": 0}
        if "怎么操作" in text:
            return {"state": "completed", "chat": True, "sent_controls": 0}
        if "边长3米" in text:
            self.square_preview_id = "preview-stub-next" if self.square_preview_id else "preview-stub"
            return {"state": "preview", "preview_id": self.square_preview_id, "sent_controls": 0,
                    "plan": {"kind": "geometry", "geometry": {"intent": {
                        "kind": "trajectory", "frame": "LOCAL_NED", "path": [[1, 0, 0]],
                        "speed_mps": 1, "tolerance_m": 0.75, "duration_s": 10}}}}
        if "执行刚才预览" in text:
            return {"state": "confirmation_required", "preview_id": self.square_preview_id,
                    "sent_controls": 0}
        if "预览边长2" in text:
            return {"state": "preview", "preview_id": "cancel-stub", "sent_controls": 0,
                    "plan": {"kind": "geometry"}}
        if text == "现在是什么模式？":
            return {"state": "completed", "intent": "status", "sent_controls": 0,
                    "fields": {"mode": {"status": "fresh", "value": "OFFBOARD"}}}
        if text == "取消，不执行":
            return {"state": "cancelled", "preview_id": "cancel-stub", "sent_controls": 0}
        return {"state": "completed", "sent_controls": 0}
    def cancel_preview(self, params):
        assert params["preview_id"] == self.square_preview_id
        return {"state": "expired", "preview_id": self.square_preview_id, "action_id": None}
    def confirm_preview(self, params):
        assert params["preview_id"] == self.square_preview_id
        return dict(type(self).confirm_result)


def run_stub(tmp: str, *, argv=(), stdin="", setup_outcomes=(), confirm_result=None,
             fail_link=False, qgc_verified=True, target_valid=True):
    root = Path(tmp)
    evidence = root / "evidence"
    previous = (FakeRuntime.setup_outcomes, FakeRuntime.confirm_result, FakeRuntime.target_valid)
    FakeRuntime.setup_outcomes = tuple(setup_outcomes)
    FakeRuntime.target_valid = target_valid
    if confirm_result is not None:
        FakeRuntime.confirm_result = confirm_result
    runtimes = []

    def make_runtime(*args, **kwargs):
        runtime = FakeRuntime(*args, **kwargs)
        runtimes.append(runtime)
        return runtime

    def wait_for(predicate, message, timeout=0):
        if fail_link and "QGC did not exchange" in message:
            raise AssertionError(message)
        if message == "confirmed geometry did not create an active action":
            control = runtimes[-1].control
            action = {"action_id": "geometry-stub", "state": "active", "terminal": False}
            control.active = action
            control.results[action["action_id"]] = action
            control.callback("control_submitted", dict(action))
            assert predicate()
        if message == "geometry did not enter active motion":
            assert predicate()
        if message == "geometry action did not reach a terminal state":
            control = runtimes[-1].control
            action_id = control.active_action_id()
            control.results[action_id] = dict(control.active, state="completed", terminal=True)
            control.active = None
            assert predicate()

    try:
        with patch.object(e1, "Runtime", make_runtime), \
             patch.object(e1, "Relay", FakeRelay), \
             patch.object(e1, "LocalFakeApi", FakeApi), \
             patch.object(e1, "start_px4", lambda _dir, _log: (FakeProcess(), io.StringIO())), \
             patch.object(e1, "wait_for", wait_for), \
             patch.object(e1, "verify_nonroot_qgc", lambda: {"ok": qgc_verified, "pid": 77, "uid": 1000,
                                                                "same_network_namespace": True}), \
             patch.object(e1.os, "geteuid", return_value=0), \
             patch.object(e1.os, "killpg"), \
             patch.dict(os.environ, {"PX4_DIR": str(root / "px4"),
                                     "E1_EVIDENCE_DIR": str(evidence),
                                     "E1_IPC_DIR": str(root / "run")}, clear=False), \
             patch.object(sys, "argv", ["sitl_qgc_e1.py", *argv]), \
             patch.object(sys, "stdin", io.StringIO(stdin)):
            rc = e1.main()
    finally:
        FakeRuntime.setup_outcomes, FakeRuntime.confirm_result, FakeRuntime.target_valid = previous
    runs = sorted(evidence.glob("run-*"))
    assert runs, "runner should always leave evidence"
    run = runs[-1]
    return rc, run, json.loads((run / "summary.json").read_text()) if (run / "summary.json").exists() else None


def main():
    with tempfile.TemporaryDirectory() as tmp:
        rc, run, summary = run_stub(tmp)
        assert rc == 0 and summary["status"] == "blocked"
        assert [item["step"] for item in summary["steps"]] == [1, 2, 3, 4]
        assert summary["movement_commands_sent"] == 0
        report = json.loads((run / "preconfirmation.json").read_text())
        assert report["preflight"]["error"]["code"] == "not_armed"

    with tempfile.TemporaryDirectory() as tmp:
        rc, run, summary = run_stub(
            tmp, argv=("--preflight-takeoff-authorized",),
            setup_outcomes=("failed",),
        )
        setup = json.loads((run / "setup-actions.json").read_text())
        assert rc == 0 and summary["status"] == "failed"
        assert setup[0]["result"]["reason_code"] == "stub_failure"
        assert setup[0]["sent_controls"] == 1 and setup[0]["action_id"] == "setup-1"
        assert setup[0]["generation_before"] == 0 and setup[0]["generation_after"] == 1
        assert [item["step"] for item in summary["steps"]] == [1, 2, 3, 4]

    with tempfile.TemporaryDirectory() as tmp:
        rc, run, summary = run_stub(
            tmp, argv=("--preflight-takeoff-authorized",), qgc_verified=False,
        )
        assert rc == 0 and summary["status"] == "blocked"
        assert summary["setup_control_submissions"] == 0
        assert summary["step4_control_submissions"] == 0

    with tempfile.TemporaryDirectory() as tmp:
        rc, run, summary = run_stub(
            tmp, argv=("--preflight-takeoff-authorized",), target_valid=False,
        )
        assert rc == 0 and summary["status"] == "blocked"
        assert summary["setup_control_submissions"] == 0

    with tempfile.TemporaryDirectory() as tmp:
        rc, run, summary = run_stub(
            tmp, argv=("--preflight-takeoff-authorized",),
            setup_outcomes=("completed", "completed"), stdin="no\n",
        )
        assert rc == 0 and summary["status"] == "blocked"
        assert summary["setup_control_submissions"] == 2
        assert summary["step4_control_submissions"] == 0
        report = json.loads((run / "preconfirmation.json").read_text())
        assert report["preview_ttl_s"] == 300.0

    with tempfile.TemporaryDirectory() as tmp:
        rc, run, summary = run_stub(
            tmp, argv=("--preflight-takeoff-authorized",),
            setup_outcomes=("completed", "completed"), stdin="confirm preview-stub\n",
        )
        step4 = json.loads((run / "step4-confirmation.json").read_text())
        assert rc == 0 and summary["status"] == "failed"
        assert step4["commit_result"]["error"]["code"] == "not_airborne"
        assert step4["sent_controls"] == 0 and step4["action_id"] is None
        assert step4["generation_before"] == 2 and step4["generation_after"] == 2

    with tempfile.TemporaryDirectory() as tmp:
        rc, run, summary = run_stub(
            tmp, argv=("--preflight-takeoff-authorized",),
            stdin="refresh\nconfirm preview-stub\n",
        )
        assert rc == 0 and summary["status"] == "blocked"
        assert summary["setup_control_submissions"] == 2 and summary["step4_control_submissions"] == 0
        report = json.loads((run / "preconfirmation.json").read_text())
        refresh, = report["preview_refreshes"]
        assert refresh["replaced_preview_id"] == "preview-stub"
        assert refresh["retired"]["state"] == "expired"
        assert refresh["confirmation_prompt"]["preview_id"] == report["preview_id"] == "preview-stub-next"

    with tempfile.TemporaryDirectory() as tmp:
        rc, run, summary = run_stub(
            tmp, argv=("--preflight-takeoff-authorized",),
            confirm_result={"state": "running"}, stdin="refresh\nconfirm preview-stub-next\n",
        )
        assert rc == 0 and summary["status"] == "passed"
        assert summary["step4_control_submissions"] == 1
        steps = json.loads((run / "steps.json").read_text())
        assert steps[-2]["result"]["fields"]["mode"]["value"] == "OFFBOARD"
        assert steps[-1]["text"] == "取消，不执行"
        assert steps[-1]["cancel_result"]["preview_id"] == "cancel-stub"
        assert all(item["action_id_before"] == item["action_id_after"] == "geometry-stub"
                   and item["generation_before"] == item["generation_after"] for item in steps[-2:])

    with tempfile.TemporaryDirectory() as tmp:
        rc, run, summary = run_stub(tmp, fail_link=True)
        assert rc == 0 and summary["status"] == "blocked"
        assert summary["movement_commands_sent"] == 0
        assert json.loads((run / "preflight.json").read_text())["blocker"]["message"].startswith(
            "QGC did not exchange")
    print("E1 stub tests passed: authorization, preview refresh and stale-token rejection, asynchronous confirmation, in-motion query and text cancellation")


if __name__ == "__main__":
    main()
