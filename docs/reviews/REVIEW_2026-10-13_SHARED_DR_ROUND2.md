# 共享 DR 第二轮修复独立复验

结论：**needs_fixes**。正常接受、拒绝、退出、事件结束、限幅恢复、居民后续调温和 checkpoint 续跑的核心链路已经通过。上一轮保存的反例均转好；补充组合测试仍发现三组准入与记录一致性问题，需要定向修复后再验收含 DR 的真实阶段 C。

本轮在 WSL Linux、CPU 上独立执行，零真实推理。此前阶段 A 和无 DR 阶段 B 的真实小试结果继续有效，正式账本未修改。

## 已经通过的行为

| 检查对象 | 独立结果 |
|---|---|
| 全量离线回归 | 617 passed，6 个依赖弃用警告，52.49 秒 |
| 原两户、6 小时有 DR 配置 | 72 步 completed；接受、拒绝、退出各一次；无能量守恒违规 |
| 累计调温反例 | h002 从 20→18.029734°C 一次性参与；随后为居民自身调温，无重复参与造成的阶梯下降 |
| 无 DR 对照 | 72 步 completed；全部 next_state 与上一轮一致，6 次有效普通调温 |
| 同户竞争 | 正常批次仅一个实际胜者；失败者 conflict_lost，applied_action=null |
| 限幅恢复 | 基准 6°C→请求 4°C→执行 5°C；退出/结束恢复 6°C；survey、LLM mock、AS1 scripted 三条真实适配路径一致 |
| 居民后来改变目标 | DR 18→居民 19→居民 18；结束保持 18，restore_state=superseded |
| 非空恢复队列 checkpoint | 队列 1 条；续跑与完整运行目标序列、最终室温一致；apply、restore 各执行一次 |
| 恢复与居民同 tick 竞争 | checkpoint 续跑时居民设 19°C 胜出；恢复真实失败，最终保留 19°C |
| 暂时恢复失败 | 在真实 runner 的 resolver 边界注入首个 restore 的 snapshot_mismatch；下一 tick 的 restore:2 成功，最终恢复 20°C |
| 权限与设备限制 | 无权限、固定末端、容量受限均有相应执行反馈 |
| 零提议 | offered_delta_K=0 与绝对目标组合保持 20°C，无参与性降温 |

以上执行使用实际 runner、共享 resolver 和热后端。暂时失败测试明确采用一次 resolver 故障注入；确定性策略/LLM transport 用于固定行为分支。

## 尚需修复的三个问题组

### DR-R2-01 / P1：批次校验口径不一致，仍能产生两个“实际执行”反馈

定位（固定提交源码）：
- /home/zhang/llm_abm/src/urban_energy/simulation/runner.py:966
- /home/zhang/llm_abm/src/urban_energy/simulation/action_resolver.py:98
- /home/zhang/llm_abm/src/urban_energy/simulation/runner.py:975

真实 runner 复现：
1. t=600 正常接受 DR，目标 20→18°C。
2. t=1800 事件结束，恢复控制应设回 20°C；居民同时请求 25°C。
3. 仅将居民 DecisionBatch.elapsed_s 改为 1801，其他 run/tick/snapshot 正确。

runner 将居民批次判为无效并拆开处理，resolver 却未检查 elapsed_s，仍放行居民 25°C。随后独立放行协调器恢复 20°C。同户同 tick 出现两条 household_controls 和两条 accepted/applied，物理最后只执行 20°C。合法批次对照正确产生一个胜者与一个 conflict_lost。

同一合并分支还有来源错误：错误 run_id 的居民动作被拒绝后，恢复实际成功，但 validated_controls.run_id 仍沿用 foreign。

修复要求：共享完整批次准入规则；无效居民批次不能产生设备控制；最终控制包绑定当前协调器的 run/tick/snapshot/elapsed。同户同 tick 的实际控制与 applied 反馈必须一致。分别覆盖只改 run、tick、snapshot、elapsed 的情况，并确保公共恢复继续执行。

证据：
/home/zhang/llm_abm/outputs/codex_review/2026-10-13_6865e53/edge_review/results.json
其中 valid、bad_elapsed、bad_run 为成组对照。

### DR-R2-02 / P2：规格与时效校验尚未全部完成后再提交参与状态

定位：
- /home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:449
- /home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:475
- /home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:377

非法 direction 的真实 runner 结果：
- outcome 为 rejected/dr_invalid_spec；
- t=300、600、900 的个人参与状态却为 accepted；
- settled 和日志已写入 accept；
- control_state=failed:invalid_direction，目标保持 20°C。

原因是 _accept 先改参与状态、settled、日志，再校验方向。当前反馈同时表达“拒绝此协议请求”和“参与已接受”，会影响后续决策及统计。

另一个时效反例：t=0 提交 effective_from_s=900 的接受请求，首个 [0,300) 区间已经把目标降到 18°C。当前检查仅拒绝过去时间，随后 companion 使用当前时刻，丢失了未来生效约束。

修复要求：先完成规格、时间及目标计算的校验，再原子提交 accepted/settled/日志/companion。非法规格不得留下已接受状态；可前置拒绝配置，或返回明确错误并保持一致状态。未来生效请求应按约定排队/延后；若当前协议只支持当前 tick，则明确拒绝且不污染重试记录。保持已确认请求的合法幂等重放语义。

证据：
/home/zhang/llm_abm/outputs/codex_review/2026-10-13_6865e53/dr_protocol_review/supplement_results.json
其中 invalid_direction、future_effective。

