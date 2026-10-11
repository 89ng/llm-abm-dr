# LLM 居民与建筑能源仿真开发交接

交付目标是一个可在 WSL 开发、在 EPFL RCP 运行的闭环仿真项目。LLM 居民与参数化随机居民通过同一接口观察舒适状态、提出设备目标调整，并使用同一建筑热物理、控制权限和能耗核算。主线延续 Hailan 的 AgentSociety 1.5.4 fork；AgentSociety 2 作为固定版本的设计参考和后续对照。

## 给 ZHANG Yufei 的使用顺序

1. 按 [Windows 到 WSL 的手动迁移](01_WSL_MANUAL_MOVE.md) 复制指定材料，原目录保留。
2. 将整个 `handoff_swe2` 文件夹放到新项目的 `docs/handoff/`。给外部 Devin 时发送文档交接 ZIP；原始问卷、人物传记和 thoughts 不在这个 ZIP 中。
3. 先分配 M0。它建立运行环境、固定仓库和公共接口。M0 的接口提交合并后，M1、M2、M3、M4 可以并行开发。
4. 每个 SWE-2 阅读 [项目背景](02_PROJECT_CONTEXT.md)、[公共接口](03_SHARED_CONTRACT.md) 和自己的任务书。用 [可复制的分工提示](08_DELEGATION_PROMPTS.md) 发起任务。
5. M5 负责集成和最终验证。真实随机活动生成器交付之前，先用既有活动轨迹加问卷参数化舒适反馈策略完成闭环，再接入同事的完整生成器。

## 工作分配

| 工作包 | 主要交付 | 依赖 | 任务书 |
|---|---|---|---|
| M0 环境与基线 | WSL 项目、两个固定版本仓库、正确包导入、公共类型和无 API 自检 | 手动文件准备 | [M0](tasks/M0_ENV_BASELINE.md) |
| M1 LLM 居民链路 | API 调用可靠性、定制逻辑接线、舒适事件和受约束动作 | M0 公共接口 | [M1](tasks/M1_LLM_RUNTIME.md) |
| M2 热物理与控制 | 共享 RC 后端、四种控制器、舒适评价、载能核算、CPU 和批量计算 | M0 公共接口 | [M2](tasks/M2_THERMAL_PHYSICS.md) |
| M3 数据适配与回放 | ID 对照、轨迹转换、定时投递、未来生成器适配接口 | M0 公共接口 | [M3](tasks/M3_DATA_REPLAY.md) |
| M4 问卷反馈策略 | 温度偏好参数、舒适响应、设定点调整与 DR 撤回 | M0 接口和 M3 字段规范 | [M4](tasks/M4_SURVEY_FEEDBACK.md) |
| M5 集成与 RCP | 因果调度、配对试验、恢复、容器、性能报告 | M1 至 M4 的接口实现 | [M5](tasks/M5_INTEGRATION_RCP.md) |

M1、M2、M3、M4 各自维护自己的分支或 checkout。公共接口由 M0 定版，随后只有集成负责人合并兼容性修改；修改接口时同时更新示例和对应适配器。

## 共同规格

- [热物理和设备控制规格](04_THERMAL_CONTROLS.md)
- [轨迹回放和分离测试](05_REPLAY_TESTING.md)
- [问卷参数化舒适反馈](09_SURVEY_FEEDBACK_POLICY.md)
- [验收矩阵](06_ACCEPTANCE_MATRIX.md)
- [源码与资料索引](07_SOURCE_INDEX.md)
- [人工复制清单](file_manifest.csv)
- [虚构数据接口示例](examples/README.md)

文中的项目目录、CLI 名称和类型是目标实现契约。M0 至 M5 应实现并验证这些接口；现有旧脚本入口在任务书中单独列出。实验默认离线运行，真实 LLM 调用由明确选择的运行模式、模型和预算启用。

## 决策摘要

采用一个共用物理后端，设备控制器可选 `ideal_room_tracking`、`wcc_fixed_terminal`、`wcc_proportional_terminal`、`wcc_hysteresis_terminal`。人的舒适反馈独立于设备控制，LLM 和随机策略都需要读取反馈并能够改变目标或撤回 DR。

1R1C 是第一阶段参考内核；两状态 RC 作为第二阶段可选实现，只有参数来源和分配假设明确时才参与比较。GPU 优化在 CPU 物理验收后开展。Modelica 和 BOPTEST 用于少量参考工况交叉检查，不作为每户每步的正式运行依赖。

固定轨迹负责活动、占用和非HVAC负荷；问卷参数化策略根据实时舒适反馈调整控制。该组合可用于热物理闭环测试和初版行为基线，但不等同于尚未交付的完整随机活动生成器。
