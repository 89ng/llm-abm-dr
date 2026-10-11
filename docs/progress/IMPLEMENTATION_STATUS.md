# 实施状态总表

更新时间：2026-10-11。负责人列标工作者；状态：not_started / in_progress /
ready_for_codex_review / codex_approved / blocked。

## 总览

| 工作流 | 负责人 | 状态 | 接口版本 | 分支/提交 | 测试 | 阻塞 | 下一步 |
|---|---|---|---|---|---|---|---|
| M0 环境基线 | 协调者 | ready_for_codex_review | 0.1 | main（首提交） | 21 passed; preflight 17/0 | 无 | Codex 验收 |
| M1 LLM 运行链 | 待派 | not_started | 0.1 | m1-llm-runtime | — | 等 M0 提交 | 见下 |
| M2 热物理 | 待派 | not_started | 0.1 | m2-thermal-physics | — | 等 M0 提交 | 虚构 fixture 起步 |
| M3 数据回放 | 待派 | not_started | 0.1 | m3-data-replay | — | 等 M0 提交；数据审计进行中 | crosswalk+adapter |
| M4 问卷策略 | 待派 | not_started | 0.1 | m4-survey-feedback | — | 等 M0 提交 | 虚构 trait 起步 |
| M5 集成 | 协调者 | not_started | 0.1 | — | — | 等 M1–M4 | resolver+coordinator 骨架可先行 |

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
