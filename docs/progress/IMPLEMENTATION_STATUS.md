# 实施状态总表

更新时间：2026-10-11。负责人列标工作者；状态：not_started / in_progress /
ready_for_codex_review / codex_approved / blocked。

## 总览

| 工作流 | 负责人 | 状态 | 接口版本 | 分支/提交 | 测试 | 阻塞 | 下一步 |
|---|---|---|---|---|---|---|---|
| M0 环境基线 | 协调者 | ready_for_codex_review | 0.1 | main e7e73ae | 21 passed; preflight 17/0 | 无 | Codex 验收 |
| M1 LLM 运行链 | 子智能体 d8e189fb | ready_for_codex_review | 0.1 | merged main 3674bfd (含 D10/D13/D15 persona 修正) | 90 tests | 真实 API 需端点/预算 | 原版小传链路已验证；revised 暂停待专项修订 |
| M2 热物理 | 子智能体 782800a3 | ready_for_codex_review | 0.1 | merged main 3ad5312 (含 D12/D13 冷热分通道) | 113 tests | GPU 未执行 | cooling_target_C 暂走 extra 通道，v0.2 契约化待定 |
| M3 数据回放 | 子智能体 05a241a5 | ready_for_codex_review | 0.1 | merged main 97cb0ce | 69 tests | 无 | — |
| M4 问卷策略 | 子智能体 d92bdf63 | ready_for_codex_review | 0.1 | merged main db4b59a (含 D11–D13 共享画像分层) | 82 tests | 无 | 共享画像可上移共享层（D11，待定） |
| M5 集成 | 协调者 | ready_for_codex_review | 0.1 | 207c56d | 全量 466 passed | — | R4-01/02 关闭（outputs/r4_verify/REPORT.md，探针复验）；vendor e3479ee；live-smoke/GPU/RCP 待外部资源 |
| 数据审计 | 只读子智能体 898c4729 | completed | — | docs/progress/DATA_AUDIT.md | — | — | 已供 M3/M4 引用 |
| 验证·接口/异步 | 只读子智能体 cea37b5b | completed | — | 报告已收（12 项确认缺陷） | — | — | 协调者侧已修（D16），M1/M3/M4 项已分派 |
| M6 真实LLM小试准备 | 协调者+子智能体ae93b66c | ready_for_codex_review | 0.1 | ad8f3af (含 m6-llm-adapter 499d092) | 全量 501 passed | — | live-smoke入口/适配器/profile/预算已离线验证；真实推理由Codex主持（阶段A→B/C）；替身清单见 D37 |
| M6 独立审查修复 | 协调者+子智能体d879803a | ready_for_codex_review | 0.1 | be060e5 合并 (含 m6-budget-fix 8460088) | 全量 552 passed | — | M6-01/02/03 关闭（per-attempt账本+墙钟钳制、vendor字节级original+精确allowlist、能力判定探针）；Codex 三探针复跑全转好（outputs/m6_verify/REPORT_M6_FIX.md）；真实推理仍由Codex主持 |
| M6 共享DR修复+预算分层 | 协调者+子智能体f749eb10 | ready_for_codex_review | 0.1 | 见下方提交 (含 m6-dr-policies f2ac570) | 全量 590 passed | — | 共享DRSessionManager权威参与态+配套控制唯一来源、Decision.dr_event_id、DRSpec确认字段、协议/物理能力分离、dr_sessions checkpoint+旧checkpoint拒绝；with_dr反例修复（3协议确认、20→18.03一次性、withdraw恢复）；三策略runner矩阵同语义；enforce_tokens预算分层（smoke token=监测阈值）；接口交接 docs/handoff/13_SHARED_DR_INTERFACE_M6.md；真实DR小试仍待Codex复核后主持 |
| M6 共享DR二轮修复 DR-01..05 | 协调者 | ready_for_codex_review | 0.1 | 见下方提交 | 全量 617 passed | — | DR-01 批次准入前置（envelope/READY/时效/绑定在副作用之前；协调器批次独立身份）；DR-02 先仲裁后结果（胜者真实applied、负方conflict_lost无假applied）；DR-03 控制归属按最后生效rid+restore_state机（pending/applied/superseded/failed_transient|permanent、N尝试rid、resume保守重发）；DR-04 逻辑指纹幂等（同id异载荷request_id_conflict、时效拒绝不入重放表）；DR-05 零offer显式0界（不误降2K）；Codex 10协议探针+14物理探针+boundary checkpoint全转好（outputs/dr_fix_verify/REPORT.md）；no_dr物理逐位一致；含DR真实小试仍待Codex复验后主持 |
| 验证·物理/舒适 | 只读子智能体 174c5368 | completed | — | 报告已收（3 确认缺陷） | — | — | 已修 presence/词表 + JAX latch（D17，M2 a8bb7cc） |
| M1 验证跟进 | 子智能体 27bd85fa | completed | — | merged main (c52a874) | +11 tests | — | 四项全部确认为真 bug 并已修复合并 |
| M3 验证跟进 | 子智能体 38b8f352 | completed | — | merged main (c1c7d29) | +12 tests | — | 游标完整性校验 + gap 显式旗标已并入 |
| M4 验证跟进 | 子智能体 d9be21da | completed | — | merged main (071d826) | +4 tests | — | _due 原因表恢复 + RNG key 硬化已并入 |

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
| M6 共享DR三轮修复 DR-R2-01..03 | 协调者 | ready_for_codex_review | 0.1 | 见下方提交 | 全量 635 passed | — | R2-01 统一批次准入（batch_matches_snapshot 三处共用、resolver 补 elapsed、ValidatedControls 恒用协调器身份）；R2-02 校验后原子提交（非法 direction 无 accepted 残余、future→not_yet_effective 不改写时刻）；R2-03 指纹先于绑定且身份/时效/envelope 拒绝不覆盖已确认记录；Codex supplement+edge 探针全转好（outputs/dr_fix_verify/r2/）；原 10 协议+物理+boundary 探针与 no_dr 逐位一致；真实 DR 阶段 C 仍待 Codex 验收后主持 |
| M6 阶段C接线修复 C-01/C-02 | 协调者 | ready_for_codex_review | 0.1 | 见下方提交 | 全量 641 passed | — | C-01 每决定周期唯一请求身份（offer_seq 序号后缀、offered+未应答才用 dr:{ev} 键、失败重试复用、checkpoint 后序号延续）；C-02 相位绑定菜单（capabilities 接入 AS1 bridge+vendor 属性槽、LLM/AS1 统一 权限∩相位∩协议集、菜单与校验同源）；真实 runner+AS1+resolver+backend 定向5用例、supplement/edge 探针、identity_repro 转好；零真实推理、账本未动；阶段C下一次真实验证待 Codex 复验后主持 |
| SWE-2 v2 异质热容+设备识别+重复峰段（16号交接） | SWE-2 | ready_for_codex_review | 0.1 | dfe4dc6 / 00a5c89 / 9c7f521 (codex/heterogeneous-thermal-parameters) | 全量 805 passed | — | 详见 outputs/heterogeneous_thermal_2026-10-18/SWE2_HETEROGENEOUS_THERMAL_HANDOFF.md 与 v2_validation/REPORT.md；GEAK先验18格、survey_primary_v1决策表、daily_peak_17_22_v1七连17-22点+72h尾、三profile hash联合身份、warmup物理签名守卫、便携迁移+篡改检出全过；正式批次与RCP待Codex验收 |
| SWE-2 v2 修复轮（17号交接，thermal/equipment/schedule/joint-identity/ledger/portable） | SWE-2 | ready_for_codex_review | 0.1 | 12e2f25 (codex/heterogeneous-thermal-parameters) | 全量 805 passed | — | 详见 outputs/v2_repair_acceptance_2026-10-21/REPORT.md；ambiguous 多时期拒绝+逐户排除、设备决策表补全+resolved_carrier、unknown 载具仅诊断、IANA/DST/本地午夜色历校验、任务↔三profile+预热内容绑定、event_ledger_v2 全分母+逐臂闭合、动态窗口+event_union+可算能分母、bundle再导出building_id归一化+warmup配置重绑；独立审计985/849/21与验收数吻合、clean-chain全链复验指标一致；正式批次/RCP/LLM待Codex验收 |
| SWE-2 v2 后续修复轮（18号交接，G1-G5：final-energy/DR交付/联合身份/热参数来源/复合设备） | SWE-2 | ready_for_codex_review | 0.1 | 3c8437a (codex/heterogeneous-thermal-parameters, 基线12e2f25) | 全量 805 passed | — | 详见 outputs/heterogeneous_thermal_repair_followup_2026-10-20/REPORT.md；G1 已知载能/可用性 null 契约+effective carrier 分组+known/total 分母；G2 event_ledger_v2 占用/边界储热/恢复尝试+缺窗禁发 headline+低α选例；G3 任务全profile字段硬校验+schedule_identity+rebranch规范比较+GEAK参考入包；G4 H外推按H自身来源标记（0误标0漏标）+同建筑H/ERA冲突拒绝+日历整/小数显式语义；G5 复合槽位对齐份额逐component解析+other不可结算+strict拒绝+反事实热泵改造；真实smoke 14/14、热审计108标0误0漏、DR账本/union/reader全过、rebranch→export→re-export链全通；正式批次/RCP/LLM待Codex验收 |
49:| SWE-2 v2 分析交付收尾轮（19号交接，nullable契约/英文报告身份/event_union/复合Other/复合H/公开源入包） | SWE-2 | ready_for_codex_review | 0.1 | 9764836 (codex/heterogeneous-thermal-parameters, 基线3c8437a) | 全量 813 passed | — | 详见 outputs/handoff19_closure_2026-10-22/attempt_01/REPORT.md；已知子集均值+覆盖分母全链（summary/plot/HTML）、union身份一致性校验+可用性传播、presence=None保持未知、复合Other全部正份额判定+retrofit公共入口、六户复合H补标114/832、Pongelli+GEAK manifest实入portable包（首/再导出hash一致、manifest自排除）；21×10×4矩阵重冻；正式批次/RCP/LLM待Codex验收 |

## Codex独立验收：19号收尾（2026-10-21）

状态：**codex_approved（原21户正式配方）**。固定实现9764836，vendor2cf86db；全量813项和独立数据/报告/迁移复验通过。详见`docs/reviews/REVIEW_2026-10-21_HANDOFF19.md`。

SWE2交付的21户矩阵误用了自动选样，已保留并排除为正式入口。Codex按原名单重新冻结9764836；10份行为profile及C/H/P/building_id与3c8437a阶段采用geak2009的原21配方一致。唯一推荐入口为`outputs/handoff19_independent_2026-10-21/attempt_01/ACCEPTED_RUN.json`，指向`root/pilot21_accepted_original`及`root/pilot21_portable_original`。正式40任务及RCP尚未启动。

非阻塞记录：零份额现代时期的合成来源标记边界，当前832户/原21均未触发且不改变热物理值；详见验收报告。实现源码和旧结果未修改。