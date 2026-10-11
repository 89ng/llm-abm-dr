# SWE 2 工作分配提示

每个任务提供整个handoff_swe2文档包和同一个开发仓库的独立分支。新任务首先读取00_START_HERE和对应工作包，不能依赖其他智能体的聊天记忆。

## 任务 M0

> 在本项目建立WSL/Linux开发与可复现基线。先读docs/handoff/02_PROJECT_CONTEXT.md、03_SHARED_CONTRACT.md和tasks/M0_ENV_BASELINE.md。固定Hailan AS1源码和AS2参考提交，解决包安装、路径、二进制和实际导入链问题，交付公共契约0.1、虚构examples校验和无API preflight。保留原始输入与原样fork。你的修改范围是环境、公共类型、launcher骨架及基线诊断；其他工作包负责行为、物理和数据。先完成离线验收，再在明确预算下准备小规模live-smoke。交付可合并提交、测试结果、依赖/来源manifest和后续模块使用方法。

## 任务 M1

> 实现LLM居民链路。先读公共背景、接口和tasks/M1_LLM_RUNTIME.md，基于M0接口提交开发。修正实际community行为接线，完善OpenAI-compatible API工具调用、thinking设置、非阻塞重试、全局配额和统计；接入舒适事件与受约束动作。热物理只通过公共接口调用。工程修复与反思频率等行为变化分开提交。先使用mock和scripted反馈验收，不默认启动付费500人实验。交付实现、离线故障测试和受控小试步骤。

## 任务 M2

> 实现共享建筑热物理后端。先读公共接口、04_THERMAL_CONTROLS.md、06_ACCEPTANCE_MATRIX.md和tasks/M2_THERMAL_PHYSICS.md。提供1R1C CPU参考、四种设备模式、舒适评价和分载能核算；随后实现可选2R2C与批量JAX。人的接受/调温决策不写进物理后端。使用完全虚构fixtures先独立开发，再消费M3标准数据与M4动作。交付物理不变量、时间步/CPU-GPU测试、参数来源和明确的模型假设。

## 任务 M3

> 实现数据适配和定时回放。先读05_REPLAY_TESTING.md、file_manifest.csv和tasks/M3_DATA_REPLAY.md。当前旧数据ID对齐是阶段性兼容工作，新同事数据直接采用统一ID。建立旧输入的版本化映射、跨日时间和能量守恒重采样，提供fast/paced/fault回放、水位完成标记、合法/坏数据fixtures，以及未来生成器adapter协议。问卷在线反馈由M4实现，你提供标准字段与组合接线。真实raw只在指定受控路径读取，对外导出必要的匿名数值。交付可复现转换和独立运行示例。

## 任务 M4

> 实现首阶段问卷参数化舒适反馈模型。先读09_SURVEY_FEEDBACK_POLICY.md、公共接口和tasks/M4_SURVEY_FEEDBACK.md。活动、占用和电器负荷可沿用归档回放，但你的政策须根据实时温度、持续不适、问卷倾向和DR状态调整设定点或撤回DR。问卷comfort等级不能当成数值温度；使用明确来源的T_pref和舒适带先验。实现持久trait、按事件接受、累计hazard、延迟/cooldown与完整RNG恢复。通过与LLM相同的resolver/backend接口，不直接改温度。交付固定种子闭环测试、字段映射与假设配置；不声称已替代同事尚未交付的完整活动生成器。

## 任务 M5

> 集成并验证整个项目。先读全部共同规格与tasks/M5_INTEGRATION_RCP.md，在M0至M4接口提交合并后工作。实现唯一因果时钟、ActionResolver、共用物理、反馈和一致checkpoint，完成固定动作公平性、两类政策闭环、运输乱序和恢复测试。先离线再受控live-smoke，最后按用户提供的RCP账户与路径部署。报告速度、token、失败、行为、舒适和分载能指标。容器、上传和提交任务分别验证；不把未执行步骤记为成功。

## 每个任务的交付格式

给出分支/提交、修改范围、依赖接口版本、实际执行的测试与结果、运行manifest、可复制的Linux命令、尚未完成的外部依赖。接口变更需让集成负责人统一合并，不能各自改出不兼容版本。
