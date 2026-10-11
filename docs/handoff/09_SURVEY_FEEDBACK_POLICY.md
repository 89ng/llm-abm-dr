# 问卷参数化舒适反馈策略

`survey_feedback_v0` 是首阶段可运行的用户行为子模型。活动、占用和非HVAC负荷来自已有轨迹；居民依据问卷倾向、明确的温度偏好先验和当前舒适状态，在线调整设备目标、接受或撤回DR。它与LLM策略共用观察、决定、校验、执行和反馈接口。

同事后续的完整参数化活动生成器接入时，优先复用或显式替换本策略，不并列执行两份温控决策。该子模型可以用于热物理联调和初版参数化行为对照；是否预测真实居民反应，需要另外的数据验证。

## 问卷字段能支持什么

| 原始字段 | 已核实语义 | 使用方式 |
|---|---|---|
| comfort_winter 和 comfort_summer | 从Very uncomfortable到Very comfortable的舒适等级，含未知/未答 | 保留为证据或敏感性分层，不直接转成偏好温度 |
| heating_system_set_point | Always/Sometimes/Rarely/Never等频率类别 | 调节倾向；不是摄氏度或已经校准的每小时次数 |
| temperature_range_set_point_change | 0°C、1至2°C、3至4°C、超过4°C | DR提议变化的容忍类别，不是日常舒适带宽 |
| willingness_change_set_point各时段 | Mostly/Sometime/Rarely/Never等 | 按明确时间窗口的接受倾向 |
| Heating_control | Collective/Individual等 | 管理背景，不直接推断本地TRV权限 |
| heating_system_set_point_control | HEMS委托/Complete/Partial等 | 自动化委托偏好，与物理设备权限分开 |
| cooling_needs | 实际内容是供暖使用习惯，多选文本 | 标准化为heating_habit_flags，保留旧字段名来源 |
| heating_system_set_point_change_time | 少于1小时、几小时、1天、更久等 | 原问题语义未确认，先保存，不直接解释为不舒适响应延迟 |
| willingness_DR | Very likely/Somewhat likely/Not sure/Non likely等 | 总体DR背景，避免与供暖专门意愿重复计权 |

comfort字段没有“太冷/太热”方向，也没有数值偏好温度。旧脚本将不舒服机械换成冬季加温、夏季降温，是建模假设。v0不继承为调查事实。

因此 `T_pref_C` 和舒适上下界采用有来源标记的场景先验。可使用声明的工程参考温度，例如QBuildings参考室温，或研究者给定的偏好分布；不称为逐户实测偏好。虚构fixture给出明确数字，真实样本的运行配置必须选择先验及敏感性范围。舒适标签到带宽/速度的映射可作为可关闭的假设场景，不能隐藏在代码默认值中。

时段为06:00至11:00、11:00至16:00、16:00至20:00、20:00至次日06:00，使用实验当地时间。

## 原始回答与预测概率

adapter支持两类输入：原始调查回答 `raw_survey_profile` 和带预测类别概率的 `predicted_household_profile`。记录trait_source及字段来源。现有归档ID转换仅由legacy adapter处理；同事的新输出使用团队统一ID。

预测表包含 heating_dr_willingness、set_point_willingness各时段、temperature_set_point_change的类别概率。它们是类别不确定性，不直接等于每次事件参加的频率。

建议先为每个replicate和实体从类别分布抽一个持久trait，再由显式类别到事件倾向映射决定每次DR事件。未知/未答走声明的prior，不默认为拒绝。概率非负、和为1等需校验；允许的归一化有质量标记。

旧映射Always=1、Sometimes=0.5、Rarely/Never=0仅保留为legacy_mapping对照。原始3至4°C、超过4°C与预测3+°C需要不同区间分布，超过4°C必须有声明的上限。

## 参数和状态

固定参数包括T_pref、comfort_low/high、DR意愿trait、DR变化容忍、时段倾向、供暖习惯、委托偏好、物理权限、基础响应率、调整步幅/速率限制、反应延迟、cooldown以及恢复策略。每项标注survey/prediction/prior/engineering/assumption来源。

