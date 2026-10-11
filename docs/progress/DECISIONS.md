# 决策记录

| # | 日期 | 决策 | 理由 / 影响 |
|---|---|---|---|
| D01 | 2026-10-11 | 外部源码用“只读 checkout + docs/SOURCES.md 清单”固定，不用 git submodule | 交接允许“同等可核验 source manifest”；submodule 需远程 fork 托管权，当前无受控远程。checkout 由 preflight 校验 HEAD SHA。 |
| D02 | 2026-10-11 | 契约实现用 pydantic v2，extra=forbid，schema_version 强校验 == "0.1" | 契约需要严格校验与 JSONL serde；未知字段拒绝比静默吸收更安全。跨版本兼容留待版本演进时处理。 |
| D03 | 2026-10-11 | M0 mock 闭环只实现 analytic 1R1C + ideal_room_tracking 占位物理，并在 manifest/trace 明确标记 placeholder | 满足 M0“小型 mock 仿真正常退出”验收，不与 M2 的真实后端混淆；M5 集成时替换。 |
| D04 | 2026-10-11 | 单一共享 .venv 承载 urban_energy + AS1 两包；依赖升级集中由协调者处理 | M1 需要 AS1 与 urban_energy 同环境联调；pydantic 由 2.9.2 升至 >=2.10.4 以满足 agentsociety 依赖，contracts 兼容 pydantic 2.x 全系列。 |
| D05 | 2026-10-11 | `run --mode offline` 暂路由到 mock_loop；replay/resume/benchmark 保留参数但返回未实现 | 参数名按 M5 目标 CLI 先冻结，避免后续接口漂移。 |
| D06 | 2026-10-11 | 阶段一各实现工作流共享同一工作树 + 独立分支，按目录所有权隔离，Git 操作由协调者统一执行 | 平台为共享工作树；目录所有权（M1 behavior/llm+telemetry、M2 thermal+controls+comfort+parameters/thermal、M3 adapters+replay、M4 survey_feedback+parameters/behavior、M5 simulation）互不重叠，冲突窗口小。补充：实际采用 git worktree（llm_abm-m1..m4，分支 m1-wt..m4-wt），共享 venv/vendor/data 以 symlink 接线，工作者用 PYTHONPATH=<wt>/src 运行。 |
| D07 | 2026-10-11 | 数据审计修正若干交接事实（见 data/local/derived/data_audit_2026-10-11.md）：result48h 仅约 40h；survey/agents ID 稀疏 1–1027；weekday_occupied_blocks2 垃圾值；hh44/554 实际不缺热参数；15min 无 day/t 列 | 影响 M3 适配器与 D03/D06 验收解释；M3 据此构建 crosswalk 并以程序复核补齐统计。 |
| D08 | 2026-10-11 | M5 运行级接线（policy/source/DR 事件/emitter·wcc 覆盖）放在配置顶层 `closed_loop:` 键，契约 `scenario:` 保持 v0.1 冻结 | 接线参数是运行编排而非契约字段；emitter/wcc/terminal 等 M2 扩展参数经 `closed_loop.household_overrides/buildings` 注入 params_from_scenario，不改冻结 schema。 |
| D09 | 2026-10-11 | M5 stage-1 每 tick 原子 checkpoint（tmp+rename 全量快照），trace JSONL 在非恢复运行时截断、恢复运行时追加 | 恢复等价以“已完成区间全量快照”最简单可靠；`run --mode offline` 现路由到真实闭环，`offline-mock` 保留 M0 占位物理。 |
| D10 | 2026-10-11 | LLM 输入语言与小传：人物小传、动态观察、指令统一英文；保持既有小传篇幅/段落形式/叙述语气；稳定温度特征通过修订既有供暖相关句子表达（一两句内），完整问卷字段与算法参数不进入提示词留在后台；实时温度、当前设定点、持续不适、DR 事件作为按需短观察；原版小传配置保留，第一轮闭环后小样本对照 | 适用 M1。温度特征改动以最小文本修订表达而非注入结构化字段，保对照实验可比性。 |
| D11 | 2026-10-11 | 共同画像：LLM 与参数化策略共用同一份经问卷映射的住户画像；程序计算环境、舒适状态、权限、执行结果；LLM 只保留选择（是否调节、调多少、DR 接受/退出）；参数化策略按自身明确规则与随机机制决策 | 适用 M1/M4/M5。画像映射是唯一入口（profile source of truth），禁止两策略各自独立解释问卷；保证公平比较。 |
| D12 | 2026-10-11 | 冬夏接口保留：冬季与夏季资料/参数分别保存，冷热响应允许不对称；供暖/供冷模式、设备能力、目标语义显式区分；供暖削减型 DR 降供暖目标、供冷削减型 DR 升供冷目标；完整夏季控制与热浪实验推迟至下一阶段，本轮冬季闭环继续 | 适用 M2/M4/M5。DRSpec 需携带/推导削减方向与适用载体（heating/cooling），不在本轮实现夏季控制逻辑但接口不得堵死。 |
| D13 | 2026-10-11 | 本轮动作范围收紧：仅 setpoint 调整、hold、DR accept/decline/withdraw 及其物理反馈进入有效动作集；风扇、遮阳、开窗、衣着等延后研究，不授予未经验证的节能或舒适效果；契约扩展枚举（change_clothing/open_window/defer_appliance/request_terminal_opening/request_wcc_offset）保留但默认不授能 | 适用 M1/M2/M4/M5。`capabilities()` 与场景 permissions 是执行闸门：本轮接线只授收紧集合；M4 已符合；终端/WCC 动作仅在对应设备模式实验开启。 |
| D14 | 2026-10-11 | 推进方式：已有实现与通过测试保留，只调整受新要求影响的部分；行为机制变化单独记录（本条及后续 D 编号），便于 Codex 验收与第一轮后对照 | 适用全体。小传变体、动作集、DR 方向语义均以配置/参数开关表达，不删除旧路径。 |
| D15 | 2026-10-11 | D10 细化（覆盖其中修订语义）：① 第一轮默认 `variant=original`，`background_story` 原文透传（data/local/raw/personas/agentsV3.json）；② 正式 persona 模式下小传缺失或人物 ID 匹配失败必须报错，`on_missing="skip"` 仅允许在明确命名的无 persona 消融实验中使用；`reset(profiles)` 画像与 persona 配置来源必须一致校验；③ 暂停 revised 自动改写——不得以统一句式替换原文中关于调节习惯、节能意愿与幅度偏好的既有表述，仅保留函数备用，后续对有依据的具体句子做小范围修订；④ 验收以真实调用路径为准：两名不同居民、相同温度观察、捕获实际出站 messages 逐一核对含正确原版小传；确认 AS1 活动规划、温控 hook 与 M5 协调器真实连接；⑤ “组件已实现”与“完整 LLM 居民链路已验证”分开报告 | 适用 M1（persona 加载器/提示词/单测）与 M5（运行级接线）。人物小传是居民身份核心，舒适/DR 决策复用同一居民小传与状态，与原 AgentSociety 活动规划保持一致。 |