### DR-R2-03 / P2：绑定错误的重复请求仍可覆盖原已确认记录

定位：
- /home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:355
- /home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:727

真实 runner 序列：
1. t=0：合法 request_id=shared 接受，20→18°C。
2. t=300：同 ID、错误 household 被 binding_mismatch 拒绝。
3. t=600：重放原合法请求，得到 request_id_conflict。

绑定校验在已有指纹查询之前执行；该拒绝调用默认 store=True，覆盖了原指纹和成功结果。因此已经确认的合法请求失去可重放性。

修复要求：已存在的逻辑请求记录不可被不匹配提交覆盖。覆盖错误 household、未知 person、已知但不同 person、不同 event/action/value/unit，并验证每次异常提交后原请求仍返回原结果、无新 companion；checkpoint 恢复后保持同一语义。

证据：
/home/zhang/llm_abm/outputs/codex_review/2026-10-13_6865e53/dr_protocol_review/supplement_results.json
其中 binding_collision。

## 修复范围与验收边界

本轮无需重构已经通过的物理后端、随机流或预算层。下一次修复重点是统一准入、校验后提交状态、不可覆盖的请求记录，并将上述真实 runner 反例纳入回归。

旧 DR-02/DR-03 的正常仲裁与恢复反例已关闭；DR-R2-01 是异常批次拆分路径的残留。旧 DR-05 的零幅度问题已关闭；非法方向的状态原子性归入 DR-R2-02。

补充边界：直接向 DRSessionManager 重送旧 ACCEPTED 设备反馈，会将家庭所有权改回旧 DR 请求。当前同步 runner/resolver 的自然重放返回 DUPLICATE，未发现其正常路径触发条件。本次列为接口限制；若以后接异步反馈，需增加执行版本/反馈去重保护。

测试说明：当前 test_dr01_corrupt_batch_restores_survive 从接受阶段就破坏所有 run_id，没有真正产生待恢复任务。独立 edge_review 已补上“先合法接受，再只破坏到期批次”及暂时失败重试。建议把此有效触发纳入正式测试。

文档清理：/home/zhang/llm_abm/docs/handoff/13_SHARED_DR_INTERFACE_M6.md 的 Fixed commits 仍写 9dc9ebf，应随实际修复版本更新；本次实际审查 main 为 6865e53。

## 真实小试状态

- 阶段 A：此前已执行 5 次 HTTP 探针，基础文本、JSON、tool call、预期错误处理通过；thinking 参数接受，实际效果仍 unknown。
- 阶段 B：此前已执行 ID 1、3 tick、无 DR，4 次模型请求，completed；模型合法选择 HOLD。
- 阶段 C：未执行，等待上述 DR 问题通过独立复验。
- 本轮零真实调用。账本累计仍为 10 次（鉴权 1 + A 5 + B 4），请求上限剩余 190；记账输入 2322、输出 533 token，含未知错误请求的保守估算。
- token 仍为监测阈值，正式实验可独立配置。原 1800 秒窗口已过，本次没有重置；安排 C 时需单独处理新执行窗口并保留已用量。
- 账本文件：/home/zhang/llm_abm/outputs/live_smoke_round1/budget_state.json
- 只读核对摘要：/home/zhang/llm_abm/outputs/codex_review/2026-10-13_6865e53/live_state_readonly.json

## 固定环境、证据与复跑

审查日期：2026-10-13（Asia/Shanghai）。
main：6865e531c585fcac72d41bde12b51713ff3f3e80。
vendor：e3479ee27e2d35195c55ad18a89bb275ad1249ba。
环境：WSL Ubuntu Linux，Python 3.12.3；安装与测试均在 WSL 执行。
tracked 工作树无改动，已有未跟踪交接/审查/小试文档保留。
源码快照：/home/zhang/llm_abm/outputs/codex_review/2026-10-13_6865e53/source
证据根目录：/home/zhang/llm_abm/outputs/codex_review/2026-10-13_6865e53/

证据目录下：
- environment.json、tests.log、pytest.xml：固定环境与全量测试。
- dr_baseline/results.json：两户六小时配置、命令、结果与上一轮热状态逐项比较。
- dr_protocol_review/results.json：原 10 个协议反例。
- dr_protocol_review/supplement_results.json：本轮新增规格/时效/身份反例。
- dr_physics_review/summary.json：14 个物理与适配用例。
- dr_physics_review/boundary_results.json、ownership_boundary_results.json：非空 checkpoint 与居民竞争。
- edge_review/results.json：批次隔离及真实 runner 暂时恢复失败。
每个目录均保留可复跑脚本和完整运行轨迹。探针脚本 exit=0 表示采集成功，具体是否通过以结果内容和上述验收判断为准。

本地 WSL Bash：

~~~bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-13_6865e53/source
export PYTHONPATH="$PWD/src" URBAN_ENERGY_ROOT="$PWD"
export PYTHONDONTWRITEBYTECODE=1 JAX_PLATFORMS=cpu
export RCP_API_KEY= OPENAI_API_KEY= DEEPSEEK_API_KEY=
/home/zhang/llm_abm/.venv/bin/python -m pytest tests/ -q -ra -p no:cacheprovider
/home/zhang/llm_abm/.venv/bin/python ../dr_protocol_review/supplement_protocol_probe.py
/home/zhang/llm_abm/.venv/bin/python ../edge_review/probe_edges.py
~~~

