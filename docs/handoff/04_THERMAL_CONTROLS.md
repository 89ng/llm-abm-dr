# 共享热物理和可选控制方案

两类行为策略通过同一个后端计算室温、实际供热和最终能源。后端负责物理和设备运行，居民是否接受DR、是否因不舒适改目标由行为侧决定。

## 热状态模型

第一阶段实现 `rc_1r1c` 的向量化CPU参考版。统一使用J、W、s：

~~~text
C dT/dt = UA (T_out - T) + Q_people + Q_appliance + Q_solar
          + Q_heating - Q_cooling
E_kWh = integral(P_W dt_s) / 3_600_000
~~~

固定区间输入、线性1R1C可使用解析离散更新。设备输出依赖室温时，使用明确的子步或一致的离散方案；不能先任意clip温度来代替求解能量平衡。每区间保存开始/结束温度和平均热流，能量残差与积分方式一致。

第二阶段实现可选 `rc_2r2c`，将室内空气/快速响应与建筑热质分开，例如：

~~~text
C_air dT_air/dt = H_out (T_out-T_air) + H_mass (T_mass-T_air) + Q_conv
C_mass dT_mass/dt = H_mass (T_air-T_mass) + Q_rad
~~~

Q_conv 包括所声明的供热和对流得热；Q_rad 是分配给热质的得热。C_air、C_mass、H_out、H_mass 和得热分配均明确配置。这是紧凑的比较模型，不能声称从一个总热容唯一识别了两个热容和热耦合参数。参数不足时通过显式 archetype/敏感性配置运行，或拒绝该模式；不隐式套用随机逐户参数。

两种阶数保持同一外部接口。2R2C 的测温输出为T_air；若没有辐射温度模型，就将舒适指标称为空气温度代理，不冒充完整PMV/PPD。

## 四种设备控制模式

| 枚举 | 运行机制 | 主要用途 |
|---|---|---|
| `ideal_room_tracking` | 计算达到目标所需供热，受非负与容量限制 | 保留历史控制参考 |
| `wcc_fixed_terminal` | WCC供水，固定/预设末端开度或流量，无设备自动室温调节 | WCC主导的简化参照 |
| `wcc_proportional_terminal` | 同样WCC，连续饱和比例末端 | 机械TRV的优先等效近似 |
| `wcc_hysteresis_terminal` | 同样WCC，末端两态迟滞 | 粗粒度结构敏感性比较 |

四种模式均实现，配置可以逐楼栋/家庭选择；一次行为模型比较内，同一家庭的设备模式必须相同。

### 理想室温追踪

以本步起始状态和外部热流求需要的供热功率，令 `Q_heat=max(0,min(Q_required,Q_capacity))`。容量不足时保留目标偏差。降低供热目标不能产生负热量或瞬间冷却。

供冷只有在设备能力和场景显式启用时才通过另一条有容量限制的路径执行。不能把负供热当成免费供冷，也不能同时供热和供冷。

### WCC 热源

最简heating curve 可用设计点参数表示：

~~~text
T_supply_requested = clip(T_supply_ref
                         + slope * (T_out_ref - T_out)
                         + accepted_building_offset,
                         T_supply_min, T_supply_max)
~~~

供热季节、室外启停阈值、曲线、限幅和热源容量均可配置。`accepted_building_offset` 只来自有权限的建筑级请求。曲线是室外温度到供水温度的控制关系，不是QBuildings能耗signature，也不是直接的 `Q_heat=f(T_out)`。

水与房间间的温差会影响热量，即使设备控制器没有感知室温。把换热方程里的室温依赖解释为理想室温反馈是不正确的。

### 末端换热

第一版可采用准稳态、能量守恒的末端模型。若有显式流量，一个可实现的简化为：

~~~text
H_effective = m_dot * c_water * (1 - exp(-UA_emitter/(m_dot*c_water)))
Q_emitter = max(0, H_effective * (T_supply - T_room))
T_return = T_supply - Q_emitter/(m_dot*c_water)
~~~

零流量时Q=0，单独处理数值极限；实际Q再受分配到的热源能力限制，并据实际Q回算回水。末端UA、最大流量及开度到流量的曲线来自显式参数/原型，而非编造逐户实测值。这种简化不等于详细水力网络或经过现场校准的散热器模型。

如果改用 `H_emit*(T_water_proxy-T_room)`，必须在配置中说明代理水温、导热参数和供水到代理温度的关系。两种末端实现分开命名和测试。开度比例不直接等于热功率比例。

### 固定末端

设备自动控制不利用室温误差调节开度，也不反算“恰好达到房间目标”所需热量。居民舒适反馈仍运行：

- 有建筑控制权限的SFH代表可请求WCC参考/偏移调整，由resolver映射；
- 无建筑权限、且无可调本地末端的MFH租户，其本地目标请求返回不支持/无权限，居民收到反馈后可维持、退出DR或选择已实现的其他动作；
- 如需模拟人为调节普通手动阀，应作为明确的 manual override 能力，开度在两次人类动作之间保持，不伪装成设备自动室温控制。

只有通过能力和权限校验的请求才生效。两类行为模型使用同一规则。人的反馈使整个系统闭环，不改变设备控制器“无自动室温调节”的定义。

### 连续比例末端

可用等效温度代理和宽比例带：

