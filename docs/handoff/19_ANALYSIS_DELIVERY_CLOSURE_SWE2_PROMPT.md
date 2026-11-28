# SWE-2分析与交付收尾：18号独立复验残留

日期：2026-10-21。从现有`codex/heterogeneous-thermal-parameters`、HEAD `3c8437a`继续，启动时核对后续修改。固定vendor 2cf86db，保留旧结果与全部Codex验收证据。

先读：
`/home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-21_HANDOFF18.md`
以及新证据根`/home/zhang/llm_abm/outputs/handoff18_independent_2026-10-21/attempt_01/`的四份分报告。

本轮主计算、主要设备口径、低α恢复、完整重分支迁移、40任务正式矩阵已经独立通过。不要改热模型或重写DR共享层。范围仍为16v2/17/18已指定能力；按下面剩余项完成收尾。

## 1. 统一全部分析消费者的nullable契约（优先P1）

analysis.py中的between_household/between_replicate_mean_delta、aggregate_series及电力绘图仍numeric(None)→0。新实跑known差−15.331891被均分成−7.665946；已知2kW＋未知null的图件最小例得到1kW。

复用统一nullable提取/聚合规则，明确每个统计的有效分母和覆盖。已知非电家庭0保留，未知不贡献数值或零填充。核对主分布、层级均值、方差/重复分布、功率曲线、图表和HTML的全部路径，不只主表。真实23＋345及HP-accounting对照仍分别应1/2、2/2已知。

把最小反例和真实输出链的回归纳入代码库。数值汇总与图件生成后按独立手算检查。

## 2. 修正真实英文交付的剩余文字与身份

- warmup步长读task/实际运行；900/300/60必须一致。
- 代表例说明读实际选择规则及α，去掉写死α1。
- 所有位置统一N次×单次时长、并集时长、恢复尾，methods不再写单次10/35h事件。
- 提供对应新matrix和本轮配方的真实复现命令；去掉错误的旧run_alpha_study入口。
- event_union保留所有成员共同的物性/设备/日历/场景身份，成员身份不一致则明确失败；保留不可用理由。
- presence=None保持None，缺字段不默认在家；apply/restore时刻占用仍读真实对应观测。

保留本轮已正确的全程主图、低α实际选例、缺关键分布时抑制headline、24项CΔT端点。生成后实际查看完整HTML和图，不覆盖当前主网页。

## 3. 收尾已声明的设备边界

复合可用性由所有正份额组件共同判定，不能由最大份额/第一槽决定。Gas/Other与Other/Gas、.5/.5应给一致的不可结算状态和strict拒绝；其他份额与顺序同理。未知等值可保留诊断，不能进入已知最终能源。

具名counterfactual_heat_pump_retrofit的override应贯穿公开prepare的audit/eligible/选户/配置，使用合成noheat样例跑通正式准备入口。observed noheat保持安全拒绝；不授予新增远程权限，不改变其他家庭默认控制。

## 4. 来源与可携交付

复合H的外推标记按有效面积份额和原始年代/H来源分量判定，不能只看加权总H是否等于0.00083。补六户94/109/194/658/807/946，保持C/H/P数值和抽样不变；原21已有标记保持。

将公开Pongelli_2023_construction_priors.csv与GEAK_PRIORS_MANIFEST.json真正复制到portable包并纳入相对路径hash，验证首次export和bundle再次export均存在且来源一致。本次实际包无这两文件，交付报告不能再据未执行的设计宣称完成。

## 5. 验证与交回

使用新的输出根及attempt，所有trace目录非空即拒绝。复用旧脚本只能复制后审阅并重定向OUT，禁止再写任何旧审查文件。清单排除自身；保存本轮新证据内容hash。

有限验证即可：
- 已知＋未知的低α两日真实配对及HP-accounting，对照热轨迹不变；
- 上述nullable统计、图、真实英文方法与数据一致；
- 复合顺序不变性及公开noheat retrofit准备；
- 六户H来源标记与C/H/P不变；
- 公开文件随两次portable迁移可验证；
- 适用全量离线回归与本轮新反例。

原21×10×4的正确配方已确定。若源码改变，重新冻结新source身份并只prepare；不探索新样本或新参数。本轮继续不运行正式40任务、RCP或LLM。

交付精简关闭表、提交、实际命令与结果、新完整英文样例及读图核验、正确矩阵和可携包。明确每一条实际执行证据，不把模块级通过替代最终读数/报告检查。完成后ready_for_codex_review。