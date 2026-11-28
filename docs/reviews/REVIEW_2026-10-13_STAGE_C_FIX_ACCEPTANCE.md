# C-01/C-02 修复验收与实验扩展范围

**结论：accepted（离线修复验收）。** main d3377d3、vendor 2cf86db 上，AS1 新决定身份与 DR 相位菜单两个问题均已关闭。全量复核 641 passed，离线预检 17/0；本轮范围内未发现新的阻塞问题，无需继续退回 SWE-2 修复。

建议按“新版本同规模真实复验 → 延长时长 → 增加居民数 → 单独评估并发”的顺序推进。此次未追加真实模型调用；新版本尚无真实阶段 C 结果，原阶段 C 的 completed 和当时发现的缺陷记录继续保留。

## 修复是否解决了实际问题

### C-01：每个新决定有新 ID，同一 pending 重试保持 ID

原反例使用实际 AS1 runner、ScriptedAS1LLM、共享 resolver 与热后端：

- 两名居民 t=0 接受/拒绝 DR；
- t=900 各自请求 21°C；
- t=1800 各自请求 22°C。

本轮三个独立周期分别使用 :o1、:o2、:o3；22°C 请求均 accepted 并实际生效，最终两户目标都是 22°C。offer_seq=3，无多余递增。

补充实际 runner 复验：
- 接受后退出使用新的 :o2，协议确认成功，目标 18→20°C。
- 首次模型调用超时后，t=300 重试保持 :o1，attempt 从 1 到 2，offer_seq 仍为 1。
- 非空 checkpoint 中已有 plan 和 4 条记忆；恢复后同一 pending 继续原 ID，后续新周期使用 :o2，完整 decision JSON 与不中断运行一致。

源码：as1_runtime._offer_identity 只将未应答的 offered 事件识别为首次 DR 提议；_new_offer 为所有新周期统一追加序号，已有 pending 的重试继续使用原对象。dr_event_id 继续关联事件。

### C-02：提示菜单、解析校验和真实状态一致

已确认实际导入的 EnergyAgent、Memory 和 AS1 runtime 来自本次归档快照。vendor 新增 control_capabilities 槽位，通过 bridge 写入模型观察。

| DR 状态 | 实际 AS1 提示中可用的 DR 动作 |
|---|---|
| offered | accept_dr、decline_dr |
| accepted | withdraw_dr |
| declined / withdrawn / expired | 无 DR 动作 |

普通 setpoint 和 hold 保留；静态权限移除 DR 动作后，菜单同步移除。普通 LLM adapter 的 HTTP mock 对应五种相位给出一致的协议动作集合。

过期后故意令 mock 返回 accept_dr：
- t=1800 输出 DEFERRED，原因 as1_error:malformed_decision，未确认过期参与；
- t=2100 同周期重试给合法 setpoint22，进入 READY 并实际执行；
- run completed，没有伪造过期接受。

普通 LLM adapter 对三种终态下的非法 accept 同样进入可追踪的失败结果。

## 公共链路是否回归

14 个共享 DR 物理场景和 checkpoint/控制归属边界全部通过，均 completed、first_failure=null、能量平衡违规为零。与 0a654f3 相比，完整目标序列、最终室温、交付热量和 HVAC 最终能源逐值相同。

- survey、LLM mock、AS1 限幅路径仍为 6→5→6°C。
- 非空 pending 恢复队列续跑只执行一次恢复。
- 同 tick 居民新控制胜出时，恢复正确 conflict_lost，状态 superseded。
- 两户六小时 with_dr、no_dr 均完成 72 步，全部 next_state 与前版一致。

本次改动限于 AS1/LLM 策略身份与动作菜单；已验收的共享 DR 协议、设备仲裁、恢复和物理结果保持有效。

## 现在可以扩大到什么程度

1. **先做修复版原规模真实复验。**
   沿用已授权 ID 1/2、原版英文小传、并发 1、两人 12 tick，固定新 main/vendor，使用新 run_id。观察新的决定周期 ID、终态 DR 菜单、失败重试和实际控制。模型合法选择 HOLD 或拒绝也算有效结果，不要求它重现上一轮接受/拒绝分支。

2. **通过后先延长时长。**
   建议仍使用两人、单并发，将短时窗口延至约 6 小时，安排一个完整 DR 事件及前后恢复观察。重点检查多次独立舒适决定、活动计划/记忆持续推进、事件结束后调温，以及长时间运行的请求量和等待时间。保持其余实验设置可比较。

