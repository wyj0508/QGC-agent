# 意图分类

[classifier.py](classifier.py) 供聊天编排和 Runtime 的 `agent.intent` 复用。传入非空 `text`，得到意图 `kind`、现有编排路由 `route` 和状态查询字段 `fields`。例如“解锁了吗？”对应 `query`、`status` 和 `["armed"]`。文本规则无法判定的动作可能返回 `ambiguous`。

该接口只分类文本。查询结果本身不代表已读取飞行器状态。流程模块名为 `intent`。
