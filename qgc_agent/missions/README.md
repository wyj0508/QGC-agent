# 配置化长任务

planning.py 把已配置的目标编译成依赖步骤，matching.py 将需求与实时输入匹配。execution.py 串行执行、复核条件并交接结果，service.py 管理确认后的运行和检查点。四者通过 Runtime 与同一套 Skill 和控制服务组合。

## 子目录与组合

- [admission](admission/README.md) 提供飞行和相机任务的准入状态和原因。规划任务服务负责等待复核，感知层的拍摄服务独立等待图像。

## 实现子目录

- [planning](planning/README.md) 计划生成、校验与依赖装配。
- [execution](execution/README.md) 步骤执行及结果交接。

- [条件任务](conditions/README.md) · 接口骨架

- [环境事件与策略评估](strategy/README.md) · 接口骨架
