# M6共享DR修复与真实小试：分项验收

日期：2026-10-12。主项目21e9028，vendor e3479ee。

| 分项 | 结论 | 下一步 |
|---|---|---|
| 共享DR完整闭环 | needs_fixes：原阶梯削减故障已修复，协议入口、真实执行反馈和恢复边界仍有重要问题 | 修复下列DR-01至DR-05并复验；含DR真实小试暂缓 |
| 小试预算/配置 | 当前授权范围的接线通过：token监测模式、次数/墙钟硬限、original参数独立 | 保留已核实设置 |
| 真实阶段A | 基础接口检查通过；thinking效果为unknown | 已完成，不重复消耗 |
| 真实阶段B（无DR） | 单居民3tick闭环completed；模型合法选择hold | 已完成；本次未验证真实模型主动调温分支 |
| 真实阶段C（含DR） | 尚未运行 | 等共享DR离线验收通过 |

## 一、共享DR：已修复范围

Codex在固定快照独立复跑原两户6小时with_dr/no_dr配置，仅改变输出目录。

- 原24次accept＋24次decline均减少为各1次，另有1次withdraw；协议结果分别为dr_accepted/dr_declined/dr_withdrawn。
- 原48次unsupported_action拒绝消失。
- 第二户事件开始目标20→18.029734一次性削减，随后为居民舒适调整18.529734、19.029734、19.529734，没有继续阶梯降至15°C。
- 无DR对照仍是6次普通设定点请求；全部next_state与保存的旧无DR证据完全一致。
- 普通接受、退出、自然结束、同ID合法重放、供给幅度约束、固定末端不支持、无物理权限和容量不足等正常用例已有独立正向证据。
- 自然结束、恢复已入队时的非空checkpoint在正常批次下续跑，与完整运行一致。

注意：原两户复现中居民已主动调温，因此目标轨迹应以本轮trace为准，不把“退出后必然恢复20°C”作为所有场景的结论。

全量现有测试独立复跑：**590 passed，0 failed，0 skipped，6项依赖弃用警告，50.12秒**。全部回归和下述DR反例使用CPU及离线模型替身。

## 二、共享DR：尚待修复的具体问题

### DR-01 [P1] 协议副作用发生在批次/READY/时效校验之前

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:955`；`/home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:214`至`:300`。

runner先调用DRSessionManager.process改变协议状态并生成伴随控制，再进入resolver。独立实际runner结果：

- decision_status=DEFERRED的accept仍产生READY伴随控制，目标20→18°C。
- t=300时提交effective_from_s=0的过期accept，同样降至18°C。
- 来自其他run_id的批次先把协议状态变成accepted，之后设备控制才被snapshot_mismatch拒绝。

修复：在协议产生任何副作用前复用完整的run/tick/snapshot、READY、时效、person/household/event身份校验。非法输入不得改变参与状态、去重记录或消费恢复队列。协调器生成的控制也需保留清晰的可信身份与当前批次关系。

### DR-02 [P1] 同户仲裁失败方收到“已执行”的反馈

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/action_resolver.py:158`至`:175`；`/home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:451`至`:463`。

同一tick中p001请求21°C，p002接受DR生成18°C。实际物理采用21°C，但DR companion收到accepted/applied=18°C，session据此记为18°C已应用。

修复：先确定实际胜者，再生成执行反馈。未获选请求应明确标记冲突/未执行，不能给它一个没有实际作用的applied_action。协议确认与设备执行结果继续分开。

### DR-03 [P1] 恢复依赖数值相等且过早标为完成

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:394`至`:405`、`:442`至`:469`。

三个独立实际runner反例：

1. 基线6°C、提议2K，协议目标4°C被设备限幅为5°C；事件结束/withdraw后保持5°C，误标skipped_target_changed。该问题已在survey、LLM mock、真实AS1 scripted三条路径复现。应使用实际应用结果及控制身份，不用未限幅confirmed_target判断归属。
2. 20→DR18→居民19→居民18，事件结束被改回20°C，覆盖后来的居民选择。居民保持19°C的对照则正确保留。数值回到18不代表控制所有权重新归DR。
3. 事件结束时仅让一次恢复批次身份无效，恢复被拒；后续批次正常却不再重试，目标持续18°C，checkpoint已标restored=True，run仍completed。队列在发送时排空，restored在执行确认前置真。

修复：追踪最后有效控制的来源/版本；区分restore_pending、已确认应用、永久失败与被后来选择取代。仅真实执行确认后记恢复完成；暂时失败或无效批次不能丢掉恢复任务。不能通过取消合理退出或强制覆盖普通调温解决。

### DR-04 [P2] 相同request_id改变逻辑请求时重放错误结果

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:254`至`:257`。

先用同ID接受，再用该ID请求withdraw，当前返回旧accept成功结果，实际退出没有发生。合法的同请求重放已经幂等；需要再保存逻辑payload身份，person/event/action/value等变化应明确拒绝为冲突。

