# 含 DR 的真实阶段 C 小试

运行完成：两名原版 AS1 居民调用 RCP Qwen，12 tick、3600 秒模拟时长，实际执行约 33.04 秒。16 次模型调用全部成功、无重试，运行状态 completed，能量守恒违规为零。

真实模型首次 DR 决定与物理控制因果链已经跑通：居民 1 接受后供暖停止、室温下降；居民 2 拒绝后没有参与控制。后续新决定暴露 AS1 请求身份和动作菜单的接线问题，**阶段 C 语义验收为 needs_fixes**。先修复离线反例，再扩展真实实验；本轮实际运行及原始产物保留。

## 真实模型选择了什么，设备如何响应

两户使用合成 1R1C 热参数、ideal_room_tracking 控制及 3500 W 供暖容量。AS1 的居民、小传、日常规划/舒适调用走真实代码及真实 RCP 模型；活动/占用/非 HVAC 负荷输入仍为 synthetic_constant。

| 模拟时刻 | 居民 1 / h001 | 居民 2 / h002 |
|---|---|---|
| 0 分钟 | 请求 19°C，执行 | HOLD |
| 15 分钟 | 请求 20°C，执行 | 请求 19.5°C，执行 |
| 25 分钟，DR 开始 | 接受降低 2 K；协议确认，唯一 companion 将目标 20→18°C | 拒绝；协议确认，无参与 companion |
| 40 分钟 | 主动请求 21°C，执行 | 主动请求 21°C，执行 |
| 45 分钟，事件结束 | 恢复状态 superseded，保留后来选择的 21°C | 保持 21°C |
| 55 分钟 | 新输出 accept_dr，但错误复用原 ID，被解释为历史确认重放 | 新输出 21°C，但错误复用 ID，被设备层判 duplicate |

人 1 的供热与温度轨迹：

| 模拟区间 | 平均供热功率 | HVAC 电量 | 实际室温 |
|---|---:|---:|---:|
| 0–25 分钟 | 3500 W | 0.416667 kWh | 18.400000→18.680640°C |
| 25–40 分钟 | 0 W | 0 kWh | 18.680640→18.533428°C |
| 40–60 分钟 | 3500 W | 0.333333 kWh | 18.533428→18.756684°C |

人 2 在 DR 接受/拒绝阶段没有参与性控制，其目标维持 19.5°C；40 分钟后改为 21°C。一小时末室温为 18.444750°C，HVAC 电量 0.889071 kWh。人 1 的一小时 HVAC 电量为 0.750000 kWh。

两户受到供暖容量限制，末温均未达到 21°C。舒适带全程固定：人 1 为 [19,22]°C，人 2 为 [19.5,23]°C；两人最终连续不适时长均为 3600 秒。

上述是本次实际功率与能耗，未设置无 DR 对照，不能据此估计节能量或人群行为分布。真实小传仅两人，不承担代表性结论。

## 需要修复的 AS1 接线

### C-01 / P1：新决定复用同一事件的请求 ID，合法新动作会被去重

真实运行的 t=1500、2400、3300 是三个独立的决定周期，pending_offer 在成功后已清空，最终 offer_seq=5。AS1 却给同一居民的这些决定分配同一个 dr:dr-stage-c-1 请求 ID。

原因：
- /home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py:1501 的 _offer_identity 只要观察中有 dr_event 就返回固定事件身份，忽略触发原因及当前事件状态。
- 同文件 :1266 的 offer_seq 虽递增，:1278 在显式 offer_id 分支没有将它纳入请求 ID。
- 公共 DR 层保留 declined/expired 事件用于反馈，因此事件结束后的普通舒适决定仍命中固定 ID。
- pending 清理和 responded_dr 确认在本次运行中均正常。

公共层相同 ID、相同载荷返回原结果的行为符合已有幂等契约。AS1 将新模型决定赋成旧逻辑请求身份，导致历史成功重放和普通动作重复抑制。

独立离线反例已实际完成：
真实 AS1 runner + ScriptedAS1LLM，t=0 接受/拒绝 DR；t=900 新请求 21°C，正常执行；t=1800 新请求 22°C，两户均因 duplicate_request_id 停留在 21°C。
该反例与真实输出分开保存，没有追加真实模型调用。

