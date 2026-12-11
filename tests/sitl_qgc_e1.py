"""E1 interactive SITL flow, intended for an isolated container network.

The runner performs only the read-only/chat/preview prefix by default, then
waits for an operator decision. It never confirms a preview on its own.
PX4_DIR must point at a PX4 1.14.4 build; QGC must be started separately as a
non-root process in the same network namespace.
"""
from __future__ import annotations

import json
import os
import sys
import time
import argparse
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from qgc_agent.config import ApiConfig, AppConfig, LinkConfig  # noqa: E402
from qgc_agent.relay import Relay  # noqa: E402
from qgc_agent.runtime import Runtime  # noqa: E402
from qgc_agent.telemetry import TelemetryStore, VehicleKey  # noqa: E402
from sitl_firmware import PX4, QGC, start_px4, wait_for  # noqa: E402
from test_api import LocalFakeApi  # noqa: E402

KEY = VehicleKey("primary", 1, 1)
E1_PREVIEW_TTL_S = 300.0


def verify_nonroot_qgc(proc_root: str = "/proc") -> dict:
    """Find a non-root QGC process in the runner's network namespace."""
    try:
        current_ns = os.stat(os.path.join(proc_root, "self", "ns", "net"))
    except OSError as exc:
        return {"ok": False, "reason": f"cannot inspect runner network namespace: {exc}"}
    try:
        entries = os.listdir(proc_root)
    except OSError as exc:
        return {"ok": False, "reason": f"cannot inspect process table: {exc}"}
    for entry in entries:
        if not entry.isdigit():
            continue
        path = os.path.join(proc_root, entry)
        try:
            owner_uid = os.stat(path).st_uid
            if owner_uid == 0:
                continue
            command = open(os.path.join(path, "cmdline"), "rb").read().replace(b"\0", b" ")
            if b"qgroundcontrol" not in command.lower():
                continue
            namespace = os.stat(os.path.join(path, "ns", "net"))
        except (OSError, ProcessLookupError):
            continue
        same_namespace = (namespace.st_dev, namespace.st_ino) == (current_ns.st_dev, current_ns.st_ino)
        return {"ok": same_namespace, "pid": int(entry), "uid": owner_uid,
                "command": command.decode(errors="replace").strip(),
                "same_network_namespace": same_namespace}
    return {"ok": False, "reason": "no non-root QGroundControl process found"}


