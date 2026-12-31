# 住宅居民能源闭环项目的 Codex 验收入口

本项目比较LLM居民与问卷参数化居民在住宅需求响应中的行为、能源影响和舒适代价。两类行为模型共用建筑、天气、设备、观测、控制权限和热物理后端，研究差异集中在居民的决策。

Devin的SWE-2团队负责实现、修复和内部测试。Codex负责独立技术与科学验收：读取实际实现、在固定版本上复跑关键测试、检查结果的物理和行为含义，提出可定位的问题并复验修复。

## 从这里开始

项目权威目录是本地WSL `/home/zhang/llm_abm`。应用显示名称可以是llm_agent，执行路径沿用llm_abm。正式代码、运行环境和实验结果以该Linux目录为准。

首次进入时：

1. 确认实际主机、shell和工作目录，读取已有Git状态及进度。按已完成工作选择验收范围。
2. 阅读 `docs/handoff/00_START_HERE.md`、`02_PROJECT_CONTEXT.md`、`03_SHARED_CONTRACT.md` 和 `06_ACCEPTANCE_MATRIX.md`。
3. 阅读 `docs/progress/IMPLEMENTATION_STATUS.md` 和 `DECISIONS.md`（若已生成），找到待验收模块、提交和输入配置。
4. 按问题补读热控制、回放和问卷反馈专项规格；固定待审查版本，再执行必要测试。
5. 在 `docs/reviews/` 写出验收结论、证据、阻塞问题与复验要求。向用户先说明当前模块能否用于下一阶段，以及影响该结论的关键问题。

2026年10月11日的迁移核查已确认必要数据、参考材料及交接包齐全，校验值匹配。生成本入口时，根目录有data、docs、references，尚未出现实现目录和进度文件。后续会话以实际目录、Git状态和最新进度判断工作起点。

## 阅读路线与资料优先级

当前用户追加要求和已接受的决策决定目标；交接包给出科学与接口规格；实现代码和可复现测试说明实际完成情况。历史对话、旧脚本和旧输出用于解释背景与差异。

| 要回答的问题 | 主要文件 |
|---|---|
| 项目要实现什么 | docs/handoff/02_PROJECT_CONTEXT.md |
| 模块怎样交换状态和动作 | docs/handoff/03_SHARED_CONTRACT.md |
| 热模型与设备控制如何定义 | docs/handoff/04_THERMAL_CONTROLS.md |
| 归档轨迹怎样模拟实时输入 | docs/handoff/05_REPLAY_TESTING.md |
| 每个阶段怎样验收 | docs/handoff/06_ACCEPTANCE_MATRIX.md |
| 问卷参数化用户怎样响应舒适 | docs/handoff/09_SURVEY_FEEDBACK_POLICY.md |
| Devin如何分工推进 | docs/handoff/10_SWE2_COORDINATOR_PROMPT.md |
| 具体源码和资料出处 | docs/handoff/07_SOURCE_INDEX.md |
| EPFL RCP / ICP 连接、Qwen4 复跑、托管推理 | [当前入口与跨年只读检查](docs/reviews/REVIEW_2026-12-30_RCP_ICP.md) |

若实现采用了新的科学设置，查明对应决策及配套验证，连同当前结果一起评价。代码注释、进度声明和测试数量都需要对应具体实现与测试内容。

## 研究来路与当前主线

已有BuildSys workshop工作将洛桑家庭问卷转为persona，在AgentSociety中生成多日活动，再映射占用与能源相关行为。论文已建立问卷一致性、日型差异和聚合行为评价；当前工作进一步引入居民与建筑环境的双向反馈，并与同事的参数化随机方法比较。

主线在Hailan的AgentSociety 1.5.4 fork上继续实现。AS2作为固定版本参考，选择性吸收可复用接口、并发、缓存、恢复和观测设计。整体框架迁移需要单独对照，避免同时改变既有居民机制与运行架构。

同事的完整随机活动生成器尚待同步。首阶段组合是“既有活动/占用/电器负荷回放＋survey_feedback_v0在线温控行为”。这个问卷参数化子模型是真实实现任务，能根据当前环境调整目标；未来完整生成器通过相同接口接入。

## 已确定的科学设计