动态状态包括当前目标、活动、连续不适时长、累计暴露、待执行反应时间、cooldown截止时间、累计hazard、下一hazard阈值、当前DR事件、接受/退出状态、上次实际执行结果及随机流状态。

DR可接受变化量与日常因冷调高目标的步幅是不同参数。DR容忍0°C的人仍能为了日常舒适而调温。

## 按模拟时间执行的决策

1. 从当前snapshot读取在场、睡眠、室温或感受、固定舒适参考、有效控制、权限与DR事件。
2. 读取公共ComfortEvaluator产生的冷热偏差、连续时长和累计暴露；度时积分只由评价器在已完成物理区间计算一次。政策不再次执行exposure累加。
3. 每个检查点对所有相关居民调用不含LLM的policy.advance，按已完成时间差更新政策状态。在需要响应且没有cooldown/待执行动作时，按配置计算hazard，单位为每小时。例如 `lambda=lambda0(activity,habits)*g(cold,hot,exposure)`。g的函数、系数和单位作为场景参数记录；没有不适时日常舒适响应hazard为0，DR事件另处理。
4. 使用累计hazard：抽一次 `E=-log(U)`，累计 `H += lambda*dt_h`，在H达到E时安排响应。hazard只覆盖已完成时间，默认使用上一观测决定的分段常值lambda，并记录近似。重复snapshot不重复积分。固定条件下可求阈值交叉时间并对齐到下一个检查点，不把该时刻回写成已执行的过去动作。不要每个物理子步重新抽一个固定概率。
5. 响应时间到达后，冷时对当前请求目标增加一个有界步幅，热时减少；受独立允许目标范围、单次幅度、速率和权限约束。T_pref是通常的基准/恢复参考，不是隐含最高目标；当前目标已等于T_pref但仍冷时仍可请求提高。若设备拒绝或容量不足，读取结果，不假设温度已经达到目标。
6. 安排动作时令H=0并抽下一E，待执行和cooldown期间暂停hazard。动作完成或收到拒绝结果后进入配置的cooldown；结束后即使仍在同一不适episode，也可以重新累计。延迟期间若不适消失或方向反转，取消/重新评估pending动作并记录，不执行过时调节。所有计时使用模拟时间。
7. 新DR提案只抽一次接受决定，按时段和持久trait选择幅度并持有。跨时段是否重新考虑作为命名配置，不能每tick重新抽接受率。
8. DR期间持续不适可降低响应幅度或产生withdraw_due_to_discomfort，并提交相应目标恢复请求。退出同一事件后默认不自动重新参加。
9. 事件结束采用明确的立即/限速恢复策略返回正常目标；记录动作供恢复期分析。舒适参考始终独立。

第一阶段统一使用exact_temperature。以后启用sensation_only时，两类政策均使用同一删减后的感受payload，精确偏差和积分留在评价侧，防止反推出室温。切换观测模式作为实验因素。

不同随机用途使用独立流：traits、DR事件、hazard、幅度。种子由replicate、实体、事件/用途派生，不能受API完成顺序影响。

## 必须通过的测试

- 无DR且当前目标已经等于T_pref的冷房间，也能使居民请求提高目标；不能只有DR开始/结束的脚本。
- 相同活动天气、不同偏好/倾向产生可解释的目标和舒适差异。
- 请求先于设备响应，温度由物理推进改变，不由行为模块直接赋值。
- 固定hazard条件下细化时间网格保持累计触发机制；统计概率对应1-exp(-lambda*duration)。
- 一次DR事件的接受抽样不会因tick、运输重试或恢复而重复。
- DR容忍0°C仍允许日常舒适调节。
- 目标降低不移动评价舒适带。
- 无权限或固定末端不支持请求时，拒绝结果进入政策状态。
- cooldown、反应延迟、RNG、DR状态和轨迹游标可一致恢复。
- 用LLM fixture替换政策后，backend、resolver、时间和指标均不改变。

v0不改写归档外出、洗衣等活动。以后允许舒适影响其他活动时，作为新的行为版本并增加相应物理作用。
