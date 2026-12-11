# 按《汇报.txt》查找可拼接模块

每一行对应原文一项。点开契约文件可看到稳定模块名、必填参数、结果结构和默认 Runtime 方法。实现目录相对于 qgc_agent。

## 基础功能框架

| 原文 | 职责与契约文件 | 流程模块 | 实现归属 |
| --- | --- | --- | --- |
| 1 | [通信和机载输入](foundation/transport.py) | `relay`、`telemetry`、`sensor_status`、`sensor_ingest`、`companion_bridge`（预留） | transport、perception |
| 2 | [标准数据类型](foundation/data.py) | `data_catalog` | knowledge/storage |
| 3 | [Skill 输入输出接口](foundation/interfaces.py) | `skill_contract` | interfaces、knowledge/storage |
| 4 | [Skill 适用环境与启停条件](foundation/lifecycle.py) | `skill_list` | skills |
| 5 | [知识库与数据关联](foundation/knowledge.py) | `knowledge` | knowledge |
| 6 | [运行日志](foundation/logs.py) | `logs` | operations |
| 7 | [机身自检](foundation/diagnostics.py) | `self_check` | perception、runtime.py |
| 8 | [行业文件对接](foundation/industry.py) | `industry_import`（预留） | 待选定具体行业格式 |

## Agent 任务编排

| 原文 | 职责与契约文件 | 流程模块 | 实现归属 |
| --- | --- | --- | --- |
| 1 | [语义分类](agent/intent.py) | `intent` | agent/intent |
| 2 | [简单指令与能力匹配](agent/matching.py) | `skill_match` | agent/profiles |
| 3 | [任务拆解与规划](agent/planning.py) | `geometry_plan`、`task_plan`（预留）、`task_status` | agent/planning、missions/planning |
| 4 | [条件与结果交接](agent/conditions.py) | `task_conditions` | missions/conditions |
| 5 | [并行资源调度](agent/parallel.py) | `parallel_tasks`（预留） | missions、perception/capture |
| 6 | [数据依赖与推导](agent/derivation.py) | `derivation` | knowledge/derivation |
| 7 | [环境策略重选](agent/strategy.py) | `adaptive_strategy`（预留） | missions/strategy |

## 安全约束

| 原文 | 职责与契约文件 | 流程模块 | 实现归属 |
| --- | --- | --- | --- |
| 1 | [运行探针](assurance/probes.py) | `probe` | assurance/monitoring |
| 2 | [任务权限](assurance/permissions.py) | `permissions`（预留） | assurance/permissions |
| 3 | [持续风险检测](assurance/detection.py) | `continuous_detection`（预留） | skills/guards.py |
| 4 | [异常记录](assurance/risk.py) | `risk_log`（预留） | assurance/risk_log |