### 共用物理和四种设备模式

实现ideal_room_tracking、wcc_fixed_terminal、wcc_proportional_terminal、wcc_hysteresis_terminal，供实验选择。理想模式保留容量限制，WCC是室外温度到供水条件的控制，末端换热再影响房间温度。连续比例末端是机械TRV的优先等效近似，迟滞两态用于结构敏感性比较。

1R1C是CPU参考主线；有明确参数分配时增加可选2R2C。Modelica/BOPTEST用于少量参考工况交叉检查，正式重复仿真使用紧凑后端。JAX沿家庭/楼栋/独立重复批量计算；状态反馈情形保持时间递推。

### 人的舒适反馈独立于设备控制

个人舒适参考、居民请求目标、有效设备控制和实际室温分别记录。LLM和参数化策略都观察当前状态，提出有限动作，经同一权限校验和物理执行后接收结果。

ComfortEvaluator唯一积分舒适暴露。所有相关居民每个检查点运行廉价policy.advance，更新到期事件和hazard；LLM调用只用于需要正式决定的人。持续工作或睡眠期间仍检查必要舒适和DR事件。

舒适带在DR目标调整时保持自身定义。T_pref是偏好与恢复参考，当前目标等于T_pref但房间仍冷时允许有界上调。容量不足、无权限和不支持的动作进入反馈，用户行为据实际结果继续决策。

### 时间与公平性

同一时刻冻结观测，并行产生意图，统一仲裁后将动作作用于下一物理区间。网络等待影响墙钟时间；模拟时间由协调器推进。统一request_id防止重试重复执行，checkpoint绑定物理、人员、RNG、轨迹游标和设备前态。

首先让两种adapter注入相同标准动作，检查共享物理一致；随后才比较不同政策产生的行为和结果。每个家庭只计算一份热状态和共享负荷，楼栋权限与集中容量按明确建模关系配置。

## 数据解释中需要保留的边界

现有调查comfort字段是舒适等级，未提供数值偏好温度或冷热方向。偏好温度、舒适带和部分反应速度来自显式先验/情景参数，类别预测概率与事件参加概率分层处理。

旧数据编号不一致是阶段性兼容事项。历史文件用绑定源hash的legacy转换；同事后续输出采用团队统一ID。历史转换的开发不阻塞物理和策略使用虚构fixture推进。

已有小型LLM轨迹为10个ID；不同命名轨迹按不同source_run_id管理。day与日内t共同恢复跨日时间，48小时覆盖包含声明的末尾hold。15分钟输入的总负荷组成与缺失记录由M3保留质量状态。

单户面积与整栋面积分开，QBuildings重复匹配的EGID是否共用热源需单独建模。载能分别核算，未知类别单列。供冷依据设备能力配置，非HVAC和HVAC电量保持排他口径。

## Devin 并行安排与 Codex 职责

M0建立环境和契约基线；M1至M4四路并行，另安排独立软件和科学验证工作者；M5集成。用户希望充分使用当前可用的SWE-2资源，因此重复实现、批量修复和内部测试优先交给Devin团队。

Codex重点检查决定研究可信度的部分：实际调用链、因果时间、物理能量守恒、控制模式差异、舒适反馈、输入口径和对照公平性。

| 验收节点 | Codex重点 |
|---|---|
| M0基线 | 固定源码、实际导入、必要字段、公共契约、可复现离线入口 |
| M2与M4闭环 | 四控制器、解析/能量测试、舒适唯一积分、hazard与时间步、无DR时的用户调节 |
| M1与M3链路 | 并发上限、非阻塞重试、tools与thinking、时间重采样、旧/新ID入口 |
| M5集成 | 固定动作公平性、两类政策反馈、乱序/重复/恢复、预热和恢复能量、完整指标 |

验收使用独立checkout或固定提交；Devin继续开发其工作分支。原始数据只读，测试缓存和结果写入验收专用目录。需要新增独立测试时使用review分支或专属测试路径，避免与实现工作者共享可写文件。

通常由Devin修复发现的问题，Codex复验。用户另行要求直接修复时，先明确文件所有权和基线，再编辑。M0仅有材料但无实现时，首轮输出准备情况和实施检查点，保留“待实现”状态。

