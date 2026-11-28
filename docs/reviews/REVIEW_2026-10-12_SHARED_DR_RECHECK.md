# 共享DR闭环：当前M6追加复核

日期：2026-10-12。固定主项目0f8bcca，vendor e3479ee。

**结论：needs_fixes。共享DR协议与执行链需优先修复。此前通过的环境、物理、无DR反馈、API兼容与局部机制测试结论保留；含DR的完整闭环尚待本轮验收。**

已完整读取参数化准备报告及现存with_dr/no_dr配置，并在相同固定代码上重新运行两户6小时场景。仅改变输出目录，未覆盖原证据，未改变场景参数、随机种子或正式实现。全部在本地WSL CPU、离线模式执行，真实API环境变量清空。

| 独立复验 | 无DR | DR位于第1–3小时 |
|---|---:|---:|
| 区间数 | 72 | 72 |
| CLI退出码 | 0 | 0 |
| accept_dr提交 | 0 | 24（1个唯一request_id） |
| decline_dr提交 | 0 | 24（1个唯一request_id） |
| unsupported_action拒绝 | 0 | 48 |
| request_local_setpoint | 6 | 39 |

第二户目标在事件开始后为20→18.029734→16.059468→15°C。相同参与意愿重试没有重新抽24次概率；重复生成的配套设定点控制以已削减目标为基准，造成累计降温。事件结束后的恢复轨迹也从错误的15°C起点开始。

代码核对同时确认：

- 公共person_caps来自热设备能力＋HOLD，未将DR协议能力独立处理；resolver据此拒绝协议动作。
- 单独放行accept/decline/withdraw仍不会产生配套设备控制；LLM/AS1当前普通接受决定与survey独立配套setpoint的执行语义不一致。
- _active_dr按静态配置重建事件，缺少按居民维护的权威参与/执行状态。
- LLM/AS1在产生决定时记录responded_dr，尚未完整处理仲裁确认和失败重试。
- offered_delta_K尚未完整约束survey执行幅度。

本次修复和验收应明确串联：模型表达意愿→协议确认→实际控制→温度/能耗/舒适反馈；分别记录失败和未执行状态。

## 分工与真实小试门槛

公共DR状态/执行、runner/resolver、契约、LLM/AS1接线及survey DR重试最小修复归M6协调者负责。真实问卷类别/CSV规范化、cohort、批量研究与分析由独立参数化任务负责；后者复用M6提供的固定公共提交。

接口探针、普通规划和无DR舒适小试可在对应M6检查通过后继续。含DR的真实小试（包括阶段C）须先通过三条策略路径的共享DR离线验收。本次没有发起真实推理，原授权人物和RCP服务范围保留。

预算按用户最新同意的分层计划处理：免费Basic小试保留明确请求次数/时间和故障护栏，token用量与参考成本作为监测/告警；正式实验独立配置。不得通过预算设置改写居民行为、原版小传或API原请求形式。现有正式账本和运行配置未在本次复核中修改。

## 证据与交接

原检查：`/home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-12_PARAMETERIZED_READINESS.md`。
原始复现：`/home/zhang/llm_abm/outputs/parameterized_readiness_2026-10-12/`。
本轮独立复验：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_shared_dr_0f8bcca/`，含两份配置、日志、完整run输出及results.json。
完整SWE-2任务：`/home/zhang/llm_abm/docs/handoff/12_M6_SHARED_DR_REPAIR_PROMPT.md`。

解释器：`/home/zhang/llm_abm/.venv/bin/python`；固定源码快照：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_0f8bcca/source`。
