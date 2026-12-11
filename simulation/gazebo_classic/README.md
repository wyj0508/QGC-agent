# PX4 Iris 四旋翼与 Gazebo Classic 传感器

这个场景使用 PX4 1.14.4 的 Iris 机体、四电机动力学、碰撞体和 SITL 插件。启动时把其已构建 SDF 加载进本项目的场景，再按开关添加独立的传感器输出。飞到场景内的橙色墙前可以观察扫描和深度变化，地面是平面，便于观察下视测距。

## 启动与开关

```bash
cd simulation/gazebo_classic
./start.sh
DEPTH_CAMERA=0 DOWN_RGB=0 ./start.sh
HEADLESS=1 GPS=0 ./start.sh
```

所有传感器默认开启。开关可通过环境变量传入，也可修改 `start.sh` 顶部默认值。无显示环境下，渲染相机会使用 `xvfb-run`。默认使用 `~/px4/PX4-Autopilot-1.14.4` 和其 `build/px4_sitl_default`，可通过 `PX4_DIR` 和 `PX4_BUILD` 覆盖。启用相机时需要 CMake、C++ 编译器、Gazebo Classic 和 OGRE 开发文件。Agent 的 Python 环境需要 NumPy 和带 `aruco` 模块的 OpenCV，例如 `opencv-contrib-python`。

| 开关 | 输出 | Gazebo 话题定位 |
| --- | --- | --- |
| `IMU` | 100 Hz 惯导观测，含三轴角速度和加速度 | `/gazebo/sensor_lab/iris/base_link/qgc_imu/imu` |
| `LIDAR_3D` | 10 Hz 360° 多线距离，360 水平 × 16 竖直采样 | `/gazebo/sensor_lab/iris/base_link/lidar_3d/scan` |
| `GROUND_RANGE` | 30 Hz 下视单束距离 | `/gazebo/sensor_lab/iris/base_link/ground_range/scan` |
| `DEPTH_CAMERA` | 15 Hz 前视深度图，320 × 240，单通道 float32，单位米 | `/gazebo/sensor_lab/iris/base_link/front_depth/image` |
| `FRONT_RGB` | 20 Hz 前视图像，640 × 480 | `/gazebo/sensor_lab/iris/base_link/front_rgb/image` |
| `DOWN_RGB` | 20 Hz 下视图像，640 × 480 | `/gazebo/sensor_lab/iris/base_link/down_rgb/image` |
| `GPS` | 5 Hz 经纬度、高程及速度 | `/gazebo/sensor_lab/iris/base_link/qgc_gps/fix` |

这里的 IMU 和 GPS 开关只控制为消费者增加的 Gazebo 输出。Iris 原有 IMU、GPS、磁力计和气压计仍供 PX4 闭环使用。启动时只管理本脚本启动的进程，PX4 MAVLink 仍使用其默认本地端口。另一个 PX4 实例占用原端口时应先停止对应实例。按 Ctrl+C 退出，日志留在启动时打印的目录。

终端显示的 Master 地址用于 Gazebo Classic Transport，浏览器无法用它打开场景。默认启动的 `gzclient` 会显示场景，也可以在另一个终端用相同的 Master 查看话题。本机 QGC 通过 UDP 14550 接收 PX4 遥测。进程提前退出时，脚本会显示对应日志的路径和末尾内容。

想检查 SDF 时可以用 `--generate-only` 输出场景而不启动仿真。

```bash
export GAZEBO_MASTER_URI=http://127.0.0.1:11346
gz topic -l
gz topic -i /gazebo/sensor_lab/iris/base_link/lidar_3d/scan
gz topic -z /gazebo/sensor_lab/iris/base_link/front_depth/image -d 4
```

传感器数据通过 Gazebo Classic Transport 提供。QGC 可通过 PX4 的 MAVLink 接口查看飞控遥测。Agent 会从本机仿真会话读取前视 RGB、下视 RGB 和前视深度，跟随当前链路发布视觉检测与深度扇区。

## 绕墙测试

