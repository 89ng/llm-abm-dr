# 共享 DR 第三轮修复独立验收

**结论：accepted。** main 0a654f3 上，上一轮 DR-R2-01、DR-R2-02、DR-R2-03 全部关闭。已通过的共享物理、权限、恢复和幂等行为保持一致，本轮复验范围内未发现新的阻塞问题。无需再为这三组问题向 SWE-2 发起修复轮次。

此结论覆盖当前同步 runner 中的共享 DR 离线闭环，可作为进入含 DR 真实小试阶段 C 的代码验收依据。阶段 C 本轮未执行；原小试时间窗口已过，后续执行需安排窗口并保留累计用量。

## 三组问题的关闭证据

| 问题 | 独立复跑结果 |
|---|---|
| DR-R2-01：异常批次双执行与错误包身份 | 仅 elapsed_s 错误时，居民 25°C 请求返回 snapshot_mismatch、无 applied_action；恢复 20°C 单独合法执行。同户仅一条控制。错误 run_id 的最终控制包身份已回到当前 it-dr。 |
| DR-R2-02a：非法规格的状态残留 | 非法 direction 返回 dr_invalid_spec；参与保持 offered，settled 为空，日志无 accepted，目标保持 20°C。 |
| DR-R2-02b：未来请求提前执行 | t=0 提交 effective_from_s=900 被 not_yet_effective 拒绝，无控制和参与确认；t=900 用原 ID 重试才接受，随后区间执行 20→18°C。 |
| DR-R2-03：错误绑定覆盖已确认记录 | 错误家庭重用已确认 ID 返回 request_id_conflict；原合法请求重放仍返回 dr_accepted，不重复执行控制。首次错误绑定也不污染 ID，后续合法同 ID 可成功。 |

修复源码核对：
- /home/zhang/llm_abm/src/urban_energy/simulation/action_resolver.py:57 定义 batch_matches_snapshot，runner、DR manager、resolver 共用完整 run/tick/snapshot/elapsed 检查。
- 同文件生成 ValidatedControls 时采用冻结观测的运行身份。
- /home/zhang/llm_abm/src/urban_energy/simulation/dr_session.py:352 先保护已存在请求记录；新身份错误不存入记录。
- 同文件 :376 起校验请求时效；:406 保留新请求权限校验；:478 起先完成规格计算再提交参与状态。

额外近邻验证：无 accept 权限仍返回 no_permission、不确认参与、不改目标；原记录保护及 checkpoint 后重放矩阵在全量回归中通过。

## 已验收行为的回归

本轮重跑原 10 个协议反例、3 个上一轮新增反例、3 个直接相关近邻案例；重跑 14 个物理用例、4 个批次/恢复组合用例，以及两组 checkpoint 边界。

- survey、LLM mock、AS1 scripted 的实际适配链路均经过共享 runner、resolver 和热后端。
- 正常批次的同户竞争只有一个真实执行者，失败方 conflict_lost 且 applied_action=null。
- 限幅恢复保持正确：基准 6°C→请求 4°C→实际执行 5°C，退出或事件结束恢复到 6°C。
- DR 18→居民 19→居民 18 后，事件结束保持居民的 18°C，恢复标记 superseded。
- 非空恢复队列 checkpoint 续跑与完整运行的目标序列、最终室温一致，apply 和 restore 各执行一次。
- 恢复与居民同 tick 竞争时，居民 19°C 胜出，恢复诚实失败且不覆盖居民选择。
- 在真实 runner 的 resolver 边界注入首次恢复的 snapshot_mismatch，下一 tick 的 restore:2 成功，最终恢复 20°C。
- 零提议、提议幅度约束、无权限、固定末端和容量限制无回归。

14 个主要物理场景的目标序列、最终室温、交付热量与 HVAC 最终能源均与上一轮逐值一致，见 dr_physics_review/trajectory_metrics.json。

