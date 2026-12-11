# Agent 意图与规划

api.py 和 chat.py 处理模型接口，orchestrator.py 路由查询和动作。planner.py 校验模型数据，mission.py 定义通用 Skill 计划和依赖。配置化长任务由同级 missions 包承接。

## 实现子目录

- [conversation](conversation/README.md) 模型 API 与普通对话。
- [planning](planning/README.md) 计划生成、校验与依赖装配。
- [profiles](profiles/README.md) Agent 配置和能力匹配。

- [意图分类](intent/README.md) · 接口骨架