def main() -> int:
    if os.geteuid() != 0:
        raise RuntimeError("Runtime/PX4 harness must run as container root for isolated NFQUEUE")
    px4_dir = Path(os.environ.get("PX4_DIR", "/px4"))
    evidence_root = Path(os.environ.get("E1_EVIDENCE_DIR", "/workspace/artifacts/e1-sitl-20261126"))
    evidence_root.mkdir(parents=True, exist_ok=True)
    evidence = evidence_root / f"run-{time.strftime('%H%M%S')}-{os.getpid()}"
    evidence.mkdir(mode=0o755)
    (evidence / "runner-started.json").write_text(json.dumps({
        "started_at": datetime.now(timezone.utc).isoformat(),
        "px4_dir": str(px4_dir), "qgc_endpoint": f"{QGC[0]}:{QGC[1]}",
        "px4_endpoint": f"{PX4[0]}:{PX4[1]}", "isolated_network": True,
        "movement_commands_sent": 0,
    }, indent=2) + "\n")

    store = TelemetryStore(link_id="primary", heartbeat_stale_s=3.0, stale_control_s=0.5)
    link = LinkConfig(px4_addresses=[PX4[0]], px4_port=PX4[1],
                      qgc_addresses=[QGC[0]], qgc_port=QGC[1])
    relay = Relay(config=link, backend="nfqueue", telemetry=store)
    fake_api = LocalFakeApi()
    api_key_env = "QGC_AGENT_E1_FAKE_KEY"
    os.environ[api_key_env] = "local-e1-fake-key"
    config = AppConfig(link=link, skills_root=str(evidence / "skills"))
    config.api = ApiConfig(enabled=True, base_url=fake_api.base_url, model="e1-fake",
                           timeout_s=2.0, secret_ref=f"env:{api_key_env}")
    ipc_dir = Path(os.environ.get("E1_IPC_DIR", "/run/qgc-agent-e1"))
    ipc_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(ipc_dir, 0o700)
    px4 = px4_log = runtime = None
    px4_started_monotonic: float | None = None
    setup_actions: list[dict] = []
    events: list[dict] = []
    evidence_steps: list[dict] = []
    try:
        try:
            relay.start()
            px4, px4_log = start_px4(px4_dir, evidence / "px4.log")
            px4_started_monotonic = time.monotonic()
            wait_for(lambda: store.snapshot(KEY) is not None, "no PX4 heartbeat", 30)
            wait_for(lambda: store.snapshot(KEY).position_ned is not None,
                     "no local-position telemetry", 30)
            wait_for(lambda: store.snapshot(KEY).landed_state is not None,
                     "no landed-state telemetry", 15)
            wait_for(lambda: relay.stats["qgc_to_px4"] > 0,
                     "QGC did not exchange MAVLink through the relay", 60)
        except Exception as exc:  # no live-link prerequisite means no setup/flight controls
            blocker = getattr(exc, "to_dict", lambda: {
                "code": type(exc).__name__, "message": str(exc)})()
            preflight = {
                "status": "blocked", "target": KEY.to_dict(),
                "qgc_endpoint": f"{QGC[0]}:{QGC[1]}",
                "px4_endpoint": f"{PX4[0]}:{PX4[1]}",
                "relay_stats": dict(relay.stats), "blocker": blocker,
                "steps_completed": [], "setup_control_submissions": 0,
                "step4_control_submissions": 0, "movement_commands_sent": 0,
            }
            (evidence / "preflight.json").write_text(json.dumps(
                preflight, ensure_ascii=False, indent=2) + "\n")
            (evidence / "summary.json").write_text(json.dumps({
                "task": "T5", "status": "blocked", **preflight,
                "evidence": str(evidence / "preflight.json"),
            }, ensure_ascii=False, indent=2) + "\n")
            print("E1_BLOCKED " + json.dumps(preflight, ensure_ascii=False), flush=True)
            return 0

        runtime = Runtime(
            config, relay=relay, telemetry=store, manage_link=False,
            socket_path=str(ipc_dir / "runtime.sock"),
            on_event=lambda kind, payload: events.append({
                "time": time.time(), "kind": kind, "payload": payload}),
        )
        runtime.start(start_ipc=True)
        # E1 requires an operator turn between displaying a preview and
        # confirming it. Keep the longer window local to this isolated runner;
        # production Runtime keeps its default preview TTL.
        runtime.preview_ttl_s = E1_PREVIEW_TTL_S
        skills = runtime.skill_list()
        enabled = {item["manifest"]["id"]: bool(item.get("enabled")) for item in skills}
        required = {"qgc_ops", "geometry", "flight_check"}
        if not required <= {name for name, state in enabled.items() if state}:
            raise AssertionError(f"required Skills are not enabled: {enabled}")

        parser = argparse.ArgumentParser()
        parser.add_argument("--preflight-takeoff-authorized", action="store_true",
                            help="explicitly allow a separate QGC Ops arm/takeoff setup action")
        args = parser.parse_args()
        setup_authorized = bool(args.preflight_takeoff_authorized)
        qgc_verification = verify_nonroot_qgc()

        def run_qgc_ops_setup(instruction: str, timeout: float) -> dict:
            before_count = len([item for item in events if item["kind"] == "control_submitted"])
            generation_before = runtime.control.intent_generation
            action_id = None
            result = None
            error = None
            try:
                runtime.skill_start({
                    "skill_id": "qgc_ops", "vehicle": KEY.to_dict(),
                    "parameters": {"instruction": instruction},
                })
                wait_for(lambda: runtime.skills.status("qgc_ops").get("action_id") is not None,
                         f"qgc_ops did not submit {instruction}", 8)
                action_id = runtime.skills.status("qgc_ops")["action_id"]
                wait_for(lambda: runtime.control.status(action_id).get("terminal"),
                         f"qgc_ops action did not finish: {instruction}", timeout)
                result = runtime.control.status(action_id)
                if result.get("state") != "completed":
                    raise AssertionError(f"qgc_ops setup failed: {instruction}: {result}")
                runtime.skill_stop({"skill_id": "qgc_ops"})
            except Exception as exc:  # noqa: BLE001 - retain the raw operation failure
                error = getattr(exc, "to_dict", lambda: {
                    "code": type(exc).__name__, "message": str(exc)})()
                raise
            finally:
                submissions = [item["payload"] for item in events
                               if item["kind"] == "control_submitted"]
                item = {
                    "instruction": instruction,
                    "action_id": action_id,
                    "generation_before": generation_before,
                    "generation_after": runtime.control.intent_generation,
                    "submitted_actions": submissions[before_count:],
                    "sent_controls": len(submissions) - before_count,
                    "result": result,
                    "error": error,
                    "snapshot": runtime.vehicle_status(KEY.to_dict()),
                    "relay_stats": dict(relay.stats),
                }
                setup_actions.append(item)
                (evidence / "setup-actions.json").write_text(json.dumps(
                    setup_actions, ensure_ascii=False, indent=2) + "\n")
            return item

        initial = runtime.vehicle_status(KEY.to_dict())
        target_verified = (initial.get("key") == KEY.to_dict() and
                           initial.get("endpoint_qgc") == [QGC[0], QGC[1]] and
                           initial.get("endpoint_px4") == [PX4[0], PX4[1]] and
                           link.qgc_addresses == [QGC[0]] and link.qgc_port == QGC[1] and
                           link.px4_addresses == [PX4[0]] and link.px4_port == PX4[1])
        setup_error = None
        if setup_authorized and not qgc_verification.get("ok"):
            setup_error = {"code": "qgc_not_verified",
                           "message": qgc_verification.get("reason", "QGC must be non-root in the isolated network")}
        elif setup_authorized and not target_verified:
            setup_error = {"code": "target_mismatch", "message": "verified Runtime target/endpoints do not match E1 target"}
        setup_report = None
        if setup_authorized and setup_error is None:
            try:
                # SIH/EKF needs time after its first telemetry before PX4 accepts
                # arming. Match the warm-up used by the firmware-level SITL flow.
                wait_for(
                    lambda: (px4_started_monotonic is not None and
                             time.monotonic() - px4_started_monotonic >= 8.0),
                    "PX4 SITL preflight warmup", 12.0,
                )
                arm = run_qgc_ops_setup("解锁", 20.0)
                takeoff = run_qgc_ops_setup("起飞5m", 45.0)
                wait_for(lambda: (
                    (snap := store.snapshot(KEY)) is not None and
                    snap.landed_state is not None and snap.landed_state.value == "IN_AIR" and
                    snap.global_position is not None and
                    float(snap.global_position.value.get("relative_alt_m", 0.0)) >= 4.0
                ), "SITL did not reach approximately 5 m relative altitude", 25.0)
                setup_report = {"initial_status": initial, "arm_action": arm,
                                "takeoff_action": takeoff,
                                "airborne_status": runtime.vehicle_status(KEY.to_dict()),
                                "generation_after_setup": runtime.control.intent_generation,
                                "sent_controls": sum(x["sent_controls"] for x in setup_actions)}
                (evidence / "setup.json").write_text(json.dumps(
                    setup_report, ensure_ascii=False, indent=2) + "\n")
            except Exception as exc:  # preserve partial setup actions and continue read-only
                setup_error = getattr(exc, "to_dict", lambda: {
                    "code": type(exc).__name__, "message": str(exc)})()

        session = "e1-six-step"
        vehicle = KEY.to_dict()

        def ask(step: int, text: str) -> dict:
            result = runtime.chat_ask({"text": text, "vehicle": vehicle,
                                       "session_id": session})
            evidence_steps.append({"step": step, "text": text, "time": time.time(),
                                   "result": result,
                                   "action_id": runtime.control.active_action_id(),
                                   "generation": runtime.control.intent_generation,
                                   "relay_stats": dict(relay.stats)})
            (evidence / "steps.json").write_text(json.dumps(
                evidence_steps, ensure_ascii=False, indent=2) + "\n")
            (evidence / "runtime-events.json").write_text(json.dumps(
                events, ensure_ascii=False, indent=2) + "\n")
            return result

        generation0 = runtime.control.intent_generation
        submissions_before_flow = sum(item["kind"] == "control_submitted" for item in events)
        injected_before_flow = relay.stats["injected"]
        one = ask(1, "现在电量、模式和高度是多少？")
        if (one.get("intent") != "status" or
                not {"battery_percent", "mode", "altitude_m"} <= set(one.get("fields", {})) or
                one.get("sent_controls") != 0):
            raise AssertionError(f"step 1 did not route to read-only status: {one}")

        fake_api.enqueue("起飞前应确认电量、定位、飞行模式和解锁状态；本次只作说明，不发送控制。")
        two = ask(2, "起飞5米会怎么操作？只解释，不执行。")
        if two.get("state") != "completed" or two.get("sent_controls") != 0:
            raise AssertionError(f"step 2 was not plain chat: {two}")

        preview_text = "给我预览一个边长3米的方形，不要飞。"
        confirm_text = "执行刚才预览"
        three = ask(3, preview_text)
        if three.get("state") != "preview" or not three.get("preview_id"):
            raise AssertionError(f"step 3 did not produce a preview: {three}")
        if runtime.control.active_action_id() is not None:
            raise AssertionError("preview unexpectedly created an action")

        four_prompt = ask(4, confirm_text)
        if (four_prompt.get("state") != "confirmation_required" or
                four_prompt.get("preview_id") != three["preview_id"] or
                four_prompt.get("sent_controls") != 0):
            raise AssertionError(f"step 4 did not pause for product confirmation: {four_prompt}")
        if (runtime.control.active_action_id() is not None or
                runtime.control.intent_generation != generation0 or
                sum(item["kind"] == "control_submitted" for item in events) != submissions_before_flow or
                relay.stats["injected"] != injected_before_flow):
            raise AssertionError("the read-only prefix changed control state")
        preview_id = three["preview_id"]
        try:
            from qgc_agent.control import ControlRequest
            intent = three["plan"]["geometry"]["intent"]
            request = ControlRequest.from_dict(intent, vehicle=KEY)
            runtime.control.preflight(request)
            preflight = {"ok": True}
        except Exception as exc:  # includes a disarmed/on-ground initial target
            preflight = {"ok": False, "error": getattr(exc, "to_dict", lambda: {
                "code": type(exc).__name__, "message": str(exc)})()}

        if setup_report is not None and not preflight["ok"]:
            setup_error = preflight["error"]
            setup_report = None

        setup_submissions = sum(item["sent_controls"] for item in setup_actions)
        report = {
            "started_at": datetime.now(timezone.utc).isoformat(),
            "target": {"key": KEY.to_dict(), "px4_version": "1.14.4",
                       "qgc_version": "5.1.5", "transport": "MAVLink UDP via NFQUEUE"},
            "skills": enabled,
            "steps": evidence_steps,
            "preview_id": preview_id,
            "preview_ttl_s": runtime.preview_ttl_s,
            "preflight": preflight,
            "setup_authorized": setup_authorized,
            "setup_authorization": "--preflight-takeoff-authorized" if setup_authorized else None,
            "qgc_verification": qgc_verification,
            "target_verified": target_verified,
            "setup_actions": setup_actions,
            "setup_error": setup_error,
            "step4": {"status": "awaiting_confirmation" if setup_report is not None else "blocked",
                      "preview_id": preview_id, "action_id": None,
                      "generation_before": runtime.control.intent_generation,
                      "generation_after": runtime.control.intent_generation,
                      "sent_controls": 0,
                      "reason": None if setup_report is not None else (
                          "setup authorization missing" if not setup_authorized else setup_error)},
            "generation_before_flow": generation0,
            "generation_after_flow_prefix": runtime.control.intent_generation,
            "active_action_after_flow_prefix": runtime.control.active_action_id(),
            "setup_control_submissions": setup_submissions,
            "step4_control_submissions": 0,
            "movement_commands_sent": setup_submissions,
            "relay_stats": dict(relay.stats),
        }
        (evidence / "preconfirmation.json").write_text(json.dumps(
            report, ensure_ascii=False, indent=2) + "\n")
        print("E1_PRECONFIRMATION " + json.dumps(report, ensure_ascii=False), flush=True)
        if setup_report is None:
            blocker = ("Preparation action was not authorized; read-only steps 1-3 were saved."
                       if not setup_authorized else f"Preparation failed; read-only prefix was saved: {setup_error}")
            report["blocker"] = blocker
            report["step4"]["reason"] = blocker
            (evidence / "preconfirmation.json").write_text(json.dumps(
                report, ensure_ascii=False, indent=2) + "\n")
            (evidence / "summary.json").write_text(json.dumps({
                "task": "T5", "status": "failed" if setup_actions else "blocked", "steps": [
                    {"step": item.get("step"), "status": "passed"} for item in evidence_steps[:3]
                ] + [{"step": 4, "status": "blocked", "reason": blocker}],
                "setup_control_submissions": setup_submissions,
                "step4_control_submissions": 0,
                "movement_commands_sent": setup_submissions,
                "evidence": str(evidence / "preconfirmation.json"),
            }, ensure_ascii=False, indent=2) + "\n")
            print("E1_BLOCKED " + blocker, flush=True)
            return 0
        # Keep Runtime/SITL alive so confirmation, if authorized, refers to this
        # exact target/session/preview. No implicit confirmation is performed.
        while True:
            print(f"Confirm this preview with: confirm {preview_id}. "
                  "Type refresh for a new preview in this same SITL session.", flush=True)
            command = sys.stdin.readline().strip()
            if command != "refresh":
                break
            previous_id = preview_id
            retired = runtime.cancel_preview({"preview_id": previous_id, "session_id": session})
            if retired.get("state") not in ("cancelled", "expired", "stale"):
                raise AssertionError(f"cannot replace preview {previous_id}: {retired}")
            params = {"vehicle": vehicle, "session_id": session}
            refreshed = runtime.chat_ask(dict(params, text=preview_text))
            preview_id = refreshed.get("preview_id")
            if (refreshed.get("state") != "preview" or not preview_id or preview_id == previous_id or
                    refreshed.get("plan") != three.get("plan") or refreshed.get("sent_controls") != 0):
                raise AssertionError(f"refresh did not recreate the same square: {refreshed}")
            prompt = runtime.chat_ask(dict(params, text=confirm_text))
            if (prompt.get("state") != "confirmation_required" or prompt.get("preview_id") != preview_id or
                    prompt.get("sent_controls") != 0 or runtime.control.active_action_id() is not None or
                    runtime.control.intent_generation != generation0 or
                    sum(item["kind"] == "control_submitted" for item in events) != submissions_before_flow):
                raise AssertionError(f"refresh did not remain read-only: {prompt}")
            report.setdefault("preview_refreshes", []).append({
                "replaced_preview_id": previous_id, "retired": retired,
                "preview": refreshed, "confirmation_prompt": prompt,
            })
            report["preview_id"] = preview_id
            report["step4"]["preview_id"] = preview_id
            (evidence / "preconfirmation.json").write_text(json.dumps(
                report, ensure_ascii=False, indent=2) + "\n")
        if command == f"confirm {preview_id}":
            before_step4 = len([item for item in events if item["kind"] == "control_submitted"])
            generation_before_confirm = runtime.control.intent_generation
            try:
                commit = runtime.confirm_preview({
                    "preview_id": preview_id, "session_id": session,
                    "request_id": f"e1-confirm-{preview_id}",
                })
            except Exception as exc:  # retain exact confirmation failure evidence
                commit = {"state": "failed", "error": getattr(exc, "to_dict", lambda: {
                    "code": type(exc).__name__, "message": str(exc)})()}
            step4_submissions = len([item for item in events if item["kind"] == "control_submitted"]) - before_step4
            step4_action_id = runtime.control.active_action_id()
            report["step4"] = {
                "status": "submitted" if commit.get("state") not in ("failed", "cancelled") else commit.get("state"),
                "preview_id": preview_id, "request_id": f"e1-confirm-{preview_id}",
                "action_id": step4_action_id, "generation_before": generation_before_confirm,
                "generation_after": runtime.control.intent_generation,
                "sent_controls": step4_submissions, "commit_result": commit,
            }
            report["step4_control_submissions"] = step4_submissions
            report["movement_commands_sent"] = setup_submissions + step4_submissions
            (evidence / "step4-confirmation.json").write_text(json.dumps(
                report["step4"], ensure_ascii=False, indent=2) + "\n")
            (evidence / "preconfirmation.json").write_text(json.dumps(
                report, ensure_ascii=False, indent=2) + "\n")
            if commit.get("state") in ("failed", "cancelled"):
                report["blocker"] = "explicitly confirmed preview failed before action start"
                (evidence / "preconfirmation.json").write_text(json.dumps(
                    report, ensure_ascii=False, indent=2) + "\n")
                (evidence / "summary.json").write_text(json.dumps({
                    "task": "T5", "status": "failed", "step4": report["step4"],
                    "setup_control_submissions": setup_submissions,
                    "step4_control_submissions": step4_submissions,
                    "movement_commands_sent": setup_submissions + step4_submissions,
                    "evidence": str(evidence / "step4-confirmation.json"),
                }, ensure_ascii=False, indent=2) + "\n")
                return 0
            wait_for(lambda: runtime.control.active_action_id() is not None,
                     "confirmed geometry did not create an active action", 8.0)
            action_id = runtime.control.active_action_id()
            report["step4"]["action_id"] = action_id
            report["step4"]["status"] = "active"
            (evidence / "step4-confirmation.json").write_text(json.dumps(
                report["step4"], ensure_ascii=False, indent=2) + "\n")
            wait_for(lambda: runtime.control.status(action_id).get("state") == "active",
                     "geometry did not enter active motion", 15.0)
            # The Skill can submit asynchronously after Runtime returns from confirm.
            step4_submissions = sum(item["kind"] == "control_submitted" for item in events) - before_step4
            if step4_submissions != 1:
                raise AssertionError(f"step 4 submitted {step4_submissions} actions, expected exactly one")
            report["step4"]["sent_controls"] = step4_submissions
            report["step4_control_submissions"] = step4_submissions
            report["movement_commands_sent"] = setup_submissions + step4_submissions
            (evidence / "step4-confirmation.json").write_text(json.dumps(
                report["step4"], ensure_ascii=False, indent=2) + "\n")
            (evidence / "preconfirmation.json").write_text(json.dumps(
                report, ensure_ascii=False, indent=2) + "\n")
            generation_during = runtime.control.intent_generation
            active_before_query = runtime.control.active_action_id()
            mode_query = runtime.chat_ask({"text": "现在是什么模式？",
                                            "vehicle": vehicle, "session_id": session})
            active_after_query = runtime.control.active_action_id()
            generation_after_query = runtime.control.intent_generation
            mode = mode_query.get("fields", {}).get("mode", {})
            if (mode_query.get("intent") != "status" or mode_query.get("sent_controls") != 0 or
                    mode.get("status") != "fresh" or not mode.get("value") or
                    active_before_query != action_id or active_after_query != action_id or
                    generation_after_query != generation_during):
                raise AssertionError(f"in-motion status query failed its read-only checks: {mode_query}")
            evidence_steps.append({"step": 5, "text": "现在是什么模式？",
                                   "time": time.time(), "result": mode_query,
                                   "action_id_before": active_before_query,
                                   "action_id_after": active_after_query,
                                   "generation_before": generation_during,
                                   "generation_after": generation_after_query})

            cancel_preview = runtime.chat_ask({
                "text": "预览边长2米的正方形，不要飞。",
                "vehicle": vehicle, "session_id": session,
            })
            if cancel_preview.get("state") != "preview":
                raise AssertionError(f"step 6 preview failed: {cancel_preview}")
            action_before_cancel = runtime.control.active_action_id()
            generation_before_cancel = runtime.control.intent_generation
            cancel_text = "取消，不执行"
            cancelled = runtime.chat_ask({
                "text": cancel_text, "vehicle": vehicle, "session_id": session,
            })
            action_after_cancel = runtime.control.active_action_id()
            generation_after_cancel = runtime.control.intent_generation
            if (cancelled.get("state") != "cancelled" or
                    cancelled.get("preview_id") != cancel_preview["preview_id"] or
                    cancelled.get("sent_controls") != 0 or action_before_cancel != action_id or
                    action_after_cancel != action_id or
                    generation_after_cancel != generation_before_cancel):
                raise AssertionError("preview cancel affected the active action")
            if sum(item["kind"] == "control_submitted" for item in events) != before_step4 + step4_submissions:
                raise AssertionError("query or preview cancellation submitted a new action")
            evidence_steps.append({"step": 6, "text": cancel_text,
                                   "time": time.time(), "preview": cancel_preview,
                                   "cancel_result": cancelled,
                                   "action_id_before": action_before_cancel,
                                   "action_id_after": action_after_cancel,
                                   "generation_before": generation_before_cancel,
                                   "generation_after": generation_after_cancel})
            (evidence / "steps.json").write_text(json.dumps(
                evidence_steps, ensure_ascii=False, indent=2) + "\n")

            start_snapshot = setup_report["airborne_status"]
            wait_for(lambda: runtime.control.status(action_id).get("terminal"),
                     "geometry action did not reach a terminal state", 75.0)
            final_action = runtime.control.status(action_id)
            end_snapshot = runtime.vehicle_status(KEY.to_dict())
            flight_report = {
                "commit_result": commit,
                "action_id": action_id,
                "action_result": final_action,
                "active_id_after_completion": runtime.control.active_action_id(),
                "generation": runtime.control.intent_generation,
                "start_position_ned_m": start_snapshot["position_ned"],
                "end_position_ned_m": end_snapshot["position_ned"],
                "end_status": end_snapshot,
                "relay_stats": dict(relay.stats),
                "events": events,
            }
            (evidence / "flight-result.json").write_text(json.dumps(
                flight_report, ensure_ascii=False, indent=2) + "\n")
            print("E1_FLIGHT_RESULT " + json.dumps(flight_report, ensure_ascii=False), flush=True)
            final_ok = final_action.get("state") == "completed"
            (evidence / "summary.json").write_text(json.dumps({
                "task": "T5", "status": "passed" if final_ok else "failed",
                "steps": [{"step": item.get("step"), "status": "passed"}
                          for item in evidence_steps],
                "setup_actions": setup_actions,
                "step4": report["step4"],
                "action_id": action_id, "action_result": final_action,
                "setup_control_submissions": setup_submissions,
                "step4_control_submissions": step4_submissions,
                "movement_commands_sent": setup_submissions + step4_submissions,
                "evidence": str(evidence / "flight-result.json"),
            }, ensure_ascii=False, indent=2) + "\n")
            return 0 if final_ok else 1
        if command:
            report["step4"].update({"status": "blocked", "reason": "preview confirmation token mismatch",
                                    "operator_input": command})
        else:
            report["step4"].update({"status": "blocked", "reason": "operator did not confirm preview"})
        (evidence / "step4-confirmation.json").write_text(json.dumps(
            report["step4"], ensure_ascii=False, indent=2) + "\n")
        (evidence / "summary.json").write_text(json.dumps({
            "task": "T5", "status": "blocked", "steps": [
                {"step": item.get("step"), "status": "passed"} for item in evidence_steps[:3]
            ] + [{"step": 4, "status": "blocked", "reason": report["step4"]["reason"]}],
            "setup_control_submissions": setup_submissions,
            "step4_control_submissions": 0,
            "movement_commands_sent": setup_submissions,
            "evidence": str(evidence / "preconfirmation.json"),
        }, ensure_ascii=False, indent=2) + "\n")
        return 0
    except Exception as exc:  # persist partial progress and raw failure evidence
        failure = getattr(exc, "to_dict", lambda: {
            "code": type(exc).__name__, "message": str(exc)})()
        submitted = [item["payload"] for item in events
                     if item["kind"] == "control_submitted"]
        setup_count = sum(item.get("sent_controls", 0) for item in setup_actions)
        try:
            active_action = runtime.control.active_action_id() if runtime is not None else None
            generation = runtime.control.intent_generation if runtime is not None else None
        except Exception:
            active_action, generation = None, None
        failure_report = {
            "task": "T5", "status": "failed", "error": failure,
            "steps": evidence_steps, "setup_actions": setup_actions,
            "submitted_actions": submitted, "action_id": active_action,
            "generation": generation, "relay_stats": dict(relay.stats),
        }
        (evidence / "runner-error.json").write_text(json.dumps(
            failure_report, ensure_ascii=False, indent=2) + "\n")
        (evidence / "summary.json").write_text(json.dumps({
            "task": "T5", "status": "failed", "error": failure,
            "setup_control_submissions": setup_count,
            "step4_control_submissions": max(0, len(submitted) - setup_count),
            "movement_commands_sent": len(submitted),
            "action_id": active_action, "generation": generation,
            "evidence": str(evidence / "runner-error.json"),
        }, ensure_ascii=False, indent=2) + "\n")
        print("E1_FAILED " + json.dumps(failure_report, ensure_ascii=False), flush=True)
        return 1
    finally:
        if runtime is not None:
            runtime.stop()
        if px4 is not None and px4.poll() is None:
            import signal
            try:
                os.killpg(px4.pid, signal.SIGTERM)
                px4.wait(timeout=8)
            except Exception:
                try:
                    os.killpg(px4.pid, signal.SIGKILL)
                except Exception:
                    pass
        if px4_log is not None:
            px4_log.close()
        relay.stop()
        fake_api.close()


if __name__ == "__main__":
    raise SystemExit(main())
