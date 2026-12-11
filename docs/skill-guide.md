# QGC-Agent Skill 使用手册

当前产品包包含 12 个 Skill。另有一个可手动部署的 `timed_motion` 开发示例。下表中的输入是实际启动参数或传感器数据，输出是 Runtime 能读取的结果。这里列出的是当前代码支持的接口，飞控和传感器的现场可用性取决于连接、标定、数据新鲜度和固件能力。

## 怎么启动和查看结果

1. 启动 QGC-Agent 链路并选择目标飞控。打开「Skill」面板，确认该 Skill 已启用。
2. 选中主任务，在「启动参数」中填写 JSON。仅接收 `instruction` 的 Skill 也可直接填写指令文字。把护航配置填入「护航」栏，再点「启动」。
3. 需要中断时选中主任务点「停止」。诊断可在飞行期间并发查询，护航随主任务工作。
4. 用 `skill.list` 查看包、运行状态、错误、关联 `action_id` 和结构化 `result`。用 `control.status` 查询动作终态和轨迹遥测。降落结果以 `landed_confirmed` 为准，返航和全球坐标指令的 ACK 表示飞控接受命令。

桌面 AI 的「执行」支持显式指定 Skill。下面是一个带围栏的几何路径示例，目标取界面当前所选飞控。

```text
执行 Skill geometry {"parameters":{"instruction":"画边长3米的方"},"guards":{"geofence_guard":{"bounds_ned":"[[-15,15],[-15,15],[-12,-1]]","margin_m":0.5}}}
```

同一个请求可通过 MCP `skill.start` 或项目目录下的 CLI 提交。示例中的飞控标识和围栏需要换成现场配置。

```bash
python3 -m qgc_agent runtime-call skill.start '{"skill_id":"geometry","vehicle":{"link_id":"primary","sysid":1,"compid":1},"parameters":{"instruction":"画边长3米的方"},"guards":{"geofence_guard":{"bounds_ned":"[[-15,15],[-15,15],[-12,-1]]","margin_m":0.5}}}'
python3 -m qgc_agent runtime-call skill.list
```

## 主任务

运动 Skill 通过统一控制服务执行。轨迹任务需要飞控支持相应的 OFFBOARD 控制，并能提供新鲜的本地位置、速度、心跳和空中状态。坐标按本地 NED 表达，即北、东、下，长度单位是米。例如 `[4,0,-5]` 表示距本地原点北 4 米、东 0 米、高 5 米。坐标数组类启动参数当前使用 **JSON 字符串**，例如 `"poi_ne":"[4,0]"`。

| Skill | 能做什么 | 所需传感器或遥测 | 启动输入 | 输出或完成判据 |
| --- | --- | --- | --- | --- |
| `qgc_ops` | 解锁、上锁、起飞、降落、返航、飞往全球坐标 | 飞控心跳。起飞或降落依赖落地状态，全球坐标飞行需要新鲜全球定位 | `instruction`，如 `起飞 5m`、`降落`、`飞到 47.3977,8.5456,20m` | 动作 ID、状态和可用的 MAVLink ACK。起飞完成表示已确认离地。降落完成表示已确认落地。|
| `geometry` | 从当前位置生成水平圆或正方形路径 | 飞控本地位置、速度和 OFFBOARD 运动能力 | `instruction`，如 `画 r=2m 的圆` 或 `画边长 3m 的方`。圆半径 1–12 米，方形边长 1–20 米。可配围栏护航 | 相对路径、动作进度、位置采样和退出 OFFBOARD 结果 |
| `orbit_poi` | 按指定半径绕兴趣点一圈，机头朝向兴趣点 | 飞控本地位置、速度、姿态和偏航遥测 | `poi_ne`，如 `"[4,0]"`。另有 `radius_m` 和 `speed_mps`，默认 2 和 0.5。须配围栏护航 | 航点和分段结果。动作记录含轨迹、偏航采样和阶段终态 |
| `path_cruise` | 按给定航点顺序分段巡航，使用前视目标和终点减速 | 飞控本地位置和速度。选择 `vio` 或 `lio` 时还需对应外部定位和参考原点 | `waypoints_ned`，如 `"[[2,0,-5],[4,0,-5],[4,3,-5]]"`。可设 `speed_mps`、`lookahead_m`、`position_source` 和 `pose_origin_id`。须配围栏护航。`require_avoidance: true` 时还须选择一种测距护航 | 达到的航点数、动作分段数、各段实际位置采样和退出状态 |
| `area_survey` | 按航带或可选网格扫掠覆盖一个矩形区域 | 飞控本地位置和速度。覆盖比例估算使用配置的观测足迹宽度与位置采样 | `region_ne`，如 `"[[0,0],[10,10]]"`。可设 `spacing_m`、`speed_mps`、`footprint_width_m`、`planner`。默认 `lanes`，可选 `grid_sweep`。须配围栏护航 | 航带间距或网格点统计、轨迹和完成状态。足迹宽度大于零时返回估算覆盖比例 |
| `search_target` | 在矩形区域内搜索指定 ID，在分段边界判定发现结果 | 飞控本地位置和速度。前视 RGB 检测需带标定 ID、置信度及目标本地 NED 位置。还需避障护航对应的测距源 | `target_id`、`target_kind`（`object` 或 `aruco`）、`calibration_id`、`min_confidence`、`region_ne`、`spacing_m`、`speed_mps`、`planner`。须配围栏和一种测距护航 | `found`。找到时返回结构化目标，包含 ID、采样时间、参考系、置信度和坐标 |
| `visual_follow` | 对同一已知目标做有限距离修正，按设定距离跟随 | 飞控本地位置和速度。前视 RGB 检测必须带同一目标的本地 NED 位置和经标定的距离。还需测距护航 | `target_id`、`target_kind`、`calibration_id`、`min_confidence`、`distance_m`、`duration_s`。默认 5 米和 20 秒。须配围栏和一种测距护航 | 目标观测、期望间距、最近一次距离以及动作终态。目标丢失或缺少尺度时退出 |
| `aruco_land` | 对指定地面 ArUco 标记水平对中并受控下降，然后交给飞控降落 | 飞控本地位置、速度和落地状态。下视 RGB 需有相机标定、标记 ID、真实尺寸和标记的本地 NED 位置。还需测距护航 | `target_id`，如字符串 `"7"`。另有 `calibration_id`、`min_confidence`、`marker_size_m`、`disarm_on_land`。须配围栏和一种测距护航 | 目标标记和 `landed_confirmed`。启用落地上锁时，收到落地确认后提交上锁 |

