# 配置化模块流程

以 JSON 声明模块、参数和上游输出，类似 YOLO 将模型定义与运行入口分开。流程复用现有 Runtime。

- [registry.py](registry.py) 登记《汇报.txt》中的底层框架、Agent 和安全约束模块。
- [runner.py](runner.py) 检查顺序、步骤 ID 和引用，按顺序执行并汇总结果。
- [cli.py](cli.py) 提供列举、预览与运行入口。
- [diagnostics.json](../../examples/pipelines/diagnostics.json) 串接链路、遥测、知识库和日志。车辆标识由配置提供，知识库接收遥测模块返回的 `key`。

```bash
python -m qgc_agent pipeline --list
python -m qgc_agent pipeline examples/pipelines/diagnostics.json --plan
python -m qgc_agent pipeline examples/pipelines/diagnostics.json
```

实际运行需要 Runtime IPC 已启动。外部输入通过 `{"$ref":"inputs.vehicle"}` 引用，已完成步骤通过 `{"$ref":"telemetry.key"}` 引用。编译阶段拒绝重复 ID、未知模块或向后引用。运行前发现预留模块会拒绝整个流程。Runtime 调用失败时停止后续步骤。已完成步骤保留其结果与副作用。

Python 可直接调用 `run_pipeline(spec, client.call)`。新增可执行模块时，在注册表中绑定有明确参数和结果契约的 Runtime 方法。并行调度、自动策略切换等预留项可在列表和预览中查看。

## 组合意图与条件

[意图查询示例](../../examples/pipelines/intent_check.json) 将“解锁了吗？”交给 `intent` 分类，然后把输出的 `kind` 传给 `task_conditions` 判断是否等于 `query`。两个步骤均可在 Runtime 已启动、未连接飞行器时调用。条件步骤返回比较结果，流程仍按顺序推进。

`--list` 的 `required` 列出模块必填参数名。`--plan` 检查已知输入路径、步骤顺序和必填参数名。引用已有步骤的动态输出字段在运行时解析。数组用十进制下标访问，例如 `inputs.vehicles.0`。缺少字段的错误会包含步骤 ID 和引用路径。

## 按条件执行

[电量分支示例](../../examples/pipelines/battery_branches.json) 从已启用的 flight_check 读取所选飞行器的电量百分比。低于 30% 时读取近期事件，电量缺失或无法比较时查询链路状态。电量达到 30% 时跳过两项附加查询。体检会将已过期或缺失的电量值返回为 null，因此它们进入 unknown 分支。运行前将 inputs.vehicle 改为实际飞行器标识。

在步骤上写 `"when": {"step": "low_battery", "is": "met"}` 即可设定执行条件。`step` 引用前面一个 `task_conditions` 的 ID。`is` 可以是 `met`（满足）、`unmet`（不满足）或 `unknown`（无法判断）。同一个条件可以供多个步骤使用。

- 不匹配的步骤返回 `state: skipped` 和观测到的条件状态，并跳过该次 IPC 调用。
- 若步骤的参数或条件依赖一个已跳过的步骤，该步骤也跳过，结果中列出依赖 ID。独立步骤继续执行。
- 条件服务返回的状态和值必须一致。格式错误和 Runtime 调用失败仍会终止流程。未知观测通过显式的 unknown 分支处理。
- `--plan` 展示每步引用的上游 ID 和执行条件。预览不读取现场遥测。

[前视深度健康流程](../../examples/pipelines/depth_health.json) 调用 sensor_status 读取 front_depth，返回来源最近的摘要和健康原因。当状态为 OFFLINE 时附带最近的 Runtime 事件。运行前将 inputs.vehicle 设为要观察的目标。

## 按《汇报.txt》替换与组合模块

[模块分层清单](modules/README.md) 将底层框架 8 项、Agent 7 项、安全约束 4 项逐项映射到独立契约文件，并标出算法或服务的源码归属。各文件声明稳定 ID、必填输入、返回对象或数组、必需输出字段。注册表汇集契约，运行器只按契约分发。带「预留」的 ID 可供后续实现注册。

### 用配置切换实现

步骤使用模块 ID，通过 `$ref` 传递结果，通过 `when` 表达条件。顶层 `providers` 为选定模块指定实现。已有配置默认使用 Runtime。同一流程中可以同时使用 Runtime 模块与本地实现。[本地条件示例](../../examples/pipelines/local_conditions.json) 用两次条件判断展示该用法。删除示例中的 providers 即可经 IPC 调用同一个条件算法。

```bash
python -m qgc_agent pipeline examples/pipelines/local_conditions.json --plan
python -m qgc_agent pipeline examples/pipelines/local_conditions.json
```

### 在 Python 中替换某一个模块

```python
from qgc_agent.pipeline import DEFAULT_REGISTRY, run_pipeline

def recorded_events(args):
    events = [{"kind": "replay_started"}, {"kind": "sample_received"}]
    return events[:args.get("limit", len(events))]

registry = DEFAULT_REGISTRY.with_provider("logs", "replay", recorded_events)
spec = {
    "version": 1,
    "providers": {"logs": "replay"},
    "steps": [{"id": "history", "module": "logs", "args": {"limit": 1}}],
}
results = run_pipeline(spec, registry=registry)
```

替换函数接收解析后的参数字典，返回业务结果。运行器检查结果容器和契约声明的必需字段，再允许下游读取。嵌套字段、单位、新鲜度和业务完成条件仍由所属模块校验。注册实现会返回独立的注册表，当前流程之外的调用不受影响。新模块可用 `with_module(id, Module(...))` 添加契约，再用 `with_provider` 绑定实现。配置中的名字只查已登记项。

当前替换范围是配置化流程。GUI 或 MCP 直接调用 Runtime 的已有入口仍使用其原服务。