### DR-05 [P2] 绝对目标分支忽略零提议

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:344`至`:346`。

offered_delta_K=0，同时target_setpoint_C=18、baseline20，当前仍确认delta2并执行20→18。原因是offered or req_delta把0当缺失。使用明确的None判定，统一零提议/绝对目标冲突规则。只有零delta且无绝对目标的原测试已经正常。

上述反例均保存完整runner/feedback/physical trace。修复应覆盖正常和失败两侧，并保持无DR轨迹不变。

## 三、小试准备与真实执行

预算分层已通过正式build_live_ctx、endpoint factory和runner的HTTP mock核查：

- enforce_tokens=false时，超过1M/100k仍继续；实测mock累计3,000,003/300,003，状态monitor且无token停止。
- original的max_tokens:null及显式8原样发送。
- prior_attempts=199时仅再允许一次HTTP；超过1800秒时0HTTP。
- max_attempts:null/wall_seconds:null可用于独立正式配置，未继承smoke的200/1800。
- 同账本和非空checkpoint恢复继续累计，非法provider/model覆盖仍零HTTP拒绝。

因此按用户既有授权，Codex完成了两个无DR真实阶段。运行位置仍是本地WSL CPU＋RCP API，未上传项目、未申请本机或独立GPU。API profile明确选llm-abm-smoke，注入enable_thinking=false；没有改原人物小传。

### 阶段A：真实RCP接口探针

模型：Qwen/Qwen3.6-35B-A3B-fp8。
服务：https://inference.rcp.epfl.ch/v1。
固定虚构输入，实际并发1，5次请求，driver墙钟约4.86秒。

| 探针 | 实际结果 |
|---|---|
| 文本 | READY，pass，finish_reason=stop |
| JSON | status=ok、n=1，pass |
| 强制tool call | request_local_setpoint，setpoint_C=21.5，pass |
| thinking参数 | 已发送且被接受；未观察到reasoning_content，效果只能记unknown |
| 非法role错误 | 预期HTTP400，pass |

阶段A整体退出0表示基础接口检查通过，不将thinking unknown改写为已证明关闭。

### 阶段B：单居民、3tick、无DR

使用已授权源persona ID1；温控请求中逐字匹配到其original小传，原文不写入本报告。运行900模拟秒、3个tick，driver墙钟23.0秒。

- 4次真实模型调用均成功：comfort、needs、guidance、plan各1次。
- EnergyAgent step_count=2，已有current_plan和6条stream记忆。
- 模型给出一次合法hold，未请求改变目标。
- 目标与室温保持18.4°C；没有能量平衡违规，status=completed，first_failure=null。

本次证明真实小传—模型调用—决定—物理/舒适反馈的最小链路可运行。由于模型选择hold，本次没有实际升高目标；真实主动调温及人物差异仍属于后续验证，不人为强迫模型配合。

### 用量与下一阶段

累计10次请求计数：此前鉴权1次＋阶段A5次＋阶段B4次。成功模型响应8次，另1次是故意触发的400。

- 服务实报：输入2219、输出517 token。
- 对未知usage的预期400保守估计：输入103、输出16。
- 本地账本合计：输入2322、输出533；token模式monitor。
- 请求次数额度剩余190；原30分钟窗口已启动，未重置。
- 参考目录成本约CHF0.0001262，仅统计；实际收费按所用池政策。

ID2尚未用于真实推理，阶段C尚未运行。后续调用必须检查既有账本和时间窗口；共享DR未通过前继续阻止含DR真实运行。

## 四、下一轮交付范围

公共DR优先修复DR-01至DR-05。保持已通过的预算分层、API原形态及阶段A/B证据，不重复初始化整轮账本或重新发已完成探针。

阶段A与阶段B的通过结论单独保留。含DR真实阶段C依赖新的离线DR验收，尤其是入口拒绝、真实仲裁结果、受限设备恢复、控制归属与失败重试。

## 固定版本与证据位置

主项目：21e9028a40044c4be07059db98520b603ad517c8。
Vendor：e3479ee27e2d35195c55ad18a89bb275ad1249ba。

本轮独立审查目录：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_21e9028`。
包含pytest.xml/tests.log、dr_baseline、dr_protocol_review、dr_physics_review、smoke_readiness及final-checks.json。

实际小试目录：`/home/zhang/llm_abm/outputs/live_smoke_round1`。
- stage_a_execution_record.json / stage_b_execution_record.json：固定版本、实际命令和结果。
- pilot_summary.json：调用归因、persona匹配布尔证据及分层用量。
- budget_state.json：持续使用的整轮账本，不重置。
- execution_stage_a_20261012.yaml / execution_stage_b_20261012.yaml：实际配置。
- runs/rcp-stage-a-20261012-probe/：接口结果。
- runs/rcp-stage-b-20261012/：完整闭环轨迹、checkpoint、调用统计。
- debug/：受控原始payload，禁止作为公共材料转发。

程序、vendor与原始数据未修改；真实小试仅生成独立配置和输出、消费已授权账本，并更新交接元数据。密钥只在启动进程中加载，未写入报告或命令参数。保留所有其他任务文档和未跟踪报告。

本地WSL Bash读取报告和已完成结果：

```bash
cat /home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-12_M6_SHARED_DR_AND_LIVE_PILOT.md
cat /home/zhang/llm_abm/outputs/live_smoke_round1/pilot_summary.json
```

精确离线复现命令保存在各probe脚本和dr_baseline/results.json。实际live命令已记入execution_record，避免为了查看结果再次执行真实请求。