## 验收如何留下证据

以 `docs/handoff/06_ACCEPTANCE_MATRIX.md` 为索引选择必要测试。检查测试是否覆盖了所声称机制，独立抽查边界案例；对最关键的物理不变量和闭环时序重新执行。

报告放 `docs/reviews/REVIEW_日期_模块.md`，包含：

- 结论：accepted、needs_fixes或blocked_external，以及下一阶段可开展的范围；
- 固定提交、工作树状态、输入配置和依赖环境；
- 实际执行命令、结果位置和验收编号；
- 影响结论的问题：位置、触发条件、实际影响和复现方式；
- 修复后的复验范围。

数值正确性、行为机制验证和真实人群预测性能分别给出证据。报告先解释关键发现与后果，校验记录和完整日志放支撑部分。对照展示保留绝对温度、能耗和舒适水平，差值和比例作为补充。

真实LLM实验、GPU大规模计算和RCP任务需要对应预算与资源配置；当前可先完成离线验收。若仅缺少某项外部资源，继续检查其余独立部分，并精确记录未执行项目。

## 有需要时读取 Windows 项目的历史对话

当前规格已集中在交接包；遇到科学选择的来由、历史行为或后续用户要求不清楚时，再读取相关对话。当前应用登记的Windows项目名为llm_abm，目录是：

`C:\Users\zhang\switchdrive\Institution\llm_abm`

| 对话准确标题 | 对话ID | 适合查什么 |
|---|---|---|
| 评估 BuildSys 的 RCP 模型迁移 | 01a11d85-5526-7b10-a962-cb501f660c57 | 模型/API选择、两个仓库源码审查、并发、交接规格和最新分工 |
| 梳理项目历程并规划下一阶段 | 01a0cd2c-4abf-7b92-b96b-adbf6e4f1a4f | 共享HVAC、WCC/TRV机制、简化控制方案、GPU和时间递推的依据 |

在Codex应用提供会话读取工具时，用list_threads核实标题，用read_thread读取对应ID，hostId为local。先取最近少量用户消息与最终回答，includeOutputs=false；需要更早证据时用分页向前读取。保留讨论末尾采纳的修正，例如连续比例末端的优先地位。历史助手建议须结合随后用户意见、当前规格和源码检查。

会话读取工具若不可用，先按交接包继续；只有影响科学设置或接口的具体缺口才向用户询问。需要补充Windows文件时，访问其原路径，WSL中的对应入口是 `/mnt/c/Users/zhang/switchdrive/Institution/llm_abm`。后续开发和验收写入WSL权威项目。

## 路径与命令环境

本项目的容器任务使用本地 WSL `/home/zhang/flow_flex/rcp_access/shared_skills/epfl-rcp/SKILL.md`，与 Flow Flex 使用独立的终端、状态目录和所有者。保留现有 SSH 入口及 Run:ai。元旦后首次实际登录时先核对官方通知，再做只读预检。新操作从现行技能重新生成命令，已有任务先检查原回执。校方托管推理直接按 AIaaS 接口核对权限。

- 本地WSL项目：`/home/zhang/llm_abm`。
- Windows原生文件访问：`\\wsl.localhost\Ubuntu\home\zhang\llm_abm`。
- 远程RCP存储和容器挂载：部署时单独确认并记录。

文件位于WSL与终端使用哪个shell分别检查。命令明确标注本地WSL Bash、Windows PowerShell、远程SSH shell或容器shell。若当前执行器仍是Windows，可通过wsl命令进入Linux执行。

本地WSL Bash的首次只读检查：

~~~bash
cd /home/zhang/llm_abm
pwd
ls -la
if [ -d .git ] || [ -f .git ]; then git status --short; fi
if [ -f docs/progress/IMPLEMENTATION_STATUS.md ]; then cat docs/progress/IMPLEMENTATION_STATUS.md; fi
~~~

Windows PowerShell调用同一个Linux目录：

~~~powershell
wsl -d Ubuntu -u zhang -- bash -lc 'cd /home/zhang/llm_abm && pwd && ls -la'
~~~

展示WSL产物前确认源文件存在，提供Linux完整路径和适用shell的打开方式。为Windows界面建立小型预览副本时，标明来源并随原件更新。
