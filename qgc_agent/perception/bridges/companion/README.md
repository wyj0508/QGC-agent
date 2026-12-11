# 机载感知接入

状态：接口骨架，待接运行时。

接收机载端观测，后续由适配器完成标定、时钟映射和摘要上报。覆盖 IMU、光流、测距、雷达和相机。

- [contracts.py](contracts.py) 定义 `CompanionFrame` 数据结构。
- [__init__.py](__init__.py) 标识 Python 子包。