运行 `./start.sh` 启动仿真。项目根目录的 `./run.sh` 启动普通 QGC-Agent 会话。链路启动后，Agent 会识别本机 `sensor_lab` 的 PX4 SITL 实例，将激光扫描转换为机体 FRD 方位扇区，并直接送入传感器注册表。Agent 与 Gazebo 可以按任意顺序启动。

保持机头朝向墙，解锁并起飞到约 2.5 米。提交「直行20m并且避障」并确认预览。本场景的前方航点避障任务可以仅使用 `lidar_avoid`。如果当前任务配置已提供围栏，则同时使用 `geofence_guard`。测距不再更新时，护航会停止运动。

## 地图测试区

| 地图位置 | 测试方法 |
| --- | --- |
| 蓝色起降坪 | 起飞后靠近坪面上方测试 ArUco 7 精准降落 |
| 青色网格练习区 | `飞到P1`，到点后测试画边长 2 米的方形或画半径 1 米的圆 |
| 白色航点标线 | 一、二、三条白线分别标出 P1、P2、P3，可逐点提交 `飞到P1`、`飞到P2`、`飞到P3` |
| 绿色 R1 巡检区 | `巡检R1`，查看分段航带和任务进度 |
| 橙色直线测试区 | 从起点沿初始机头方向测试雷达绕墙或前视深度避障 |
| 东南侧红色错列障碍 | 在有全向雷达覆盖的情况下，用于观察连续障碍前的局部避障行为 |

在默认配置下，Agent 从当前本机仿真会话读取 P1–P3 和 R1。航点按飞控本地北、东、下坐标配置，P1–P3 高度为 3 米。测试前先解锁并起飞，检查预览中选中的护航和航点。

## 视觉与深度测试

重启 Gazebo 和普通 QGC-Agent 会话，启动链路后查询「传感器状态」。默认场景用前方竖直标记 ID 23 测搜索与跟随，用起飞点的地面标记 ID 7 测精准降落，两个标记边长均为 0.8 米。保持初始机头方向，在起飞点上方约 2–2.5 米逐项测试。

| 指令 | 观察结果 |
| --- | --- |
| `执行 Skill search_target` | 搜索区域内的 ID 23，结果包含是否发现及本地位置 |
| `执行 Skill visual_follow` | 接近静止的 ID 23，测试约 3 米定距；可用 `{"parameters":{"distance_m":3,"duration_s":20}}` 改参数 |
| `执行 Skill aruco_land` | 从起飞点附近对准地面 ID 7，下降后交给 PX4 降落 |
| `前进10米，深度避障` | 检查预览选中的 `depth_avoid`。前方受阻且视场内没有可行方向时停止 |

视觉 Skill 的默认标定、目标、搜索区域和护航只在已识别的本机仿真会话填入。精准降落可从起飞点上方单独试飞，确保标记处在下视相机视野内。

将飞行器停在 ArUco 7 所在的起降坪上，可以一次预览并确认以下组合任务。

```text
解锁，起飞2.5m，前进10m避障，避障返回起点上空4m盘旋3m半径圆，寻找ArUco 7 找到识别后精准降落
```

起点和机头方向以生成预览时的飞控遥测为准。飞机在前方航点升至返场高度，再带雷达护航返回并盘旋一圈。盘旋后回到起点上空，下视相机识别到匹配的地面标记才启动精准降落。测距、标记和飞控状态在任务运行中持续检查。

各阶段也可以单独提交。`返回起点上空` 和 `避障返回起点上空` 使用 PX4 已记录的起飞点，保持当前高度并带雷达护航。`避障返回起点上空4m盘旋3m半径圆` 返回后绕起飞点盘旋一圈。`盘旋3m半径圆` 以当前位置为圆心，保持当前高度。`找ArUco 7 找到识别后精准降落` 从当前位置用下视相机寻找标记，识别后才开始降落。

## 子目录与组合

- [models](models/README.md) 合成四旋翼传感器配置。
- [worlds](worlds/README.md) 提供场景模板。
- [plugins](plugins/README.md) 将渲染得到的深度图发布到 Gazebo 话题。