修复边界：每次新决定周期分配唯一且可恢复的身份；同一 pending 失败重试继续使用同一 ID。DR 关联用 dr_event_id 保存。保持公共协议重放、设备去重和已验收恢复机制。

### C-02 / P2：模型菜单未根据 DR 相位收窄

t=3300 的真实提示已写明人 1 的事件 expired、人 2 的事件 declined，Permitted actions 仍同时包含 accept_dr、decline_dr、withdraw_dr。人 1 因此生成事件结束后的新接受意图。

定位：
- /home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py:1118 的动作菜单仅使用静态 permissions。
- /home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_bridge.py 的观察映射未完整接入动态 capabilities。

修复边界：DR 协议动作依据当前权限、相位和有效期提供，并以同一规则校验返回内容；普通舒适动作继续可用。核对普通 LLM adapter 的对应行为，保留调温/忍受/退出选择及设备受限反馈。不要强迫模型接受 DR，也不要删除终态 DR 反馈来掩盖问题。

## 调用与数据验证

- 模型：Qwen/Qwen3.6-35B-A3B-fp8。
- endpoint：https://inference.rcp.epfl.ch/v1；并发 1。
- profile：显式 --api-call-profile llm-abm-smoke；仅附加 chat_template_kwargs.enable_thinking=false。original 预览无覆盖，显式切换继续保留；thinking 实际效果仍 unknown。
- 16 次调用：comfort 10、needs 2、guidance 2、plan 2；每人 8 次，均一次成功、finish_reason=stop。
- 本次提供方用量：输入 9985、输出 3533 token。
- 两人均 step_count=11、有 current_plan、16 个 stream memory 节点。
- 10 次舒适请求逐一验证：各自原版英文小传完整进入请求，无跨居民小传混入。原始 payload 仅保存在受控本地 debug 目录，报告不复制小传内容。

累计账本：26 次请求（此前 10 + 本次 16），剩余 174；记账输入 12307、输出 4066 token。其中提供方实报累计为 12204/4050，未知错误请求保守估算为 103/16。无在途预约。

本次依据用户“直接启动”的指令记录新的 1800 秒窗口，原账本完整备份后仅重新启用墙钟；请求、token、分阶段明细和 attempt 序号全部延续。token 仍为监测阈值。未自动追加第二次真实运行。

## 版本、配置与证据

main：0a654f39e01dcfbb0ed2c9cc9bcb8a6596599a92。
vendor：e3479ee27e2d35195c55ad18a89bb275ad1249ba。
执行：本地 WSL Linux，Python 3.12.3，CPU 热后端；语言模型由 RCP endpoint 提供。无需上传项目或申请本地 GPU。

执行配置：
/home/zhang/llm_abm/outputs/live_smoke_round1/execution_stage_c_20261013.yaml

该配置来自已交付 stage C；独立运行目录与输入路径改为绝对路径，DR 的旧 -2 K 写法规范为 offered_delta_K=2、direction=heating，保持降低 2 K 的含义。所有差异记录于 stage_c_preparation_20261013.json，未编辑交付配置或实现。

证据根目录：
/home/zhang/llm_abm/outputs/live_smoke_round1/

- stage_c_execution_record.json：命令、版本、退出状态、用量、约 33.04 秒运行时间。
- stage_c_window_20261013.json、budget_state_before_stage_c_20261013.json：新窗口授权记录与原账本备份。
- runs/rcp-stage-c-20261013/：manifest/status/checkpoint、llm_calls.jsonl、完整 traces。
- stage_c_analysis/summary.json：脱敏调用统计、小传布线验证、ID 冲突及过期动作菜单证据。
- stage_c_analysis/physics_causal_summary.json、physics_causal_notes.md：物理分段结果与舒适积分。
- stage_c_analysis/identity_repro/：单独的离线真实 AS1 runner 反例，summary.json 的 confirmed_bug=true。

修复交接：
/home/zhang/llm_abm/docs/handoff/14_STAGE_C_AS1_LIFECYCLE_REPAIR_PROMPT.md

