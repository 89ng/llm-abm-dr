# 16号v2独立验收：物理与共享恢复已验证，设备和研究统计仍需修正

日期：2026-10-20。结论：**needs_fixes**。本版暂不进入正式21户×10次批量运行或RCP提交。

本次核对三组实现提交和真实交付，在固定工作树复跑全量测试，并另写独立的决策表、热容、连续DR、迁移和身份反例。现有805项测试全部通过；独立要求测试暴露了实现与16号v2之间的具体偏差。影响研究结论最直接的是设备分类、能源换算和多事件统计。共享DR执行/恢复在本次跨日、居民接管及checkpoint测试中工作正常。

## 1. 三个重点的结论

| 重点 | 已确认的正确部分 | 当前影响与处理 |
|---|---|---|
| 热容抽样 | 18格公开计数和两套标准值正确；两个标准共用类别抽样；原21户的C进入真实后端，H/P保持；独立1R1C积分通过 | 17户无法对齐的多时期被自动等权混合；同建筑元数据冲突可因户序改变C。原21户未触发这两种输入错误，扩样前必须修正 |
| 设备识别与核算 | crosswalk、主供暖与DHW/拥有信息分离；248为HP、917为直接电热；accounting切换保持热轨迹 | 电锅炉误判、原始矛盾被旧mapper掩盖、未知能耗当最终能源；legacy准备路径也改变转换效率。当前能源比较不可推广 |
| 连续DR | 7事件、238小时、最后72小时正确；真实共享恢复与跨日状态连续；中断续跑一致 | 账本可将False计为执行；摘要仍读旧event/recovery，漏掉新峰段；英文writer实际失败。正式日期和预热步长也需按要求重冻 |

连续恢复的独立例子：第一日目标20→18，居民接管到19后，旧事件恢复为superseded；第二日接受时基线为19，调到17，结束后恢复19。α=0、0.25及ideal均通过。α=0在事件内和事件间的断点续跑与完整运行逐步一致。另复跑真实4户survey七日事件，最终checkpoint与交付完全一致；两个切点续跑的状态、RNG、决定、反馈和session也一致。

这些证据支持保留现有共享DRSessionManager。修复应集中在研究层及其数据接入，不另建DR执行器。

## 2. 修复清单与实际影响

### R1 / P1：设备决策顺序和技术判断错误

`study/equipment.py:78,165,213,220`。

- Electricity＋Boiler应为具名电锅炉假设/COP1，实际conflict：全985户中17户，含原21户947。
- Gas/Oil＋Heat pump的11户，以及Heat pumps＋Electric heating的8户，实际被归为电热泵；原始字段的技术矛盾应保留为conflict。这19户不在原21户内。
- Electricity＋未知system的27户被默认COP1，缺conversion_unknown处理。

先独立规范source与system，再判断技术兼容，最后生成载能；旧mapper不能先覆盖原始证据。详见equipment/EQUIPMENT_REVIEW.md及13个独立fixture。

### R2 / P1：legacy准备入口发生能源换算回归

`equipment.py:137–151`、`cohort.py:562–568`、`prepare.py:150`。

原21户中16户的新legacy设备profile与原thermal_record转换不同：燃油效率0.85、燃气0.90、生物质0.80变成1；947的COP1变成3。同一供热量下，相应燃料输入分别少15%、10%、20%，947电耗少约66.7%。已冻结旧矩阵可读与重新准备旧配方兼容是两个验收项。两者都必须通过。

### R3 / P1：未知最终能源与有效设备分组错误

`metrics.py:78–81,169–171,210`、`analysis.py:626`。

原21户当前5户未解决：345、446、753、788、947。独立1小时指标fixture中，1 kWh_th未知交付热被记为1 kWh最终能源、0 kWh电量。需保留交付热，最终输入量用null＋原因、known总量及覆盖率；补strict_final_energy入口。该数值来自明确标注的fixture，交付4户smoke未含unknown家庭。

analysis继续按旧QB-first cohort标签分组，原21户有11户与冻结实际设备不符，例如23实际Gas却分到Oil，917实际电热却分到Oil。分组应消费当前task的effective equipment，同时保留observed字段。

### R4 / P1–P2：热容输入规则改变及同建筑冲突未校验

`thermal_recipes.py:193–229,350–367`、`prepare.py:34–65`。

- 17/849户多时期无法对齐时，被改成等权年代混合，违反16v2§4.5的拒绝要求；标志不能代替明确的概率依据。
- 同canonical ID两种不同年代未被拒绝。合成反例固定seed=1时，户序翻转使同户C由24 MJ/K变40 MJ/K，增66.7%。当前61个重复真实ID无此冲突，原21户未发生此变化。
- 空组成槽被删除后继续匹配，合法零份额反被拒绝。

