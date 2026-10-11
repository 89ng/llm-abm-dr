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