3. **再增加人数和研究复杂度。**
   新增居民前确定 persona/cohort 选择与对外发送范围；目前明确授权的原版小传仍只有 ID 1/2。人数、时长、重复数、活动源和并发逐项调整，便于定位变化原因。扩展配置与预算单独记录，避免通过降低决定频率、裁剪小传或输出来塞回旧 smoke 包络。

4. **正式批量研究仍有明确前置工作。**
   现有真实 C 使用 synthetic_constant 活动/占用/非 HVAC 负荷和合成热参数。它适合验证控制链路与运行稳定性。用于比较 LLM 与参数化居民的正式研究时，需要选定相匹配的活动输入、规范化 cohort、随机重复及评价口径；这部分继续按独立参数化任务与公共接口分工推进。

当前无需为了扩大居民数同时提高并发。先保留已测过的单并发，并记录请求等待和墙钟，再根据测量结果选择后续运行资源。本报告未执行扩大实验。

## 原证据误写如何处理

SWE-2 披露曾覆盖：
/home/zhang/llm_abm/outputs/codex_review/2026-10-13_6865e53/dr_protocol_review/

其中 supplement 的三个用例已在原主项目基线重新生成。本次读取确认：
- future_effective 仍呈现提前接受/执行；
- binding_collision 仍呈现原记录被覆盖后的冲突；
- invalid_direction 仍呈现拒绝结果与 accepted 状态矛盾。

因此原故障语义已重建。没有误写前全部文件的独立指纹或原始副本，本次无法确认“逐字节恢复”，应将受影响产物视为重新生成的历史复现。此次验收使用新的独立输出目录；判定不依赖受影响历史文件的字节保真性。后续复跑须先重定向并检查所有硬编码输出路径。

正式小试账本的 SHA256 与上轮结束时记录相同；真实阶段 C 的执行记录、status 和 checkpoint 在本次审查前后均未改变。账本累计 26 次，剩余 174，无在途预约。本轮零真实调用；上一窗口已过，后续实际执行另记窗口并延续累计用量。

## 固定版本与测试方法

- main：d3377d3cd949f01164fca8371cca38d7ac3a89a7。
- vendor：2cf86dbbe951e56fee6f30625e26af3d492874a1。
- WSL Ubuntu Linux，Python 3.12.3，CPU。
- 解释器：/home/zhang/llm_abm/.venv/bin/python。
- 主项目和 vendor 均导出固定源码；vendor 的无关绝对 _dist 链接未复制，记录在 environment.json。
- 定向 AS1 探针将 vendor 两个 packages 目录显式加入 PYTHONPATH，并验证实际 module.__file__。
- 首次纯归档全量测试为 638 passed / 3 preflight failed。失败源于归档没有 vendor Git 元数据，无法通过固定来源检查。随后在同一干净主项目检出上、显式导入固定主项目/vendor 代码复核，全量 **641 passed，6 个依赖弃用警告，51.75 秒**。
- local_baseline 的独立 offline preflight 为 **17 ok / 0 failed**。
- 主项目和 vendor tracked 工作树无实施修改，原未跟踪文档保留。

审查根目录：
/home/zhang/llm_abm/outputs/codex_review/2026-10-13_d3377d3/

证据：
- c01_identity/summary.json、supplement_results.json：原反例、退出、失败重试及非空恢复。
- c02_menu/results.json、probe.log、verification_notes.md：五相位菜单和无效返回处理。
- dr_physics_review/trajectory_metrics.json、run_health.json、verification_notes.md：14 个物理用例与恢复边界。
- dr_baseline/results.json：两户六小时对照。
- tests_git_checkout.log、pytest_git_checkout.xml：最终全量结果；tests.log、pytest.xml 保留首次归档预检失败，未覆盖。
- preflight.json、module_paths.log、environment.json：运行环境、导入来源和固定版本。
- protected_artifacts_check.json：账本与阶段 C 产物保护校验。

定向复跑命令（本地 WSL Bash；输出路径均为本次独立目录）：

~~~bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-13_d3377d3/source
export URBAN_ENERGY_ROOT="$PWD"
export PYTHONPATH="$PWD/src:$PWD/vendor/agentsociety_v1/packages/agentsociety:$PWD/vendor/agentsociety_v1/packages/agentsociety-community"
export PYTHONDONTWRITEBYTECODE=1 JAX_PLATFORMS=cpu
export RCP_API_KEY= OPENAI_API_KEY= DEEPSEEK_API_KEY=
/home/zhang/llm_abm/.venv/bin/python ../c01_identity/reproduce_identity.py
/home/zhang/llm_abm/.venv/bin/python ../c01_identity/supplement_c01.py
/home/zhang/llm_abm/.venv/bin/python ../c02_menu/probe_menu.py
~~~