保留要求的公开CSV、来源manifest、ERA口径策略和H外推标记；当前嵌入数值正确，但来源交付不完整。

### R5 / P1：多事件指标和英文reader尚未完成

`experiment.py:_event_ledger`、`analysis.py:summarize`、`scripts/write_alpha_report.py`，精确行号见DR_REVIEW.md。

CSV executed字段是字符串，直接做truthy判定会把“False”计作执行；合成恢复失败fixture稳定复现错误计数。真实smoke没有该类失败动作，因此原计数恰未暴露这个分支。

新window为event_1…event_7及post_recovery，摘要仍取旧event/recovery，得到n=0；英文writer实际抛KeyError: 'mean'。补齐事件并集、逐事件完整分母、基线/目标/时刻/占用和恢复尝试字段；能量与舒适分区逐臂核验，不把两臂误差相加后相互抵消。

### R6 / P1–P2：联合身份与迁移链路仍有缺口

`experiment.py:94–179,288–322`、`portable.py:209,328–331`、`rebranch.py`。

实际校验函数接受：保持schedule却改变calendar_start、修改task指标窗口、从非legacy任务删除thermal hash、删除config中的选中家庭。另用独立成功运行的checkpoint，将17–22换成16–22并重冻schedule后，run_pair真实完成且warmup_steps=0，违反本轮拒绝跨计划复用要求；本反例物理预热输入恰同，问题在冻结身份规则。

独立portable迁移复跑成功，104行指标与原输出逐字段相同。但portable→rebranch→再次export报frozen profile/config mismatch。需跑通完整链路，而非分别宣称各模块通过。

原SWE2成功smoke的warmup_config目前记hh23 C=180 MJ/K，源评价配置为90 MJ/K；其rebranch包导出因旧hash拒绝。保留现状证据，在新目录重建干净正例，所有篡改测试使用独立副本。

### R7 / P2：正式配置与必要小试缺项

40任务的日期实际为Jan13，需求为Jan15；预热直接使用300秒，需求为900秒预热/300秒评价。重冻正确日期、步长和238小时观察窗口，保留当前矩阵。实现时区/DST边界和冲突输入拒绝；补齐低α的C-only双draw和连续事件小试。现有真实交付主要为ideal，不能替代这些小试。

QB回退、复合热源份额、no-heat筛选等边界问题由equipment报告逐项列明，纳入同轮修复。真实938虽有有效调查设备仍被QB No heat generator提前排除。

## 3. 已执行的验证与证据边界

- 全量回归：805 passed，6 warnings，75.10s，实际worktree导入。
- 热容独立要求测试：2 passed / 4 failed；21户×五种C×停热和固定输入，每种720子步，最大温差8.85e-13°C。
- 设备独立决策表：3 passed / 10 failed；全985、有效匹配849、原21户分别审计。
- 三种控制的两日真实共享runner、两处checkpoint；真实4户七日survey重跑与两处checkpoint续跑，均通过已测时序/状态一致性。
- 迁移后真实配对104行逐字段相同；accounting既有两臂各3808行物理/舒适一致，61条DR动作一致。
- 英文writer已实际触发错误；绘图入口另因当前venv缺matplotlib中止，属于环境缺项，本次未安装或升级共享环境。
- 没有运行正式40任务批次，没有调用LLM、上传RCP、改主网页或修改实现源码。

## 4. 固定版本、证据和交回

待验工作树：`/home/zhang/llm_abm/outputs/heterogeneous_thermal_2026-10-18/implementation`，HEAD `9c7f521`，前两组提交`dfe4dc6`/`00a5c89`，基线`eecf8e8`。主目录`5b01e1f`的D46/STATUS是内部完成声明；本次独立验收结论为needs_fixes。vendor固定`2cf86dbbe951e56fee6f30625e26af3d492874a1`。

证据根目录：`/home/zhang/llm_abm/outputs/heterogeneous_thermal_acceptance_2026-10-20/`。

- `thermal/THERMAL_REVIEW.md`：热容来源、真实影响、独立物理与反例。
- `equipment/EQUIPMENT_REVIEW.md`：设备决策、legacy、unknown、有效分组。
- `dr/DR_REVIEW.md`：连续恢复、checkpoint、指标账本与reader。
- `root/ROOT_REVIEW.md`：全量测试、联合身份、portable/rebranch和证据一致性。

各分报告附源码位置、脚本、JSON/日志和本地WSL Bash命令。修复执行书见`docs/handoff/17_HETEROGENEOUS_THERMAL_V2_REPAIR_SWE2_PROMPT.md`。按问题修复并重建新证据后，再复验低α配对与正式矩阵；本轮不以额外扩样或运行RCP代替修复。