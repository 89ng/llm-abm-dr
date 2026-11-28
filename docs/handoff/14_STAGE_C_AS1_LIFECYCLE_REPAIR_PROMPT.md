# SWE-2 修复提示词：真实阶段 C 暴露的 AS1 决策生命周期问题

请在 WSL Linux 中定向修复 C-01、C-02，完成离线复验后交回 Codex。此次不追加真实模型调用。

项目：/home/zhang/llm_abm
基线：main 0a654f3，vendor e3479ee。
先确认最新提交和工作树，保留已有修改、未跟踪报告、真实运行产物与原始数据，不重置工作树。

先读：
/home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-13_STAGE_C_LIVE_PILOT.md
/home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-13_SHARED_DR_ROUND3.md

背景：共享 DR 协议/仲裁/恢复层离线验收已经通过（635 passed）。Codex 随后实际完成两人12tick阶段C：16次RCP调用全部成功，人1接受DR且设备执行，人2拒绝。真实模型在后续不适检查中继续作出新决定，暴露以下策略接线问题。runtime completed 与这次语义验收 needs_fixes 分别记录。

一、C-01 / P1：区分新决定与同一决定的重试

真实证据：
t=1500：人1 accept、人2 decline；
t=2400：两人新调温至21°C；
t=3300：人1新accept、人2新调温。
同一居民的三轮决定沿用同一个 DR 事件请求 ID。最后一次接受被当成旧确认重放，新调温被设备层判 duplicate。

Codex 已实际完成更明确的离线反例：
t=0 accept/decline → t=900 setpoint21 → t=1800 setpoint22；
后一次22°C均被duplicate抑制，两户停留21°C。

复现目录：
/home/zhang/llm_abm/outputs/live_smoke_round1/stage_c_analysis/identity_repro/
包含 reproduce_identity.py、summary.json、完整trace。不要修改原证据，复制到新输出目录并保持触发条件。

原因：
as1_runtime.py 的 _offer_identity 只要 obs.dr_event 非空就固定使用 dr:<event_id>。
公共层为反馈保留 accepted/declined/expired 事件，后续普通舒适触发也命中该分支。
_new_offer 的 offer_seq 虽增加，显式 offer_id 分支未将序号用于请求身份。
本次 pending_offer 已正常清空，responded_dr 也正确确认，不能用“再清理一次pending”代替修复。

要求：
- 每个新决定周期分配唯一、确定且可checkpoint的请求身份。
- 只有同一 pending 决定的 API/语义失败重试复用原 ID。
- DR 关联通过 dr_event_id 保留，事件 ID 不应成为整段事件及其后所有动作的唯一请求 ID。
- 恢复后既不能撞号，也不能把原未完成请求当新决定。
- 保留公共 DR 相同ID同载荷重放、异载荷冲突、设备去重与控制归属机制。
- 不通过删除去重、终态DR反馈或禁止合理后续调温/退出掩盖问题。

二、C-02 / P2：DR 动作菜单与当前相位一致

真实 t=3300 提示中，人1事件expired、人2declined，但菜单仍提供 accept_dr、decline_dr、withdraw_dr。
AS1菜单当前只看静态control_permissions，观察bridge未完整接入动态capabilities。

要求：
- DR协议动作同时遵守权限、当前相位和有效期。
- offered可提供合法accept/decline；accepted且事件仍有效时保留合法withdraw。
- declined/withdrawn/expired不再提供无效的新DR动作。
- 使用同一允许集合校验模型返回；模型忽略菜单时给出明确、可追踪的处理。
- 普通舒适调温与hold继续可用，保留既有物理权限、设备约束和反馈语义。
- 核对普通LLM adapter对应规则，避免两条策略路径漂移。
- 不强制模型接受、拒绝或退出。

三、离线验收

使用实际 runner + AS1 adapter + resolver + backend，LLM服务用确定性ScriptedAS1LLM：

1. accept/decline → setpoint21 → setpoint22：各次新决定ID不同，22°C真实执行。
2. accept → withdraw：独立合法决定，不因复用ID产生request_id_conflict；恢复规则保持正确。
3. 接受、拒绝、退出和结束后，后续普通不适决定正常生效。
4. 同一pending调用首次超时/错误后成功：重试ID不变，只执行一次。
5. 非空pending checkpoint恢复，以及已完成决定后的checkpoint恢复：分别保持重试身份和新决定唯一性。
6. 提示与解析动作集合覆盖offered/accepted/declined/withdrawn/expired和事件边界。
7. 保留原共享DR反例、三策略物理矩阵、居民主动调温保护、限幅恢复、no_dr对照及全量测试。

不要用真实模型强行覆盖特定行为分支，不需要付费/免费API来证明上述修复。

四、运行与资料边界

执行器：
/home/zhang/llm_abm/.venv/bin/python
全部测试在WSL Linux、CPU、清除真实API key的进程中完成。

本次真实运行：
/home/zhang/llm_abm/outputs/live_smoke_round1/runs/rcp-stage-c-20261013/

保留已有原版英文小传、original|llm-abm-smoke显式切换、telemetry、预算层与公共DR已验收实现。
正式账本累计26次、剩余174次：
/home/zhang/llm_abm/outputs/live_smoke_round1/budget_state.json
本轮不要读取/输出密钥，不修改账本、时间窗口或重跑真实阶段C。

真实CSV、cohort和批量研究继续由独立参数化任务负责。

五、交付

提供修复提交与实际版本、两个问题的原因及实现位置、修复前后真实runner离线证据、定向与全量回归、更新后的接口/决策记录。
新结果写独立目录。原真实输出保持原样。
完成后标记ready_for_codex_review，由Codex离线复验后再安排下一次真实验证。

