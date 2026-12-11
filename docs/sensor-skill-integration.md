# 传感器与组合 Skill 接口

## 外部输入

感知进程保留原始视频、深度图和点云，向当前用户 Runtime 的 Unix socket 调用
`sensor.ingest`。参数包含 `vehicle`、`sensor_id`、`frame`。
`frame` 包含 `sequence`、`sample_time`、`clock_domain`、`frame_id`、
`unit`、`calibration_id`、`raw_ref`、`summary`，可选 `quality`（0 到 1）。
生产端先将采样时间映射到 Runtime 主机单调时钟，再标明 `host_monotonic`。
`raw_ref` 应唯一指向单帧。Runtime 保留引用，原始样本由生产端保存。

| 输入 | 摘要 |
| --- | --- |
| `lidar`、`front_depth` | `sectors: [[起始方位度, 结束方位度, 最小距离], ...]`，方位先转为机体 FRD。距离支持米或厘米。 |
| `front_rgb`、`down_rgb` | `detections` 包含 ID、类型、置信度、归一化像素中心。定距需 `distance_m` 与 `position_ned`，ArUco 需真实 `marker_size_m`。 |
| `vio`、`lio` | `position`、`origin_id`，支持本地 NED 或 ENU 与米或厘米。 |
| 飞控定位、姿态、电池 | 从 MAVLink 遥测缓存读取。 |

`flight_check.run` 返回源健康、年龄、频率、可用能力、转换后的摘要和消费记录。
飞控启动时间回退后，应重新建立 Runtime 会话以清除旧遥测时间基准。
外部定位摘要可登记和查询，飞控 EKF 仍由飞控配置决定。
巡航可显式指定 `position_source` 为 `vio` 或 `lio`，并填写 `pose_origin_id`。
轨迹仍在飞控本地 NED 下执行，外部源断流、参考原点不匹配或位置差超过 0.5 米时停止。

## 主任务与护航

v2 包声明 `primary`、`guard` 或 `diagnostic`。复用 v1 原字段。
启动主任务时，`guards` 以护航 ID 为键、护航参数对象为值。例如：

```json
{
  "skill_id": "geometry",
  "vehicle": {"link_id": "primary", "sysid": 1, "compid": 1},
  "parameters": {"instruction": "画边长3米的方"},
  "guards": {"geofence_guard": {"bounds_ned": "[[-15,15],[-15,15],[-12,-1]]", "margin_m": 0.5}}
}
```

GUI Skill 面板分别填写启动参数和护航 JSON。CLI 用 `runtime-call skill.start`
传入同一对象，MCP 用 `skill.start`。桌面 AI 的执行按钮接受
`执行 Skill geometry {"parameters":{...},"guards":{...}}`，目标取当前所选飞控。
`skill.list` 查询进程状态与结构化结果。控制动作的状态与位置、偏航采样通过
`control.status` 查询。

巡航用 `waypoints_ned`、环绕用 `poi_ne` 与 `radius_m`、覆盖和搜索用
`region_ne` 与 `spacing_m`。配置文件内的坐标数组使用 JSON 字符串。
区域覆盖指定 `footprint_width_m` 后根据实飞遥测采样给出覆盖比例估算。
巡航要求避障时设置 `require_avoidance: true`，并明确选择 `lidar_avoid`
或 `depth_avoid`。护航对经过加速度限幅的指令复核净空和围栏；无可行方向时退出。
前视深度按提交的扇区和前视边界限制候选方向。

视觉任务只读取指定标定和 ID 的结构化检测。搜索按航带推进，在分段边界检查目标。
跟随基于连续、带尺度的检测进行有限距离修正。ArUco 对中和低高度下降收敛后，
把最后一段交给飞控降落并等待落地遥测。护航约束在 Runtime 内与主轨迹一起执行，
原始感知与主任务插件进程均通过各自接口输入。
