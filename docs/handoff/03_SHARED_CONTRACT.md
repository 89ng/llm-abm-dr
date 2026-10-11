# 公共接口与因果时间协议

公共接口版本为 `0.1`。M0 负责将本规格转为类型、校验器和虚构示例测试；M1 至 M4 在同一版本上工作。内部调用可直接使用 Python 类型，跨进程和回放使用 JSONL；无需先建设消息中间件或微服务。

## 单位和标识

- 时间统一为整数 `elapsed_s`，从本次 run 的起点开始。`tick_id` 单调递增，`dt_s > 0`。
- 调度协议统一采用区间 `[elapsed_s, elapsed_s + dt_s)`。区间开始读取状态、提交动作，区间结束输出 next_state。
- 日历以 `calendar_start` 与 `calendar_timezone` 映射；通常为 Europe/Zurich。控制逻辑不得使用开发电脑的 Asia/Shanghai 时区。
- EPW 的当地标准时和 TMY 年份映射由 weather adapter 定义，不能自动当成含夏令时的真实观测时间。
- 功率 W，能量 kWh，温度 °C，温差 K，热容 J/K，传热系数 W/K，流量 kg/s。旧 Wh/K 热容在入口乘3600。
- `run_id`、`source_run_id`、`replicate_id`、`person_id`、`household_id`、`building_id` 均为字符串。建筑关联可为空；不把近似GIS匹配直接当成已证实的共用供热系统。
- 团队后续输入采用统一ID命名空间。只有旧归档走本地一次性身份对照；对外fixture使用稳定替代ID并声明namespace。

## 组件职责

| 组件 | 输入 | 输出 | 状态归属 |
|---|---|---|---|
| BehaviorSource | 当前时间、允许的已知日程 | BehaviorFrame | 轨迹游标或生成器状态 |
| ResidentPolicy | ObservationBatch | DecisionBatch | 人物记忆、随机状态、决策冷却期 |
| ActionResolver | 决策、设备能力、权限、当前控制 | ValidatedControls 和 ActionOutcome | 当前有效控制和动作去重记录 |
| ThermalBackend | 物理状态、天气、人数、非HVAC得热、有效控制 | 下一状态与分载能结果 | 家庭和建筑热状态及设备状态 |
| ComfortEvaluator | 下一状态、在场状态、固定偏好 | ComfortState | 暴露积分和连续不适时长 |
| Coordinator | 以上组件 | 一致的 tick 结果与checkpoint | 因果时钟和阶段完成记录 |

`BehaviorSource` 提供的占用、活动和电器输入可以是固定回放，也可以来自实时模型。`ResidentPolicy` 负责舒适引起的控制反馈。完整实时生成器可实现两者，但必须保留这两个接口的语义。

## 核心类型

所有消息包含 `schema_version`、`run_id`、`tick_id`、`elapsed_s`。未知值用 null 加质量标记，不把未知解释为0。

### BehaviorFrame

包含 `dt_s`、`source_kind`、`source_run_id` 和 `households`。每个家庭记录：

- `household_id`、`building_id`；
- `occupants_present`、`occupants_sleeping`；没有人数时允许null，同时必须提供 `household_occupied`、`household_sleeping` 布尔值，并用 `occupancy_semantics` 标明 household_presence_boolean；有计数时布尔值可作为经一致性校验的派生字段；
- `non_hvac_electric_power_W` 或显式电器状态，二者同时出现时必须声明哪个是权威值；
- `activity_code`、可选 `person_activity`；
- `quality_flags`、`mapping_provenance`。

字段表示区间内状态或平均功率，而非整区间电量。数据适配器要先确认源数据语义。精确内部得热由共享参数映射计算，不能把电器总电功率和其派生热增益重复相加。

### ObservationBatch

包含当前 `snapshot_id`、`previous_snapshot_id`、`observation_delta_s`、`calendar_time`、本步已到达的 `events` 和本检查点相关的 `persons`。初始delta为0；后续delta表示已完成的时间区间，重复snapshot不能再次累计。所有相关居民先廉价更新，再筛选需要正式决定的人。每个人包含：

- person、household、building ID，当前活动和是否在场；
- 第一阶段 `observation_mode=exact_temperature`，两类政策都读取相同精确室温；sensation_only作为后续可选扩展；
- `comfort_reference` 的上下界和来源，`comfort_state` 的冷热偏差、连续越界时长、占用加权度时；
- `requested_setpoint_C`、当前实际设备控制及上次动作结果；
- `control_capabilities`、`control_permissions`；
- 已发布 DR 事件、奖励、退出条件和允许获取的预测。

以后启用sensation_only时，政策payload只包含类别感受和明确允许的持续时长，移除精确温度、可反推温度的数值偏差及精确累计指标；公共评价器仍保存完整精确指标，不能通过另一字段泄露。

未来整天的轨迹可以由回放器持有，但策略只能看到到当前时刻已发布的内容以及场景明确允许的预报。

### DecisionBatch

含 `snapshot_id` 与 `decisions`。每条含：

- `request_id`：同一逻辑决定重试时不变；
- person、household ID；
- `action_type`；
- `requested_value` 和明确单位；
- `effective_from_s`、`valid_until_s`；
- `reason_code`、可选短说明；
- `policy_kind`、`decision_status`。

第一阶段必要动作：`hold`、`request_local_setpoint`、`accept_dr`、`decline_dr`、`withdraw_dr`。可选动作：`request_terminal_opening`、`request_wcc_offset`、`change_clothing`、`open_window`、`defer_appliance`。可选动作只有在物理效果和权限已实现时才出现在 capabilities 中。

策略不能直接写入室温、热功率、COP 或个人评价舒适带。`accept_dr` 本身不瞬间降低温度；由策略给出相应控制请求，或由显式已选的DR方案映射到请求。

