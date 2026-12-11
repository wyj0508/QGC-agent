"""Skill manifest、部署、启停与 MotionIntent 桥接测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymavlink.dialects.v20 import common as m2  # noqa: E402

from qgc_agent.config import ControlLimits  # noqa: E402
from qgc_agent.control.types import ActionResult, ControlRequest  # noqa: E402
from qgc_agent.events import DIRECTION_UP, PacketEvent  # noqa: E402
from qgc_agent.skills.manager import SkillManager  # noqa: E402
from qgc_agent.skills.manifest import (  # noqa: E402
    SkillManifestError, load_manifest, validate_tree,
)
from qgc_agent.skills.vision import MarkerApproach  # noqa: E402
from qgc_agent.perception.bridges.gazebo_classic import DOWN_RGB_CALIBRATION_ID  # noqa: E402
from qgc_agent.telemetry import TelemetryStore, VehicleKey  # noqa: E402

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE = os.path.join(PROJECT, "examples", "skills", "timed_motion")
GEOMETRY = os.path.join(PROJECT, "examples", "skills", "geometry")
QGC_OPS = os.path.join(PROJECT, "examples", "skills", "qgc_ops")
KEY = VehicleKey("primary", 1, 1)


class FakeControl:
    def __init__(self) -> None:
        self.submitted = []
        self._counter = 0

    def submit(self, request):
        self._counter += 1
        self.submitted.append(request)
        return ActionResult(
            action_id=f"a{self._counter}", request_id=request.request_id,
            source=request.source, vehicle=request.vehicle.to_dict(), kind=request.kind,
            state="active",
        )

    def active_action_id(self):
        return None

    def status(self, action_id):
        return {'terminal': True, 'state': 'completed'}


def build(msg, seq=1, sysid=1, compid=1) -> bytes:
    mav = m2.MAVLink(None)
    mav.seq = seq
    mav.srcSystem = sysid
    mav.srcComponent = compid
    return bytes(msg.pack(mav))


def fresh_telemetry(clock) -> TelemetryStore:
    store = TelemetryStore(link_id="primary", clock=clock)
    now = clock()
    hb = build(m2.MAVLink_heartbeat_message(
        type=2, autopilot=12, base_mode=129, custom_mode=3 << 16,
        system_status=4, mavlink_version=3,
    ))
    pos = build(m2.MAVLink_local_position_ned_message(
        time_boot_ms=1, x=0, y=0, z=-2, vx=0, vy=0, vz=0,
    ))
    for raw in (hb, pos):
        store.ingest(PacketEvent(
            link_id="primary", direction=DIRECTION_UP,
            source=("127.0.0.2", 18570), destination=("127.0.0.1", 14550),
            received_monotonic=now, raw=raw, origin="px4",
        ))
    return store


def wait_for(condition, timeout=5.0, message="超时"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(message)


def test_aruco_descent_handoff():
    calibration = DOWN_RGB_CALIBRATION_ID
    skill = MarkerApproach()
    skill.on_start({"parameters": {
        "calibration_id": calibration, "target_id": "7", "marker_size_m": .8,
        "control_max_speed_mps": 2, "min_confidence": .8, "disarm_on_land": False,
    }})
    marker = {"id": "7", "kind": "aruco", "confidence": 1,
              "position_ned": [0, 0, 0], "marker_size_m": .8}
    frame = {"id": "down_rgb", "health": "OK", "calibration_id": calibration,
             "sample_time": 1, "summary": {"detections": [marker]}}
    snapshot = {"position_ned": {"value": [0, 0, -1.45]}, "sensors": {"inputs": [frame]}}
    intent = skill.tick(snapshot, .1)
    request = ControlRequest.from_dict(intent, default_source="skill", vehicle=KEY)
    request.validate(ControlLimits())
    assert request.path[0][2] + request.tolerance_m < 1.45
    snapshot["position_ned"]["value"][2] = -1.07
    assert skill.tick(snapshot, .1) == {"kind": "land"}


def main() -> None:
    test_aruco_descent_handoff()
    manifest = load_manifest(EXAMPLE)
    assert manifest.id == "timed_motion" and manifest.example_only is True
    assert manifest.requires == ["telemetry.local_position", "control.velocity"]
    assert manifest.preconditions == [] and manifest.completion == "none"
    print("  示例 manifest 校验通过，标注 example_only ✅")

    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.join(tmp, "skills")
        control = FakeControl()
        sample_time = time.monotonic()

        def clock():
            return sample_time

        store = fresh_telemetry(clock)
        manager = SkillManager(root, control, store, ControlLimits(), clock=clock)

        deployed = manager.deploy(EXAMPLE)
        assert deployed["id"] == "timed_motion"
        listed = manager.list_skills()
        assert len(listed) == 1 and listed[0]["status"] == "deployed"
        print("  Skill 原子部署并列出 ✅")

        # 重复部署
        try:
            manager.deploy(EXAMPLE)
        except SkillManifestError as exc:
            assert exc.code == "already_deployed"
        else:
            raise AssertionError("重复部署应被拒绝")
        print("  重复部署被拒绝 ✅")

        # 启动并观察 MotionIntent → 控制请求
        manager.start("timed_motion", KEY)
        wait_for(lambda: len(control.submitted) >= 2, message="Skill 未提交运动意图")
        kinds = [r.kind for r in control.submitted[:2]]
        assert kinds == ["velocity", "hold"], kinds
        assert control.submitted[0].source == "skill"
        assert control.submitted[0].duration_s == 2.0
        assert control.submitted[0].vector == (0.5, 0.0, 0.0)
        manager.stop("timed_motion")
        status = manager.status("timed_motion")
        assert status["running"] is False and status["status"] == "enabled"
        print("  示例 Skill 启停并调用统一控制服务 ✅")

        geometry = manager.deploy(GEOMETRY)
        assert geometry["example_only"] is True
        before = len(control.submitted)
        try:
            manager.start("geometry", KEY, {"instruction": "画半径 30m 的圆"})
        except SkillManifestError as exc:
            assert exc.code == "invalid_geometry"
        else:
            raise AssertionError("超限几何指令应拒绝")
        assert len(control.submitted) == before
        manager.start("geometry", KEY, {"instruction": "画 r=10m 的圆"})
        wait_for(lambda: len(control.submitted) > before, message="几何 Skill 未提交路径")
        motion = control.submitted[-1]
        assert motion.kind == "trajectory" and len(motion.path) == 16
        assert abs(motion.path[-1][0]) < 1e-6 and abs(motion.path[-1][1]) < 1e-6
        manager.stop("geometry")
        print("  几何 Skill 语义参数、子进程 MotionIntent 与非法输入零控制 ✅")

        # QGC 基础操作 Skill
        qgc = manager.deploy(QGC_OPS)
        assert qgc["id"] == "qgc_ops"
        before = len(control.submitted)
        manager.start("qgc_ops", KEY, {"instruction": "解锁"})
        wait_for(lambda: not manager.status("qgc_ops")["running"], message="解锁完成后 Skill 未退出")
        assert [req.kind for req in control.submitted[before:]] == ["arm"]
        manager.start("qgc_ops", KEY, {"instruction": "起飞 6m"})
        wait_for(lambda: not manager.status("qgc_ops")["running"], message="起飞完成后 Skill 未退出")
        assert len(control.submitted) == before + 2
        takeoff = control.submitted[-1]
        assert takeoff.kind == "takeoff" and takeoff.altitude_m == 6.0, takeoff
        print("  QGC 基础操作 Skill 生成起飞意图 ✅")

        # 启用/停用：持久化、停用不可启动、启用项排前
        manager.set_enabled("timed_motion", False)
        assert manager.status("timed_motion")["enabled"] is False
        try:
            manager.start("timed_motion", KEY)
        except SkillManifestError as exc:
            assert exc.code == "skill_disabled", exc.code
        else:
            raise AssertionError("停用 Skill 不应启动")
        listed = manager.list_skills()
        assert listed[0]["enabled"] is True
        assert listed[-1]["manifest"]["id"] == "timed_motion"
        manager3 = SkillManager(root, FakeControl(), store, ControlLimits())
        assert manager3.status("timed_motion")["enabled"] is False
        manager.set_enabled("timed_motion", True)
        print("  Skill 启用勾选、排序与持久化 ✅")

        # 能力缺失：无遥测
        empty = TelemetryStore(link_id="primary")
        manager2 = SkillManager(os.path.join(tmp, "skills2"), FakeControl(), empty, ControlLimits())
        manager2.deploy(EXAMPLE)
        try:
            manager2.start("timed_motion", KEY)
        except SkillManifestError as exc:
            assert exc.code == "target_not_found", exc.code
        else:
            raise AssertionError("无目标应拒绝启动")
        print("  无目标启动 Skill 被拒绝 ✅")

        # 非法 manifest
        bad_dir = os.path.join(tmp, "bad")
        os.makedirs(bad_dir)
        with open(os.path.join(bad_dir, "manifest.json"), "w") as fh:
            json.dump({
                "schema_version": 1, "id": "bad", "name": "bad", "version": "1",
                "entrypoint": "../escape.py", "unknown": True,
            }, fh)
        try:
            load_manifest(bad_dir)
        except SkillManifestError as exc:
            assert exc.code == "invalid_manifest"
        else:
            raise AssertionError("未知字段应被拒绝")
        with open(os.path.join(bad_dir, "manifest.json"), "w") as fh:
            json.dump({
                "schema_version": 1, "id": "bad", "name": "bad", "version": "1",
                "entrypoint": "../escape.py",
            }, fh)
        try:
            load_manifest(bad_dir)
        except SkillManifestError as exc:
            assert exc.code == "invalid_manifest"
        else:
            raise AssertionError("路径穿越应被拒绝")
        print("  非法字段/路径穿越被拒绝 ✅")

        lifecycle_dir = os.path.join(tmp, "lifecycle")
        os.makedirs(lifecycle_dir)
        with open(os.path.join(lifecycle_dir, "plugin.py"), "w") as fh:
            fh.write("class Skill: pass\n")
        with open(os.path.join(lifecycle_dir, "manifest.json"), "w") as fh:
            json.dump({
                "schema_version": 1, "id": "patrol", "name": "patrol", "version": "1",
                "entrypoint": "plugin.py:Skill", "preconditions": ["airborne"],
                "completion": "rtl",
            }, fh)
        lifecycle = load_manifest(lifecycle_dir)
        assert lifecycle.preconditions == ["airborne"] and lifecycle.completion == "rtl"
        with open(os.path.join(lifecycle_dir, "manifest.json"), "w") as fh:
            json.dump({
                "schema_version": 1, "id": "patrol", "name": "patrol", "version": "1",
                "entrypoint": "plugin.py:Skill", "preconditions": ["teleport"],
            }, fh)
        try:
            load_manifest(lifecycle_dir)
        except SkillManifestError as exc:
            assert exc.code == "invalid_manifest"
        else:
            raise AssertionError("非法生命周期契约应被拒绝")
        print("  manifest v1 向后兼容并严格校验生命周期契约 ✅")

        # 符号链接逃逸
        link_dir = os.path.join(tmp, "link")
        os.makedirs(link_dir)
        with open(os.path.join(link_dir, "plugin.py"), "w") as fh:
            fh.write("class Skill: pass\n")
        os.symlink("/etc/passwd", os.path.join(link_dir, "leak"))
        try:
            validate_tree(link_dir)
        except SkillManifestError as exc:
            assert exc.code == "symlink_not_allowed"
        else:
            raise AssertionError("符号链接应被拒绝")
        print("  符号链接逃逸被拒绝 ✅")

    print("Skill 测试全部通过 ✅")


if __name__ == "__main__":
    main()