## 护航与诊断

| Skill | 能做什么 | 所需传感器或遥测 | 输入 | 输出 |
| --- | --- | --- | --- | --- |
| `geofence_guard` | 约束轨迹、围栏余量和制动位置。可叠加水平多边形 | 飞控本地位置和速度 | `guards.geofence_guard` 中填写 `bounds_ned`、`margin_m`。可选 `polygon_ne`，格式为北、东顶点数组的 JSON 字符串，需要 Shapely | 约束判定。越界时返回受阻原因，由统一控制服务退出 |
| `lidar_avoid` | 根据激光扇区检查净空，以势场项给可行绕行方向排序 | 激光雷达的 `lidar` 扇区距离摘要，飞控姿态、本地位置和速度 | `guards.lidar_avoid` 中填写 `clearance_m`，默认 1 米。扇区数据提供方位区间及最小距离 | 通过、候选速度或明确受阻。可行性取决于当前测得的覆盖和净空 |
| `depth_avoid` | 根据前视深度检查净空，并按视场限制可行运动方向 | 前视深度相机的 `front_depth` 扇区距离摘要，飞控姿态、本地位置和速度 | `guards.depth_avoid` 中填写 `clearance_m`，默认 1 米。扇区须转换到机体 FRD | 通过、视场内候选速度或明确受阻。只有前视覆盖时，侧后方向不能用于避障 |
| `flight_check` | 只读查询飞行状态及每路输入的健康 | 按已收到的飞控和外部传感器数据报告 | 目标飞控。使用 MCP `flight_check.run`，或在桌面点「查询」并输入「列出所有传感器、频率、数据年龄和可用能力」 | 电量、模式、高度、定位、GPS、落地状态和飞控健康，以及传感器频率、年龄、可用能力和消费记录。缺失或过期字段标明状态 |

护航通过主任务的 `guards` 配置启用，一次选择激光或前视深度中的一种。普通场地任务需要围栏。Agent 缺少边界时会询问，操作者可指定当前会话的本地 NED 围栏。项目自带的本机 Gazebo `sensor_lab` 前方航点避障可只用实时雷达护航。巡航和避障覆盖局部路径跟随与约束检查，复杂地图的全局寻路仍需单独接入。

## 外部输入和开发示例

相机、激光、深度和外部定位由感知进程向 `sensor.ingest` 提交摘要。每路摘要携带帧序号、主机单调采样时间、坐标系、单位、标定 ID 和原始帧引用。图像检测包含 ID、置信度和图像中心。定距跟随需要米制距离，搜索与对中需要本地 NED 位置。VIO/LIO 需要配置一致的参考原点，飞控融合仍由其自身配置决定。详细格式见 [传感器与组合 Skill 接口](sensor-skill-integration.md)，算法版本和可选依赖见 [上游算法说明](../third_party/README.md)。

`timed_motion` 位于 `examples/skills/timed_motion`，用于演示模块开发。手动部署后填写 `speed_mps` 和 `duration_s`，默认以 0.5 米/秒向本地正北运动 2 秒，然后悬停 1 秒。需要新鲜的本地位置、速度和空中状态，输出速度及悬停动作的控制状态。

## 用 MCP 查询 Skill 数据契约

调用 `knowledge.describe` 获取已部署 Skill 的使用环境、参数、启停条件、输入输出数据 ID 和连接关系。例如查询跟随 Skill：

```json
{"name":"knowledge.describe","arguments":{"skill_id":"visual_follow"}}
```

返回的 `definitions` 为数据字典，`skills` 为契约，`links` 为端口匹配，`observations` 为可选飞行器快照。未部署时 `skills` 为空。表结构与维护入口见 [SQLite 知识库](../qgc_agent/knowledge/storage/README.md)。
