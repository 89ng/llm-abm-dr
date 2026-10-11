# M3 回放器（replay）

同一 JSONL 契约（`contracts.TransportLine` + `frame_end` watermark）上的
三种 transport；同一输入 + 同一动作 + 同种子下三者物理结果一致（D08）。

## Transport

| 模式 | 语义 |
|---|---|
| `fast`（默认/CI） | 虚拟时钟：不 sleep，按模拟时间发布 frame |
| `paced` | `sim_seconds_per_wall_second`，有界 `asyncio.Queue` + 背压 |
| `fault` | 可复现（种子化）延迟/乱序/重复/缺失/429/断点；全部动作记入 `fault_log`；已提交 tick 拒绝回写 |

`FrameCollector` 提交条件：收到 `frame_end.complete=true` 且
`expected_household_ids` 全部到达；event_id 去重（幂等）；写入
`<= committed_tick` 的行被拒绝；缺失 → 该 tick 不提交（暂停/失败由调用
方决定），不得把缺席当无人居住。

## 三类运行

1. `archived_trace`：`Replayer(ArchivedTraceSource|Hvac15MinSource)`，
   反馈仅记录、轨迹不变。
2. `scripted_feedback`：`run_fixture_loop(scenario, source,
   ScriptedFeedbackPolicy)` —— 走 Observation→Decision→Resolver→
   StepResult→FeedbackBatch 全契约路径的确定性闭环测试。
   `FixtureResolver`/`FixtureThermalBackend` 是测试替身（在每个
   StepResult 的 `fixture_calculation` 中声明），集成时由 M2/M5 组件替换。
3. 组合运行：`composed_run(scenario, archived_source, policy)` ——
   归档活动/负荷 + 注入式 `ResidentPolicy`（M4 `survey_feedback_v0`
   交付后原样接入；M3 不另写反馈策略）。

## 未来随机生成器 adapter 协议（字段对照模板）

同事生成器接入时实现 `contracts.BehaviorSource`（+
`ResidentPolicy` 若含舒适闭环）。字段对照须逐行填写并标注来源/未决：

| contract 字段 | 生成器提供 | 单位/语义确认 | 状态 |
|---|---|---|---|
| `occupants_present` / `household_occupied` | ? | 人数/概率/布尔 | 待同事确认 |
| `non_hvac_electric_power_W` | ? | 区间均功率/瞬时；含不含 HVAC | 待同事确认 |
| `activity_code` | ? | 类别表/自由文本 | 待同事确认 |
| 时间 | ? | 区间开始/结束/采样点 | 待同事确认 |
| RNG | ? | 种子派生/快照恢复/分批 | 待同事确认 |
| 反馈 | ? | 可否按步读室温/结果并改后续行为 | 待同事确认 |

若同事只交付整天 CSV：回放适配可完成，但**不能声称**生成器实现舒适
闭环；组合运行须清楚标识。
