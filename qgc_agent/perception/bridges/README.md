# 外部数据桥

[contracts.py](contracts.py) 预留数据适配器和摘要接收端接口。机载电脑、仿真和回放的适配器可单独放文件，生产端读取原始数据并转换成现有 `sensor.ingest` 摘要。接收端有现成的 SensorRegistry。跨机器适配器需映射采样时间到接收端时钟。

[Gazebo Classic 雷达适配器](gazebo_classic.py) 随 Runtime 启停。它识别项目启动的本机 `sensor_lab`，并将激光扇区直接写入该飞控对应的 SensorRegistry。机载端驱动、陀螺仪、光流和下视测距的摘要定义待接入。

- [机载感知接入](companion/README.md) · 接口骨架
