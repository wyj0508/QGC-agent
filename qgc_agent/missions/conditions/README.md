# 条件求值

[contracts.py](contracts.py) 定义数据 ID、运算符和预期值。[evaluate.py](evaluate.py) 提供求值器和 Runtime 方法 `condition.evaluate`。流程模块名为 `task_conditions`。

传入 `condition` 和 `observations`。条件支持 `eq`、`gt`、`lt`，按 `data_id` 在观测字典中查值。输出 `state` 为 `met`、`unmet` 或 `unknown`，对应的 `value` 为 true、false 或 null。缺字段、观测类型不匹配或非有限数值返回未知。

该步骤只比较传入的数据。数据的新鲜度与来源仍由生产者提供。飞行任务的启动判定见 [admission](../admission/README.md)。
