# 实施状态总表

更新时间：2026-10-11。负责人列标工作者；状态：not_started / in_progress /
ready_for_codex_review / codex_approved / blocked。

## 总览

| 工作流 | 负责人 | 状态 | 接口版本 | 分支/提交 | 测试 | 阻塞 | 下一步 |
|---|---|---|---|---|---|---|---|
| M0 环境基线 | 协调者 | ready_for_codex_review | 0.1 | main e7e73ae | 21 passed; preflight 17/0 | 无 | Codex 验收 |
| M1 LLM 运行链 | 子智能体 d8e189fb | in_progress | 0.1 | worktree llm_abm-m1 / m1-wt | — | 无 | API 层+community 接线+mock 测试 |
| M2 热物理 | 子智能体 782800a3 | in_progress | 0.1 | worktree llm_abm-m2 / m2-wt | — | 无 | 1R1C+四模式+舒适评价 |
| M3 数据回放 | 子智能体 05a241a5 | in_progress | 0.1 | worktree llm_abm-m3 / m3-wt | — | 无 | crosswalk+adapter+transport |
| M4 问卷策略 | 子智能体 d92bdf63 | in_progress | 0.1 | worktree llm_abm-m4 / m4-wt | — | 无 | survey_feedback_v0 |
| M5 集成 | 协调者 | in_progress（骨架） | 0.1 | main 8e1d3f4 | resolver 5 测试 | 等 M1–M4 | 骨架已提交供联调 |
| 数据审计 | 只读子智能体 898c4729 | in_progress | — | — | — | — | 供 M3/M4 引用 |

## 目录所有权（防冲突）

| 所有者 | 目录 |
|---|---|
| 协调者/M0 | 根配置、contracts、simulation/mock_loop.py、configs、docs/progress、tests/contracts、tests/preflight |
| M1 | src/urban_energy/behavior/llm/、telemetry/llm/、tests/behavior/llm/、vendor 内 LLM/EnergyAgent 修正（单独分支提交） |
| M2 | parameters/thermal/、comfort/、thermal/、controls/、tests/physics/、tests/controls/ |
| M3 | behavior/adapters/、replay/、tests/replay/、tests/data/、data/fixtures/、data/local/derived/ |
| M4 | behavior/survey_feedback/、parameters/behavior/、tests/behavior/survey_feedback/ |
| M5 | simulation/（除 mock_loop）、tests/integration/、容器/RCP |

## 公共假设

- 契约版本 0.1 已冻结；变更须协调者合并并同步 fixture/消费者。
- 模拟时间 int elapsed_s；区间 [t, t+dt)；时区 Europe/Zurich。
- 密钥仅环境变量；日志/manifest 不得含 secret。
- data/local 只读；派生数据写 data/local/derived（绑定源 hash）。
