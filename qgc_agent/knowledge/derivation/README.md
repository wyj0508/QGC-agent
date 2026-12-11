# 数据推导

[service.py](service.py) 实现外部定位偏航角 `yaw_rad` 的计算，并向知识库公布两条转换规则。[contracts.py](contracts.py) 定义转换器的标识和输入、输出字段。

| 环节 | 数据契约 |
| --- | --- |
| 输入 | 同一飞行器的 `vio` 或 `lio` 摘要，健康状态为 `OK`，含 `summary.orientation_wxyz`。传感器注册表接收时负责单位、姿态归一化和参考系转换。 |
| 选源 | 依次检查 VIO、LIO，取第一个满足条件的输入。两路都不满足时输出为空。 |
| 输出 | `value` 为 LOCAL_NED 下的弧度值。`source` 指出输入 ID，`derivation_id` 指出本次转换，`age_s` 为输入年龄。已提供的采样时间、原始样本引用和标定 ID 随结果传递。 |

在聊天框问“偏航角从哪里来？”可以查看可选路径和本次采用的路径。飞控通过 ATTITUDE 上报的欧拉姿态另存于 `fc_attitude`。此处的来源选择只用于只读数据推导。
