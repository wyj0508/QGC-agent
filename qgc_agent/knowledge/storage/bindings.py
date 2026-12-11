"""Map deployed manifests to the data catalog without changing manifest v1/v2."""

from dataclasses import asdict

from .catalog import ProfileCatalog

# Direction and payload are independent of the advertised product capability.
OUTPUTS = {
    "qgc_ops": ("control.command",), "geometry": ("control.setpoint",),
    "timed_motion": ("control.setpoint",), "orbit_poi": ("control.setpoint",),
    "path_cruise": ("control.setpoint",), "area_survey": ("control.setpoint",),
    "search_target": ("control.setpoint", "target.observation"),
    "visual_follow": ("control.setpoint",), "aruco_land": ("control.setpoint",),
    "flight_check": ("diagnostic.report",), "geofence_guard": ("guard.constraint",),
    "lidar_avoid": ("guard.constraint",), "depth_avoid": ("guard.constraint",),
}


ENVIRONMENTS = {
    "qgc_ops": ("具备对应 PX4 模式和遥测的飞控", "等待 ACK 与动作对应的遥测"),
    "geometry": ("有界局部飞行空间与新鲜本地位置", "轨迹结束后保持"),
    "timed_motion": ("有界局部飞行空间与新鲜本地位置", "计时动作完成"),
    "orbit_poi": ("有界空间、已知兴趣点及姿态", "完成指定圈数后保持"),
    "path_cruise": ("本地航点、定位及任务要求的护航", "到达末航点后保持"),
    "area_survey": ("已知巡检区域及有效航带参数", "航带耗尽后保持"),
    "search_target": ("标定前视图像、已知目标和搜索区域", "发现目标或搜索结束"),
    "visual_follow": ("前视检测具备位置与尺度", "时长到达或观测失效退出"),
    "aruco_land": ("标定下视相机和已知尺寸的 ArUco 标记", "确认落地或标志失效退出"),
    "flight_check": ("存在待查询的飞行器快照", "立即返回诊断"),
    "geofence_guard": ("配置局部边界且位置有效", "随主任务退出"),
    "lidar_avoid": ("雷达摘要健康且覆盖预期运动方向", "随主任务退出"),
    "depth_avoid": ("前视深度摘要可用且运动方向在覆盖范围", "随主任务退出"),
}


def build_catalog(records):
    definitions = {item.id: asdict(item) for item in ProfileCatalog().definitions()}
    aliases = {item["capability"]: item["id"] for item in definitions.values() if item["capability"]}
    contracts = []
    for record in records:
        manifest = record["manifest"]
        skill_id = manifest["id"]
        requirements = sorted(set(aliases.get(key, key) for key in manifest["requires"]))
        inputs = [key for key in requirements if key in definitions]
        outputs = list(OUTPUTS.get(skill_id, ()))
        optional_inputs = ["target.observation"] if skill_id == "visual_follow" else []
        environment, finish = ENVIRONMENTS.get(skill_id, (manifest["description"], "依清单和运行结果"))
        diagnostic = skill_id == "flight_check"
        contracts.append({
            "id": skill_id, "name": manifest.get("name", skill_id), "version": manifest["version"],
            "role": manifest.get("role", "primary"),
            "enabled": record.get("enabled", False), "environment": environment,
            "inputs": inputs, "optional_inputs": optional_inputs, "outputs": outputs,
            "unresolved_requirements": sorted(set(requirements) - set(inputs)),
            "provided_capabilities": manifest["provides"],
            "parameters": manifest["parameters"], "start_conditions": manifest["preconditions"],
            "completion": manifest["completion"], "finish_condition": finish,
            "start_tool": "flight_check.run" if diagnostic else ("skill.start" if manifest.get("role") != "guard" else None),
            "stop_tool": None if diagnostic or manifest.get("role") == "guard" else "skill.stop",
        })
    return list(definitions.values()), contracts