### ActionOutcome

每条记录原始请求、校验后请求、实际控制变化、`status` 和 `reason_code`。status 为 accepted、rejected、clipped、deferred 或 duplicate。同时记录作用对象、起止时间、权限和冲突解决规则版本。

即使拒绝也反馈给居民；下一步政策不能误以为请求已经执行。

### StepResult 和 FeedbackBatch

`StepResult` 必须包含完整权威 `next_state`，其中包括每户T_air、可选T_mass、各设备/迟滞状态、必要建筑状态、累计物理量及结束时间；同时包含区间起止、各家庭的开始和结束室温、`heating_delivered_W_avg`、`cooling_removed_W_avg`、分载能区间能量、非HVAC电量、储热变化、容量限制、能量平衡残差和数据质量标记。输入天气和得热应能由manifest及trace复现。

`FeedbackBatch` 给策略返回下一时刻观测、实际执行结果、累计舒适代价、DR状态和待处理事件。分载能至少区分 electricity、gas、oil、district、biomass、other、unknown；unknown 单独报告覆盖率，不进入“电网节电”的确定数值。

## Python 目标接口

~~~python
class BehaviorSource:
    def reset(self, run_config, entity_map): ...
    async def frame(self, elapsed_s: int, dt_s: int) -> BehaviorFrame: ...
    def snapshot(self) -> dict: ...
    def restore(self, state: dict) -> None: ...

class ResidentPolicy:
    def reset(self, profiles, seed_spec): ...
    def advance(self, observations: ObservationBatch) -> DecisionSchedule: ...
    async def decide(self, observations: ObservationBatch) -> DecisionBatch: ...
    def ingest_feedback(self, feedback: FeedbackBatch) -> None: ...
    def snapshot(self) -> dict: ...
    def restore(self, state: dict) -> None: ...

class ThermalBackend:
    def reset(self, parameters, initial_state): ...
    def step(self, state, dt_s, weather, behavior, validated_controls) -> StepResult: ...

class ComfortEvaluator:
    def reset(self, profiles, initial_state): ...
    def advance(self, comfort_state, completed_physics_segments, profiles): ...
    def snapshot(self) -> dict: ...
    def restore(self, state: dict) -> None: ...

class ActionResolver:
    def resolve(self, decisions, snapshot, capabilities, active_controls): ...
~~~

`DecisionSchedule` 返回due_person_ids、next_due_s及reason_codes。`ResidentPolicy.advance` 是不调用LLM的廉价更新：根据已完成区间和新事件更新政策计时/hazard，重复snapshot幂等；`decide`仅对到期者执行。`ingest_feedback`接收动作结果与公共舒适状态，不再次积分舒适暴露。ComfortEvaluator是连续不适时长和度时积分的唯一所有者，政策保存其只读副本。

CPU参考物理 step 为确定性函数；GPU后端保持同样外部语义。耗时数值计算由coordinator放到合适的线程/进程或批量服务执行，不要求它为 async，也不在持全局锁时等待。

## 每个协调区间的顺序

1. 读取 `t_k` 的完整物理状态、上一已完成区间的公共舒适状态、活动输入和已到达事件，冻结观测。
2. 对全部相关居民运行廉价policy.advance，更新到期事件/hazard，再筛选due居民；其余居民继续当前有效控制和活动。
3. 并行调用政策，等待本区间所需决定。网络等待只增加墙钟时间。
4. 校验请求版本和snapshot；按稳定规则合并同户与楼栋共享动作，建立有效控制。
5. 将控制作用于 `[t_k, t_k+dt)`，按需要分物理子步推进。
6. 仅由ComfortEvaluator在已完成的物理子步累计舒适暴露；到下一个决策检查点发布新观测。
7. 写入区间记录和下一时刻反馈；所有必要部分一致后提交checkpoint。

计划的DR边界、活动边界、控制到期时间必须成为区间切分点。舒适事件按可配置的短物理检查步长发现；触发后最迟在下一个检查点决策，而不是等1至3小时的活动完成。

建议起步协调/检查步长300秒，旧600秒LLM轨迹和900秒随机轨迹通过adapter映射到该网格。300秒是开发设置，不是校准结果；测试同时覆盖60、300、600、900秒。

## 冲突与失败

同户采用预先配置的 household controller 或稳定的优先级/聚合规则，禁止按API返回先后决定。MFH共享容量由building resolver统一分配；只有在建筑分组和容量来源可信或明确为虚构测试时才启用耦合。

默认性能/科研运行在无法完成必要决定时暂停并保存失败信息。可配置的“保持上一动作”降级必须在manifest声明，并记录人群、次数和持续时间，不静默换模型。

晚于已提交tick的决定被拒绝；重试使用相同request_id并保证动作幂等。重复或乱序运输允许，跨tick回写不允许。

## 恢复与随机数

checkpoint 绑定同一run和已完成区间，保存物理状态、设备滞回、舒适累积、有效控制、回放游标、政策记忆、随机数状态、动作去重表、数据/配置hash和模型版本。先写临时文件再原子提交完成标记；不能恢复一半人物到新时间、一半环境到旧时间。

随机数按 replicate、entity、purpose 派生，不按任务完成顺序取同一个全局RNG。批大小或并发档位改变时，离线随机测试应得到相同结果。

## 配对实验

统一记录设备模式、RC阶数、天气、人员集合、舒适参考、权限、初始状态和随机种子。首先把同一组标准动作从两种adapter送入backend，物理输出必须一致；随后才比较由不同策略实际生成的动作。

指标同时报告墙钟耗时与模拟时间内的反应延迟。接口正确性、物理正确性、行为真实性分别验收。
