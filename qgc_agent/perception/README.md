# 感知摘要与遥测

telemetry.py 缓存飞控快照。sensors.py 接收外部摘要并报告健康，将外部数据转换为算法和控制层统一读取的格式。

## 子目录与组合

- [coordinates](coordinates/README.md) 提供单位、参考系、姿态、时钟映射与定位候选。
- [capture](capture/README.md) 使用注册表的新帧和原图引用，并行保存照片。

- [sensors](sensors/README.md) 管理数据类型登记、摘要校验和健康快照。
- [bridges](bridges/README.md) 提供机载电脑与仿真数据适配接口。