原两户六小时配置均完成 72 步，first_failure=null，能量守恒违规为零。
有 DR：接受、拒绝、退出各一次；h002 目标 20→18.029734°C 一次性参与，随后为居民自己的调温，未发生重复累计降温。
无 DR：6 次有效普通调温。
两种配置全部 next_state 均与上一轮固定证据一致。

## 测试与固定环境

- main：0a654f39e01dcfbb0ed2c9cc9bcb8a6596599a92。
- vendor：e3479ee27e2d35195c55ad18a89bb275ad1249ba。
- WSL Ubuntu Linux，Python 3.12.3，解释器 /home/zhang/llm_abm/.venv/bin/python。
- CPU；测试环境清空推理 API key；本轮零真实推理。
- 全量测试：635 passed，6 个依赖弃用警告，55.43 秒。
- offline preflight：17 ok / 0 failed。
- 实现 tracked 工作树无改动，已有未跟踪交接、审查和小试文档保留。

快照：
/home/zhang/llm_abm/outputs/codex_review/2026-10-13_0a654f3/source

独立证据根目录：
/home/zhang/llm_abm/outputs/codex_review/2026-10-13_0a654f3/

证据索引：
- environment.json、tests.log、pytest.xml：固定版本与全量测试。
- dr_protocol_review/results.json、supplement_results.json、adjacent_results.json：协议反例与近邻验证，配套脚本/日志保留。
- edge_review/results.json、verification_notes.md：异常批次身份、唯一控制与真实 runner 恢复重试。
- dr_physics_review/summary.json、boundary_results.json、ownership_boundary_results.json：三策略适配、物理与恢复边界。
- dr_baseline/results.json：两户六小时有/无 DR 对照与逐状态比较。
- live_state_readonly.json：正式账本未变的校验记录。

本地 WSL Bash 复跑：

~~~bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-13_0a654f3/source
export PYTHONPATH="$PWD/src" URBAN_ENERGY_ROOT="$PWD"
export PYTHONDONTWRITEBYTECODE=1 JAX_PLATFORMS=cpu
export RCP_API_KEY= OPENAI_API_KEY= DEEPSEEK_API_KEY=
/home/zhang/llm_abm/.venv/bin/python -m pytest tests/ -q -ra -p no:cacheprovider
/home/zhang/llm_abm/.venv/bin/python ../dr_protocol_review/supplement_protocol_probe.py
/home/zhang/llm_abm/.venv/bin/python ../dr_protocol_review/adjacent_protocol_probe.py
/home/zhang/llm_abm/.venv/bin/python ../edge_review/probe_edges.py
~~~

探针退出成功表示证据采集完成，验收结论结合具体状态、动作反馈、控制及物理轨迹得出。

## 真实小试与剩余边界

此前阶段 A 已完成 5 次 HTTP 探针；无 DR 阶段 B 已完成 ID 1、3 tick、4 次模型请求，模型选择 HOLD。thinking 参数实际效果仍 unknown。

阶段 C 未执行。本轮未改预算、API profile、telemetry、原版英文小传或正式账本。累计请求保持 10 次（鉴权 1 + A 5 + B 4），上限剩余 190；记账输入 2322、输出 533 token，包含未知请求的保守估算。token 继续采用监测模式。原 1800 秒窗口已经过期，没有重置；后续安排新的执行窗口时须保留已有累计记录。

正式账本：
/home/zhang/llm_abm/outputs/live_smoke_round1/budget_state.json

既有接口限制：外部直接重送旧 ACCEPTED 设备反馈可改变家庭控制归属。当前同步 runner/resolver 的自然重放走 DUPLICATE，未发现其正常路径触发条件。本项继续保留为未来异步反馈接口的设计边界。

本次验收验证软件闭环和确定性行为分支。真实模型的 DR 选择与相应温度、能耗反馈由阶段 C 观测；真实人群预测性能、GPU 规模、外部参考工况和延期的夏季控制仍按各自研究计划推进。

