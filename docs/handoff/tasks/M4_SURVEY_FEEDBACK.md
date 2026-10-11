# M4 问卷参数化舒适与设定点反馈

实现 `survey_feedback_v0`，使热物理模块无需等待真实LLM或同事的完整活动生成器，即可获得会随室温变化的居民决策。阅读项目背景、公共接口、问卷策略规格和回放测试。

## 所有权

负责 `src/urban_energy/behavior/survey_feedback/`、`src/urban_energy/parameters/behavior/`、`tests/behavior/survey_feedback/` 和命名行为配置。M3负责原数据ID及字段标准化，M2负责舒适测量与物理，M5负责resolver和协调。不得复制热模型、改写M3的活动轨迹或自行实现另一套公共接口。

## 实现顺序

1. 用虚构问卷trait和明确T_pref/comfort带，实现确定性阈值策略作为调试参考。
2. 实现持久trait、按事件DR接受、累计hazard的舒适响应、反应延迟和cooldown。
3. 接入M3归档字段或未来统一ID字段，保留trait_source和未知值规则。
4. 与archived_trace组合：回放活动/占用/电器负荷，在线产生设定点与DR控制。
5. 验证与LLM fixture相同的observe/decide/apply/feedback语义。

原始comfort等级没有冷热方向或温度数值。不得直接把不舒服换成一个固定温度偏移。温度偏好与带宽由显式先验配置，类别到响应率的转换作为可更换情景假设。

`heating_system_set_point_change_time` 的原题语义未确认，不直接当反应延迟。Complete control等回答不授予建筑中央设备权限。DR意愿和日常舒适调节独立。

## 交互要求

政策输出request_local_setpoint、hold、DR接受/拒绝/退出等动作。实际执行、限幅、容量不足、无权限均由共享resolver/backend反馈。两态/比例设备反馈与人的调目标反馈是不同层，两者同时存在。

问卷策略默认只改变控制，不修改回放活动。未来同事生成器接入时提供替换/复用开关，禁止两份反馈策略同时叠加控制。

## 验收

完成问卷策略规格中的全部测试和验收矩阵B01至B07。用同一活动天气分别配置不同偏好/意愿，输出决策、实际执行、室温、舒适和能耗的因果trace。

交付字段映射表、先验及敏感性配置、状态和RNG恢复、固定种子的离线闭环示例。功能验收与真实行为校准分开：模型能够按假设反馈，不代表已拟合真实响应率。