~~~text
u = clip((T_close - T_proxy)/proportional_band_K, 0, 1)
~~~

T_close 由有效本地目标与明确offset关系决定；T_proxy 默认可用模拟室温作为等效假设，不声称代表实际散热器旁的阀头温度。允许全体共享参数或少数有依据原型，不要求每户未知的感温器状态。

应出现中间开度和饱和区。若增加阀门响应时间，必须在state和checkpoint中保存；第一版可以不加。

### 两态迟滞末端

~~~text
T_proxy <= T_target - half_band_K: open
T_proxy >= T_target + half_band_K: closed
otherwise: keep_previous_state
~~~

保存open/closed状态。`half_band_K` 与总带宽必须用不同名称，避免把±1K误写成总带宽1K。目标改变后的状态更新规则在配置中声明，保持试验间一致。该模式是粗近似，不能宣称与机械TRV连续比例机制等价。

## 人的舒适反馈

舒适计算与居民决策分离。共有的评价器更新：

- 当前冷热偏差；
- 连续越界时长；
- occupied cold/hot degree-hours；
- 不舒适占用时长；
- DR接受、退出和动作未被执行的历史。

个人舒适带的来源可能是调查、文献原型或实验假设，须记录。评价参考独立于设备目标和DR建议。衣着/活动改变若进入舒适模型，需要明确公式和数据来源；没有实现时不提供这类有效动作。

LLM策略和随机策略都必须消费当前反馈并能提出设定点调整、保持或退出请求。共同的生理/舒适状态计算不强制二者采用相同决策函数。阈值、迟滞和冷却时间是可配置行为参数。默认在有人的空间累计占用舒适代价，睡眠不自动视为无人在家。

## 参数映射与不确定性

| 量 | 来源或处理 |
|---|---|
| household area | 优先问卷住宅面积；缺失时使用带标记的原型估计 |
| building area | 保留QBuildings整栋面积，用于范围与缩放检查 |
| thermal capacitance | specific Wh/m²/K × 单户面积，再乘3600 |
| UA | specific kW/m²/K ×1000×单户面积 |
| solar aperture | 确认字段是面积还是系数，按明确分配规则使用 |
| capacity | 区分设备铭牌、signature估计与人为假设；保留来源 |
| heating curve/emitter | 显式原型或情景参数，不从energy signature直接推导 |
| COP/efficiency | 可选legacy公式用于复核；正式函数声明适用范围、限幅与假设 |

现有90 Wh/m²/K、0.002 kW/m²/K、30m²/room、150m²面积上限、0.8/2°C setback等都是旧脚本假设。放进 `legacy_compat` 配置，不作为所有家庭的隐含默认值。

两个零建筑面积、13个缺少热工signature的记录进入质量处理。输入缺失可拒绝、隔离或按声明策略插补，不能传播NaN到全天，也不能把缺失负荷当0。

同一EGID被多个样本复用不证明它们实际共同居住。真实建筑耦合需独立确认；否则保留独立样本，另用虚构多户建筑测试共享容量与权限。

## 载能和冷却

输出分别记录供给房间的热量、HVAC电量、非HVAC电量、gas、oil、district、biomass及other/unknown。未知系统不能默认为电阻加热。复合系统需要显式份额或明确的情景选择。

热泵有供暖能力不代表已具备或允许供冷。供冷默认仅对有明确能力标记的场景启用；不将住宅类别或地理位置当作设备能力。空调耗电只能归入HVAC或已明确的外生电器通道之一。

## 初始化 预热和恢复

支持 warmup、evaluation、recovery 三段，指标默认只统计指定评价段及独立恢复段。预热保持同一策略/设备规则，允许用声明的合成或循环边界条件，不能借用未来已知反馈。用状态收敛或预热长度敏感性确定是否足够。

恢复窗口需覆盖主要温度/蓄热恢复；若达到最大时长仍未恢复，输出censored标记及残余储热差。分别报告事件热能削减、事件电能削减、电功率峰值、恢复额外能量和舒适代价，不能把事件内热量减少叫全天电网削峰。

## 批量与数值实现

CPU参考先用float64。JAX后端在家庭/建筑和独立replicate维度批量化，状态相关反馈使用 `lax.scan` 或等价编译循环沿时间推进。不要为使用GPU而删除温度反馈。

只有整段仿射系数预先已知的回放模式，才可增加 `associative_scan` 优化；它是受条件约束的另一条路径，不是所有控制器的默认实现。GPU计时分开编译、数据传输和稳态执行，并与向量化CPU比较。

## 参考依据

- [BOPTEST 双区水供暖案例](https://ibpsa.github.io/project1-boptest/docs-testcases/twozone_apartment_hydronic/index.html)：参考控制结构和信号，不继承其人员日程和案例参数。
- [Modelica 供回水温度重设组件](https://build.openmodelica.org/Documentation/Buildings.Controls.SetPoints.SupplyReturnTemperatureReset.html)：WCC结构参考。
- [JAX scan](https://docs.jax.dev/en/latest/_autosummary/jax.lax.scan.html) 与 [associative scan](https://docs.jax.dev/en/latest/_autosummary/jax.lax.associative_scan.html)：两种时间推进的不同前提。

Modelica对照是数值/结构交叉检查，不等于真实住宅校准。第一阶段可用解析解和不变量完成主要验收，再选少量工况补参考模型比较。
