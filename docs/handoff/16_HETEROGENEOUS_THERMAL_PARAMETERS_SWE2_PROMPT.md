# SWE-2 实施交接 v2：异质热参数、供暖设备识别与重复峰段

版本日期：2026-10-19。本版整合并替代2026-10-18的16号交接；旧版已归档。本文件是用户转交SWE-2的完整实施依据，完成离线内部验证后交回Codex独立验收。

交付目标有三项：采用有瑞士数据依据的异质热容；保留住户调查设备证据并修复供暖系统识别；在同一共享DR链路上运行可复现的连续峰段机制对照。继续使用现有1R1C，分别冻结物性、设备和事件计划，使各项变化可以单独核验。

新研究的显式主配置为：

| 维度 | 本轮主配置 | 历史回归入口 |
|---|---|---|
| 热物性 | geak2009，一份matrix一个物性draw | legacy QBuildings热容 |
| 设备依据 | survey_primary_v1；QB设备回退默认disabled；thermal_only_unknown | legacy_qb_first_v1 |
| 有效设备场景 | observed；gas/oil/heat_pump accounting副本仅在明确选择时生成 | 原设备与转换设置 |
| 峰段 | daily_peak_17_22_v1，连续7日每日17–22，最后事件后72h | legacy_single_evening_v1，原18–20单事件 |
| 执行解释 | instantaneous_setpoint_benchmark_v1 | 原共享层数值语义 |

现有入口省略新字段时仍保持历史解释；新研究入口的配置和复现命令须显式列出上述选择。区域总功率目标、需求分配、公平补偿、未来热泵普及率与采纳、价格弹性、寒潮/热浪控制器、真实人工行动模型和问卷意愿再校准，仍属后续任务。本轮17–22属于跨热源机制试验的共同请求窗口。

## 1. 基线与工作目录

权威项目：`/home/zhang/llm_abm`；命令使用本地 WSL Bash。

实施起点为已完成建筑匹配修复的研究分支：

- worktree：`/home/zhang/llm_abm/outputs/building_matching_2026-10-16/implementation`。
- 分支：`codex/building-matching`，2026-10-19复核 HEAD 为 `eecf8e8b3d0a5057a4b0d9d8b6ef66b8f6f27c16`；启动时复核完整提交和工作树状态。
- 其中建筑匹配修复为 `801592d`，冻结 RCP 运行包所用便携接入修复为 `534c7b1`；后续报告提交也保留。
- 主目录 main：`d3377d3cd949f01164fca8371cca38d7ac3a89a7`；vendor：`2cf86dbbe951e56fee6f30625e26af3d492874a1`。

先检查是否已有按16号v1启动的实施分支、worktree和未提交修改。若存在，保留并继续该工作，只增量整合本版；不要重置、丢弃或重复建立实现。若尚未启动，从该研究分支建立独立分支 `codex/heterogeneous-thermal-parameters` 与新 worktree，建议：

`/home/zhang/llm_abm/outputs/heterogeneous_thermal_2026-10-18/implementation`

测试、准备矩阵和内部结果放同一新任务根目录下的独立子目录。保留主目录、旧 worktree、全部旧结果和未提交文件；不合并 main，不重跑建筑地理匹配，不升级共享 `.venv`。实际 import 必须来自新 worktree；源快照和 vendor 固定版本进入运行记录。

先读：

1. `CODEX_START_HERE.md`、用户通用 `AGENTS.md`。
2. `docs/handoff/13_SHARED_DR_INTERFACE_M6.md` 与 `15_PARAMETERIZED_ALPHA_SWE2_PROMPT.md`。
3. `docs/reviews/REVIEW_2026-10-16_BUILDING_MATCHING_REPAIR.md`。
4. 新起点中的 `src/urban_energy/study/{cohort,prepare,experiment,rebranch,portable,analysis}.py` 和现有热参数映射。
5. `/home/zhang/llm_abm/outputs/thermal_parameter_audit_2026-10-17/swiss_research/RESEARCH_NOTES.md`，以及同目录的参数诊断与来源数据。
6. `/home/zhang/llm_abm/outputs/thermal_parameter_audit_2026-10-17/upstream_provenance/{manifest,capacity_reconstruction,raw_parameter_provenance}.json`。
7. `/home/zhang/llm_abm/outputs/heatpump_distribution_2026-10-18/READOUT_ZH.md` 与 `/home/zhang/llm_abm/outputs/thermal_parameter_requirements_2026-10-18/heatpump_equipment_audit.json`。
8. `/home/zhang/llm_abm/outputs/thermal_parameter_requirements_2026-10-18/ARCHITECTURE_REVIEW.md`，作为代码接线检查线索；本版正文决定范围。

部分交接材料位于主目录未跟踪文件或 outputs 中，新 worktree 不会自动包含。只复制本任务必要的规范和小型公开参数表，保留来源原件。

## 2. 已核实的依据与本轮判断

目前住宅单位面积热容几乎一致，来自按用途组合的默认值：独栋类别 II 为 119.4、集合住宅类别 I 为 120.3 Wh/(m²·K)。匹配修复和后端单位换算已核查；用途默认值仍缺少建筑构造差异。

Pongelli 等的瑞士 CECB/GEAK 公开补充材料提供 9 个建造时期、SFH/MFH 两类住宅的构造类别计数。本次已提取 18 个分组，共 46,580 个有效分类记录。该资料适合构造条件先验；它没有识别本项目每个真实地址的构造。

两项独立瑞士研究提供动态参照：Meister 等（2026）使用 1R1C、GEAK 类别抽样，并与 15 栋住宅停热记录比较；Schilt 等（2026）用 5 栋住宅记录估计有效热容。面积定义和辨识误差分别保留。完整出处及页码见研究笔记。

已有解析诊断显示：根据 GEAK 先验分配后，原 21 户的平均热容仍可能接近旧值，但会出现较快响应的尾部。验收依据是来源、物理和配对正确性，不以“室温必须下降更多”或“舒适代价必须出现”为通过条件。

H 暂时沿用修复后 QBuildings 的热损失签名。已核实其上游为 Girardin（2012）年代/用途原型：日内瓦1990–2006年的年度燃气/燃油消耗，经效率、热水和阈温假设构造签名；本项目导出按类别使用系数。该H定义包含传热与换气损失。现代0.83 W/(m²·K)档对应原始2005–2020分组样本数为0，按审计适用条件标记 `h_period_extrapolation`。来源记录应保留这些事实以及原CSV生成版本未绑定的状态；不写成“本户实测/账单标定”。本轮保持H与既有设计供热容量估计，设备识别/载能换算独立修复；不额外添加通风损失。

## 3. 只读输入与公开参数表

继续使用：

| 输入 | 位置或内容 |
|---|---|
| 现有规范输入根目录 | `/home/zhang/llm_abm/data/local` |
| 已修复建筑匹配包 | `/home/zhang/llm_abm/outputs/building_matching_2026-10-16/new_matches`，含 manifest、assignments 与 households 表 |
| GEAK 先验计数表 | `/home/zhang/llm_abm/outputs/thermal_parameter_audit_2026-10-17/swiss_research/Pongelli_2023_construction_priors.csv` |
| 原始公开补充包 | 同目录 `Pongelli_2023_supplement.zip` 和解压后的两份 Excel、9 页构造图表 |
| 逐户审计元数据 | `/home/zhang/llm_abm/outputs/thermal_parameter_audit_2026-10-17/local_parameter_trace.json`；用于复核，不作为新的隐式运行依赖 |

GEAK CSV SHA256：
`8ecaa6f2ade0805c043d629f6536372c2e29c3fcd70f26b0b9598b4419dbb665`

公开补充包 SHA256：
`3dbd98ed6d7a96a5b9cbb94de039f242e8baada37f07fc8c0ec0be7de7f969c3`

CSV 字段为 `building_type, construction_period, n, heavy_n, medium_n, light_n, very_light_n, heavy_p, medium_p, light_p, very_light_p`。以计数为权威重新计算概率，验证非负整数、类别和等于 n、18 个唯一分组及总数；提供的概率列用作一致性检查。Excel 的列顺序随 sheet 变化，后续重新提取必须按类别名读取。

将这份小型公开表和最小来源 manifest 纳入新分支，例如放在 `data/reference/thermal/`；运行不依赖 outputs 中的绝对路径，也不需要整个原始 Excel、PDF 或个人原始资料。

最小来源 manifest 含论文 DOI、公开下载 URL、检索日期、原件与衍生表 hash、提取规则、计数行位置和面积基准。公开来源：

- https://doi.org/10.3390/buildings13010040 ，§2.1.2、§2.2、补充材料。
- https://mdpi-res.com/d_attachment/buildings/buildings-13-00040/article_deploy/buildings-13-00040-s001.zip 。
- https://www.geak.ch/media/221209_webinar-geak_r.6.0.pdf ，slide 29，标准版本换算。
- https://pubdb.bfe.admin.ch/de/publication/download/10636 ，§9.1、p50，SIA 2016 类别参照。

## 4. 热容配置、类别和缺失处理

提供一个 `thermal_recipe` 配置入口，取值 `legacy`、`geak2009`、`geak2016`：

- `legacy` 为旧入口默认值，保持原有 C/H/供热容量和随机行为的数值兼容。
- `geak2009`、`geak2016` 均采用 `geak_mass_class_v1` 计数分布；各自绑定一份版本化标准值表。

新研究与内部主验证显式选择 `geak2009`，复现论文的分类值；`geak2016` 为预先声明的标准版本敏感性选项：

| mass class | `sia380_1_2009_paper`，MJ/(m² ERA·K) | 换为 Wh/(m² ERA·K) | `sia380_1_2016`，Wh/(m² ERA·K) |
|---|---:|---:|---:|
| heavy | 0.5 | 138.888888… | 150 |
| medium | 0.3 | 83.333333… | 80 |
| light | 0.1 | 27.777777… | 30 |
| very_light | 0.05 | 13.888888… | 10 |

标准数值以精确的 J/(m² ERA·K) 保存：2009为 `500000/300000/100000/50000`，2016为 `540000/288000/108000/36000`，顺序为重/中/轻/极轻。Wh值由除以3600展示；禁止先把83.333…舍入为83.33再计算C。避免混用版本或把极轻型误写成0.01 MJ。冻结结果显式记录recipe和`capacity_table_id`；SWE-2 不覆盖现行网页或历史结果；旧入口默认值保持兼容。

映射规则：

1. SIA 用途 I→MFH、II→SFH；始终使用修复后匹配的建筑行和字段。
2. `<1919`→`Before 1919`；1919–2000 的现有十年/时期分组直接对应；2001–2005、2006–2010→2001–2010。
3. `>2010` 使用已发布的 2011–2019 分组，并记录 `latest_period_proxy`。该源标签包含更晚年份的可能性；禁止把它改写为已知 2011–2019 的真实建造年份。
4. 原建造时期与装修时期分别保留。不根据装修年自动减小或增大构造质量。
5. 多用途行，如 I/II：验证 `id_class` 与 `ratio` 的长度、顺序、有限非负值及总和。按 ratio 混合各住宅类型的类别概率，再抽取一个代表性构造类别。记录组成和权重；此处表达该代理建筑中未知住宅类型的先验，没有新增多区域状态。聚合行若只有一个明确时期，将它作为所有组成共同的源时期并记录该事实；若包含多个时期，必须能与用途和权重明确对齐，否则 prepare 失败。禁止取首项或隐式广播多个时期。

6. I/I、II/II 等重复组成可合并同类权重；排序或规范化时保持 ID、用途与权重对齐。缺失权重、负值、NaN、比例和不为 1 应报可定位错误。仅允许浮点舍入容差内的归一化，并记录原始和与容差。
7. 新策略遇到缺失/无法映射时期、非住宅组成或无效面积时，在 prepare 阶段失败并列出家庭/建筑及原因；不悄悄填 120、不借最近年份、不重新挑选样本。显式选择 legacy 策略仍可运行其原有可运行样本。

不增加未经资料支持的类内噪声、收入相关质量分配或“老房更重”的确定性规则。第一版以已有类别分布表达未知构造。

## 5. 面积与参数推导

将以下量分别记录：住户申报面积、源建筑 ERA、源净使用面积、模型实际面积、面积解释策略。当前对照沿用既有面积分配，明确命名为 `existing_area_as_era_proxy_v1`，并注明住户面积被用作 ERA 代理的假设。

同一面积策略下：

```text
C_J_K = c_J_m2ERA_K * modeled_area_m2
H_W_K = source_h_kW_m2ERA_K * modeled_area_m2 * 1000
tau_h = C_J_K / H_W_K / 3600
```

热容模块的隔离验收只替换c，固定H、设计供热容量、设备profile、事件计划、内部/太阳得热、占用和天气。设备模块与事件模块分别按第6、7节独立改变对应profile；提供分阶段before/after表，禁止一次混改后把全部差异归因于C。

本轮不实现自动净面积→ERA 修正。先把源字段和现用假设暴露清楚；如后续另行采用净面积换算，它会涉及 C、H、供热容量和部分得热的统一口径，须成为单独的物理情景。禁止仅为降低热容而局部乘除 1.245，也禁止把不同面积基准的论文数值直接混合。

H 来源记录至少含原字段名、原数值与单位、源文件 hash、用途/时期、来源说明及“逐栋实测未知”状态。对审计已识别的时代外推或默认来源保留质量标记，不将此标记变成隐式修改系数。

## 6. 供暖系统识别与显式设备场景

本节与热容模块独立实施、独立验收。以调查主采暖证据定义现状；研究覆盖保存为另一个显式场景。

### 6.1 现状依据与数据来源

使用原始调查 `/home/zhang/llm_abm/data/local/raw/households/data_survey_for_llm.csv`，通过已验证的 `data/local/derived/entity_crosswalk.csv` 连接 canonical household ID；不得按新 CSV 行号推断 ID、重建另一个 crosswalk 或用预测画像覆盖已观测设备字段。保留 survey、crosswalk、修复后建筑匹配包的来源 hash。

最少读取原始字段 `energy_source_space_heating`、`space_heating_system`、`heat_pumps_has`、`energy_source_hot_water`，以及修复后匹配行的 `qb_source_heating`、`qb_system_heating`、canonical building ID、匹配 status。调查字段先按既有 source_row_index 和交叉核验绑定，再写为独立冻结设备配置；行为 profile 原文件、行为随机流保持。

已核实的代码问题：

- `parameters/thermal/mapping.py::household_params_from_row` 目前以 QBuildings 优先挑选 source/system，而本项目的 QBuildings 建筑是热物性代理。
- 同文件 `carrier_components_from_source` 在 source 缺失/Not determined 时提前返回 unknown，未检查明确的热泵 system；对复合 system 使用字符串包含判断，可能把混合热源统一归为热泵；部分 Geothermal 别名缺失。
- `study/cohort.py::thermal_record` 用 provenance 中是否包含 heat_pump 再决定 COP；设备类型应改为明确字段消费。plain Electricity 的直接电热转换也需要显式依据。
- `study/cohort.py` 的分类计数、候选筛选，以及 `behavior/adapters/data_quality.py` 的 no-heat-generator/缺源检查目前仍可按 QB 拒绝与调查现状相符的家庭。所有新策略入口统一消费同一解析结果，避免统计、prepare 与运行各自判定。
- `study/portable.py::HOUSEHOLD_FIELDS` 与冻结核验目前没有完整的设备证据，须保留所消费最小字段与设备 profile；不把整个原始问卷、姓名、地址、坐标带入便携包。

当前审计报告：`outputs/heatpump_distribution_2026-10-18/READOUT_ZH.md`、`outputs/thermal_parameter_requirements_2026-10-18/heatpump_equipment_audit.json`。其中所有985户、修复匹配有效849户、旧研究更严格的 eligible 口径和原21户分别统计。136个 unresolved 匹配行仍有旧 QB 字段；新策略不得把这些字段作为有效代理补充。

### 6.2 配置入口与解析结果

增加独立设备解析策略，例如 `--equipment-recipe legacy_qb_first_v1|survey_primary_v1`。旧矩阵/旧配置缺字段时使用 legacy_qb_first_v1，保持完整数值重现；新研究入口默认并在命令中明确选择 survey_primary_v1。新增 `proxy_fallback=disabled|annotated_proxy`，新策略默认 disabled。现有 `legacy_compat` 是热参数回退开关，不能复用来表示本设备策略。

每户保存：

- 原始调查主供暖 source/system、拥有热泵回答、热水 source；各字段的规范值与未知原因。
- 修复后的 QB source/system，匹配状态、代理 ID 及其仅作为补充证据的地位。
- 解析结果：space-heating technology、final-energy carrier、heat-pump ambient source（air/ground/unspecified）、conversion status、COP/efficiency 与 assumptions、resolution source、conflicts、质量标记。
- `observed_equipment` 和 `effective_scenario_equipment` 分开；运行基准无覆盖时，两者对应同一已解决结果。

解析状态至少区分 resolved、assumption_resolved、conflict、unknown、composite_unresolved。持有设备 Yes/No/Don't know、主采暖用途、热水用途分别保存。热泵字段不赋予可逆制冷、联网、远控、集中式、WCC、末端 α 或居民权限；这些能力继续由独立显式配置表达。

### 6.3 主供暖识别决策表

先对调查主供暖 source/system 做成对解析；有兼容的用途证据时优先于 QB。预测画像中的设备字段仅保留为对照来源，不进入新观测基准。

| 调查主供暖证据 | 新策略结果 |
|---|---|
| 明确 Heat pumps + Heat pump，或 Heat pumps + 未知 system | electricity + heat_pump；COP 来自已命名工程先验 |
| source 未知，system 明确 Heat pump | electricity + heat_pump，记录 `electric_heatpump_from_system_assumption`；ambient source 未知 |
| Electricity + Heat pump | electricity + heat_pump；记录两字段兼容 |
| Electricity + Electric heating | direct_electric；COP=1 为声明的电热转换假设 |
| Electricity + Boiler | electric_boiler；记录 `electric_boiler_from_survey_pair_assumption`，COP=1；不能把这一规则推广到只有 Electricity 的行 |
| Electricity + 未知/无法解释 system | carrier=electricity，但 conversion_unknown；不静默赋 COP=1 或3 |
| Gas/Oil/Biomass + 兼容 Boiler/Stove，或未知 system | 已知燃料转换，设备类型保留实际可识别粒度；效率沿用明确的工程先验 |
| District heating + compatible/unknown system | district；输入量边界明确为交付热量 |
| source=Gas/Oil，system=Heat pump，或其他明确的主供暖字段相互矛盾 | conflict；列出两条证据，不按行序/HP优先默选，也不由 QB 代理强行消解 |
| Heat pumps + 明确指向另一转换技术的 system | 同上 conflict；维护完整、版本化的兼容表 |
| 主供暖 source/system 均未知，但仅 heat_pumps_has=Yes 或仅 DHW=Heat pumps | 主供暖仍未知；两个回答不自动变成空间供暖热泵 |
| 兼容的主供暖用途证据为 HP，但拥有回答 No/Don't know | 保留主供暖 HP，记录用途与拥有的差异；拥有回答不抹掉具体用途证据 |

新策略默认禁用 QB 设备回退。只有显式选择 `proxy_fallback=annotated_proxy`，且原始调查主供暖 source 与 system 两个字段均为缺失/不知道/未答，才能使用有效修复匹配 QB 的成对 system/source 补充。明确 conflict、明确无供暖设备、已知载能但转换未知（如 Electricity-only）均不能通过此回退消解。所有回退保留 `proxy_equipment_fallback` 标记并单独统计。调查明确 source=Gas、system未知时，以 Gas 为主，代理 Heat pump 只留差异审计。下述 QB 规则用于单独审计及显式 annotated_proxy，不在默认基准启用。

QB 的规则：

1. system 明确全部为 Heat pump（包括 for single/multiple buildings），source 缺失/Not determined 时可按本研究电驱热泵假设解析，记录依据和 unknown ambient source。
2. system 为 Heat pump 且 source 为 Air、Geothermal、Geothermal probe、Geothermal coil 等，统一 carrier=electricity、technology=heat_pump，并保留环境源子类。建立完整类别字典、检查大小写/空白/Unicode 引号/未知值。仅环境源标签不足以确认设备时保留不确定性，不能将 geothermal 当作购入电力源直接默算。
3. 对完全同类重复成分可规范合并；复合来源与复合系统同时保留。存在 HP 与锅炉/燃料的混合且无已知份额时，保持 composite_unresolved。不得通过“包含 heat pump”让全部热需求按 COP 换算。
4. 供暖份额必须是显式给定且校验有限、非负、总和为1的交付热份额；建筑用途 ratio/ERA 占比不自动等于能源份额。多 component 的技术、carrier、效率各自绑定。没有份额时保留整体未知交付热，禁止首项或均分。
5. QB No heat generator 若与明确调查设备冲突，保留 source discrepancy；新策略不因此拒绝这户的设备识别。明确调查 no-heat 状态单列，并从供暖DR请求池排除、保留排除原因。该状态在无DR臂也不得继续使用代理建筑的正供暖能力：若既有后端具备明确的无供热模式，可直接使用；否则对固定选中列表中的该户在prepare报可定位错误，等待显式机制设备覆盖，不自动删户或替换。覆盖后的输出标记为反事实。unknown的thermal-only假设仅用于设备信息不完整者，不能套给明确no-heat。`no_heat_generator`质量筛选须消费新策略解析结果，不能继续按QB标签排除有效调查设备。物性与建筑匹配质量仍由原独立规则判定。

任何冲突处理覆盖均写显式 household/field/value/reason/source 的 override 文件并参与 hash；不增设“自动选最有利设备”的优先规则。调查字段的未知与原始类别审核输出完整频数，不能只覆盖上表中出现的英文词。

### 6.4 未知、转换假设与跨热源机制对照

原有工程假设可复用并明确标识：热泵 constant COP=3、direct/electric-boiler COP=1、燃气效率0.90、燃油0.85、生物质0.80、district交付边界1。这些是研究先验，分别放入配置与设备身份；本轮不引入天气动态COP、容量降额、新热泵选型或投资优化。

当 carrier 已知但转换未知时，可保留该物理仿真的交付热与室温轨迹，将相应最终能源指标标为 unavailable（null + reason），并保存未归属交付热。不能把不可用写成零，也不能使未知转换进入电网功率/节电总量。若实现沿用现有 unknown heat accounting component，必须额外保留 declared carrier 与 conversion_unknown 原因，并将该 component 明确排除在已知最终能源与区域目标中。

新机制研究默认并在配置中显式记录 `thermal_only_unknown`：保留原选中户数，未解决设备继续运行交付热机制，最终能源不可用指标使用null与原因，并输出已知能源覆盖率。另提供opt-in `strict_final_energy`，对选中列表中的未解冲突/转换拒绝prepare并列清单。两者都不能自动删户、换户或替换成direct electric。原unknown热量等值通道可以保留为诊断，但须排除于known final-energy totals。需要指定载能目标的实验只能把可换算者纳入目标池，并明确报告纳入/未纳入的分母。

为用户已认可的跨热源机制对照提供最小显式覆盖，例如 `equipment_scenario=observed|gas_accounting|oil_accounting|heat_pump_accounting` 或同等声明文件。非observed覆盖始终保留 observed_equipment，只改 effective_scenario_equipment 与明确的conversion参数，标记 `counterfactual_accounting_only`。相同C/H/P、WCC、末端α、初始状态、活动、天气、行为与DR请求下，三个覆盖的供热、室温、住户动作应一致；只最终能源分量不同。

特别核查代码是否根据设备类别偷偷重设能力：转换切换不得触发设计容量、散热器 UA/flow、heating curve、冷却能力、手动/远程权限改变。热源不同导致的物理差异留给后续明确的性能情景。

未来50%热泵面积覆盖、按收入/产权采样扩散、天气退化、政策目标和优化分配仍在后续情景讨论中；本轮不自动随机分配热泵，也不把研究覆盖写回真实观测。

### 6.5 冻结、便携与统计

保存 `equipment_profile.json` 与稳定内容 hash；identity 覆盖策略版本、实际有效转换参数、原观测/代理解析链、override、源hash、canonical household/building映射。绝对路径仅作定位，不进入可迁移内容身份；不能把未知解析在每次加载时重新执行得到不同设备。

设备身份贯穿 prepare/config/task/analysis/rebranch/portable/checkpoint 元数据；与 thermal_profile 和 control scenario 分开表达，聚合键同时包含物性、设备、控制及事件计划身份。跨设备情景、转换参数、解析策略的预热复用第一版直接拒绝，简化一致性规则。与热物性、控制场景、事件日历身份联合核验checkpoint，不允许同时改配置hash后绕过旧预热来源核验。原始行为profile字节及hash保持，equipment profile独立冻结。新增17–22时机制情景继续使用现有冻结行为特征及其随机语义；本任务不校准参加概率或重抽原始住户偏好。

便携包只附选中户的已冻结设备信息和来源最小证据。没有原始问卷的迁移环境仍能复跑；篡改实际carrier/COP、来源hash、源字段规范结果、household映射或scenario override须被检测。保留现有 building assignment、C/H/P 校验；设备变更只开放有hash授权的对应字段，不放宽其他字段。

审计所有985户的raw/resolved交叉表，再单独列修复物性有效849户、实验实际选中户、unknown/conflict与最终能源可用户。上述数是2026-10-18输入快照校验参照；不同来源版本须解释差异，不以凑足数字作为解析规则。报表同时区分设备拥有、空间供暖HP、热水HP、QB含HP标签、有效运行HP。旧矩阵加载按legacy解释，禁止用新解析反向改写历史数值。

### 6.6 最小验收与交付补充

- 用原始只读行经crosswalk核实248：Heat pumps/Heat pump，ownsYes，正确HP。
- 917：Electricity/Electric heating，ownsYes，QB Oil；新基准为direct electric，所有拥有/DHW证据保留。不能因拥有Yes变HP，也不能继续被QB Oil覆盖。
- 947：Electricity/Boiler，ownsNo；按明确命名的electric-boiler inference假设解析，记录COP1依据。
- 增加合成/去标识fixtures：system=HP但source缺失；Geothermal别名；Electricity-only转换未知；Gas+HP显式conflict；ownership-only/DHW-only；混合HP/燃料缺份额；复合份额与标签长度不符、NaN、负数及和不为1；有效survey设备与QB No heat generator冲突；明确survey no-heat在两臂均无默认正供热或被prepare拒绝；unresolved建筑匹配残留QB值。
- 相同家庭三个 accounting-only 热源在α=0、0.25下的CPU短配对证明室温、供热和动作逐步一致；验证各载能换算、unknown不混入最终电量、event/recovery/full周期积分。
- 主需求热容小试保留；设备小试可复用同一短运行。新策略原21户prepare以thermal_only_unknown为明确默认并列出设备未知与冲突，最终能源覆盖率可核验；可用有解释的override另做情景。默认QB回退关闭，显式annotated_proxy仅双字段未知生效的正反例齐全，不能隐式删改21户。
- 新旧策略legacy数值兼容；device hash边界、跨身份checkpoint拒绝、便携迁移和污染反例测试；全量测试实际通过数进入交付。
- 给出新解析逐户私有审计CSV/JSON、完整类别表与转换决策、source manifest、工程假设、统计口径、典型行before/after、可复现本地WSL Bash命令。大表只留本地任务outputs；源代码测试采用小型匿名fixtures。
## 7. 连续峰段与多事件指标

研究层编译日历并使用既有dr_events列表；执行、仲裁与恢复沿用13号接口。

### 7.1 要交付的研究能力

增加一个连续每日 17:00–22:00 的峰段机制试验。它用于比较同一住户在不同热源、末端反馈能力和建筑物性下，响应重复调温请求的热量交付、室温、舒适与操作过程。燃气、燃油和热泵采用同一时间窗口，以固定要求进行机制比较；输出标明 `cross_carrier_mechanism`。实际区域电力、燃气或热网调度规则另行建模。

这一轮先实现相同调温请求，继续保留个人参加、拒绝、幅度限制、舒适回调和退出机制。区域 kW 上限、目标分配、按目标继续募集、补偿或价格响应、未来热泵扩散、极端天气控制器均留在后续需求。提前通知和居民预安排也留待明确行为接口，本轮 offer 仍在事件开始时由共享层发布。

### 7.2 两个具名配方及精确时间

| 配方 | 事件计划 | 评估区间 |
|---|---|---|
| `legacy_single_evening_v1` | 原第一日 18:00–20:00 单事件，保留原事件 ID、时钟与抽样身份 | 原 72 小时，结束后 52 小时恢复 |
| `daily_peak_17_22_v1` | 连续 7 个本地日期每日 17:00–22:00，包括周末 | 第一天 00:00 至最后事件结束后精确 72 小时 |

新的默认日历沿用现有冬季锚点：`2025-01-15T00:00:00+01:00`，`Europe/Zurich`。七次事件发生于 1 月 15–21 日，最后一次结束于 1 月 21 日 22:00，评估结束于 1 月 24 日 22:00。因此评估长度为 **238 小时，即 9 天 22 小时**；不要通过取整为 10 天隐含增加恢复期。

正式配方使用 14 天预热、预热决策步长 900 秒、评估决策步长 300 秒、物理子步长 60 秒。预热没有 DR，两臂从同一份完整预热 checkpoint 分叉。提供独立预热配置或复用现有 rebranch 流程均可；无需为了取得预热状态先完成一遍多余的 900 秒全评估。

默认每次请求的 `offered_delta_K=2.0`、`direction=heating`；居民实际确认幅度仍由原冻结画像和共享层约束。延长窗口时保持现有幅度规则，便于辨认时长和重复请求的作用。不得在改时段时悄悄调整意愿映射、舒适带、α、物性或初始状态。

计划输入至少应支持：配方 ID、本地开始日期、IANA 时区、本地开始/结束时刻、连续活动日数、最后事件后的恢复秒数、幅度和方向。第一版支持同日窗口并明确拒绝结束时刻不晚于开始时刻；不必扩展通用 cron 或跨午夜排程。计划与现有 `evaluation_days` 同时提供且矛盾时须报错。

### 7.3 日历编译与冻结

- 编译器输出现有契约可消费的事件列表，以及独立的研究时间表。每个 occurrence 有稳定唯一的 `event_id`；可使用配方 ID、日期和本地时刻构成。ID 不含 α、热源、arm 或输出目录，以保留跨场景共同随机数。
- 时间表逐项记录本地起止、UTC 起止、UTC offset、相对模拟起点的 `start_s/end_s`、事件序号、配方 ID 和计划 hash。运行只读取冻结展开结果；重复运行与便携迁移不重新根据主机时区展开。
- 使用 `zoneinfo` 逐个本地日期构造时间再转换到时间轴。测试跨夏令时后每日 17:00 仍是本地 17:00，不能机械累加 86400 秒。对不存在或含混的本地时刻明确报错，或提供经过测试且写入 manifest 的显式选项；静默猜测不可接受。
- 首个 offer 出现在评估首日 17:00，预热期间不发布事件。所有结束边界、恢复边界均处于 runner 实际积分边界。现有 runner 已按事件边界分割积分，继续复用。
- 单日活动按已有方式平铺，明确记录 replay 来源和重复方式；活动覆盖天数按实际总时长上取整，允许最后一天只运行至 22:00。天气按原 EPW 时间映射连续推进，冻结已有日历/标准时语义。
- `no_dr` 配置不含真实事件；与 DR 臂使用完全相同的物性、画像、活动、天气、设备和观察窗口。分析中的“对应峰段”只是匹配窗口，不得生成 no-DR 参加记录。
- 计划、展开事件、时间窗、源参数及 hash 贯穿 prepare、matrix/task、便携包、rebranch、结果与分析。不同计划不能写到同一个 task/output 身份下。第一版对跨设备、跨日历或跨物性profile的预热复用直接拒绝；所有复用还须通过实际有效参数、状态/config/hash、行为和输入检查。无需开发更积极的跨计划预热缓存。

### 7.4 连续事件的行为与恢复语义

共享 DRSessionManager 已按 `(person_id,event_id)` 管理不同事件，接受时冻结当时实际目标，事件结束时按控制所有权恢复。每天直接沿用前一天结束后的热状态、目标、居民舒适状态和 RNG；不重置到 20°C，不清除居民接管，也不把当日状态换回 no-DR 轨迹。

每次事件有独立的 `event_id|accept` 和 `event_id|delta` RNG 流，同一事件只抽一次；不因重试、checkpoint、20:00 经过问卷时段边界而重复抽取。原 `dr_reconsider_on_period_change=False` 在本配方显式冻结。17:00 属于问卷 16:00–20:00 类别，用事件开始所属类别作为本次邀约的代理；记录这一映射，以及5小时计划超过原类别结束时间的研究假设。调查持续时间题尚未用于事件限制；此次接受仅表示模型按照该假设确认事件，不能标成问卷已验证的完整5小时自愿授权。不得把问卷类别改写为“17–22的实测接受概率”。若配置允许迟到发布，须使用冻结的事件开始类别并保留实际发布/决定时间，而不是按迟到时钟偷偷换参加率。

参加率和舒适回调沿用当前研究设置。原始回答与预测画像的进一步融合另行处理；本轮不得掩盖画像版本。参加/拒绝、零幅度、执行成功、执行拒绝、撤回和恢复分别记录。

特别验证前一天居民接管后，下一事件以当前共享目标为基线；若连续相对下调造成目标逐日变化，完整记录并分析。前一日的迟到恢复或 checkpoint 重试不能覆盖新一日已经获得控制的请求。实际共享层问题须提供最小复现并按公共层归属交接；研究脚本不得自行执行、强行恢复或以私有 target 写入掩盖问题。

现有“协议同意后由共享层即时执行本地设定点”的辅助执行假设本轮保留，冻结为 `execution_assumption=instantaneous_setpoint_benchmark_v1`。机械阀的真实到场动作、远程权限、通知提前量和动作耗时尚需单独的行为/权限设计。热泵标记不赋予网络控制能力；结果同时记录实施时是否有人在家、普通动作和 DR companion 的来源，避免将协议操作数直接写成实测劳动分钟。

### 7.5 多事件指标：时间分区与事件账本

新增事件级表，主键包含 task/scenario、物性抽样、行为重复、household/person 和 event ID。至少保留：发布、接受、拒绝、零幅度、实际 apply、withdraw、执行失败、每次 restore 尝试及最终状态、接受时基线/确认目标、实际生效目标、时间戳、起止室温、占用、热量及舒适积分。无变化/拒绝家庭也应保留完整分母。

物理统计使用以下互不重叠分区：

1. 首事件前：评估开始至第一次开始；
2. 每次 event 的 `[start,end)`；
3. 相邻事件之间：本次结束至下次开始；
4. 最后恢复：最后事件结束至其后 72 小时。

同时输出全评估以及全部 event 的区间并集。能量和暴露可以按不重叠区间相加；平均温度按时间加权，峰值与最低温度取相应极值。不要把每次事件后72小时互相覆盖的“恢复窗”相加，也不要把一次全程指标重复挂到每个事件后再次累计。相邻事件间变化属于连续路径的配对结果，不能自动归因成上一事件的独立因果贡献。两臂仅在首事件之前要求轨迹完全相同；后续事件开始时的温度与设定差是累积结果，须保留，不能通过重置来消除。

七日默认配方的评估分区长度应为：首次前17小时、7个事件合计35小时、6个事件间隔合计114小时、最后恢复72小时，总计238小时。各分区能量与舒适积分之和应与全评估直接积分相符。

输出至少覆盖：

- 逐户逐事件的事件期削减、平均及最低温度、occupied cold/hot degree-hours、个人温度边界外持续时间；同时给出绝对值与 DR−noDR 差值。
- 每个事件开始/结束、下一事件开始及全评估结束的配对室温差和 `C×ΔT` 储热差；最后恢复仍未收敛时保留未恢复量。
- 首次接受到实际执行的落差、普通调节/反向修正/恢复动作的时刻与次数，以及同一家庭连续日的变化。
- 热量 `kWh_th`、燃气/燃油/电力等输入量分列。禁止把燃气、燃油热量换名为“电力削峰”；COP/效率、供热能力及载能分配来自冻结系统配置。
- 对当前热源仅参与输入能耗换算的实现，同一供热轨迹改变载能核算后温度/动作应相同。新增热源物理性能模型需另立明确需求，不能在此轮自动添加出力曲线。
- 展示家庭分布、执行家庭、少数不利案例、日间差异。α=0、0.25作为机制分析重点；α=1及ideal是参照。样本均值只作为补充。

17–22选时的地区参照为Romande Energie工作日高峰规则（2025年报： https://www.romande-energie.ch/espace-presse/communiques-de-presse/resultats-annuels-2025-du-groupe-romande-energie ）。本配方明确使用连续7日含周末作机制对照，不将该运营商规则写成洛桑所有热源的现行制度。

现有单事件读取器/报告仍能读旧矩阵。新报告的时段、时长、分母、恢复窗口来自冻结 matrix；不再依赖“一个事件”“52小时”等写死文案。主网页不在本轮直接切换；交付独立输出及英文报告样例供验收。

### 7.6 源码落点与最小实现范围

- `study/cohort.py`：`build_run_config()`/`study_windows()`目前是单事件、整日评估。将新配方日历展开作为研究辅助模块，避免把通用周期调度放进共享 manager。
- `study/prepare.py`：当前直接硬编码 `winter-evening-001`、18–20和2K；改为调用唯一计划编译器，legacy仍保持旧身份。
- `study/experiment.py`：继续验证两臂只在 DR event 列表上不同，复用一个无DR预热状态；扩展观察窗口而不更改时间推进机制。
- `study/metrics.py`：已有任意命名连续窗口的精确积分和 action event ID，优先复用这些能力；仅对不连续并集增加有验算的聚合。
- `study/analysis.py`及英文 report writer：当前固定枚举 `evaluation/pre_event/event/recovery`。按明确版本读取多事件结构，旧版兼容分支保留。
- `study/rebranch.py`/`portable.py`：保留计划与事件身份、相对输入路径及冻结时间信息，避免重新展开、覆盖或合并配方。
- `behavior/survey_feedback/policy.py`、共享层以回归验证为主；若冻结事件开始时段需要小幅接口补充，先解释数据流并为旧路径保留默认行为。公共 DR 执行恢复层不另写实现。

### 7.7 必要验收与本轮计算预算

1. 旧单事件配方：事件 ID、时间、RNG、温度/动作/指标与基线保持一致；新结果使用新目录。
2. 日历测试：精确7事件/238小时、完整覆盖、重复ID/重叠/越界/冲突参数拒绝、午夜锚点与跨DST本地时间正确；预热零offer。
3. 真实共享层多事件集成：至少覆盖前日接受后恢复、拒绝后次日再邀约、零幅度、事件中撤回、居民接管后恢复superseded、迟到请求、前日恢复失败或pending与新事件控制冲突。确认恢复只改变当前拥有权允许的状态。
4. 连续运行与checkpoint恢复：分别在事件内部和两次事件之间中断，逐步比较状态、RNG、参加、执行及恢复账本；不允许重抽、重复执行或跨日重置。
5. 指标核验：全评估=不重叠分区之和；并集无重复积分；各事件独立分母、无DR对应窗口无真实offer；同一物性/同一请求下仅改变载能核算时热轨迹不变。
6. 小试：2户×1行为重复×2个连续日，至少覆盖α=0/0.25及一个参照控制，运行真实DR/noDR配对并生成事件表与英文报告；小试缩短预热/恢复必须清晰标记，不替代正式配方证据。另用轻量物理fixture验证完整7日计划及72h最终恢复。
7. 冻结原21户×10行为重复×α=0/0.25/1与ideal的正式矩阵、可携包及复现命令，核验而不自动提交正式RCP任务。记录小试耗时、steps与存储规模，用于随后决定完整批次成本。

交付包括计划schema/例子、源代码与回归、独立目录中的小试证据、事件账本、窗口核算表和正式矩阵。与热容/系统识别改动分开报告开关及来源，使验收能够分别固定其中任一因素。

## 8. 稳定抽样、冻结文件与联合研究身份

第一版每份 matrix 只冻结一份物性实现，配置 `physical_seed` 与 `thermal_draw_id`。不同物性 draw 使用独立的新输出根目录和 matrix；内层沿用 `replicate_id` 表示冻结居民画像和行为随机流，不在该循环重抽 C。无需为多层实验重构矩阵调度器。

抽样键由抽样算法版本、physical seed、thermal draw id 和修复后 canonical building ID 构成。`geak2009`与`geak2016`必须使用相同的类别抽样，标准版本仅改变该类别对应的C值；recipe/table ID、α、行为重复、CSV路径或文件hash不进入抽样键。计数来源hash进入溯源和物性身份，不能因CSV行序变化而重抽所有建筑。沿用现有建筑 ID 规范；组合 EGID 作为一个已选代理保留，不能拆成独立热区。保存原始 ID 和规范 ID 的映射；若规范化顺序，所有相关组成和权重同步规范化。

- 同一建筑、同一物性 draw 在 α=0/0.25/1、ideal、DR/no-DR、所有行为重复、子集和批次之间得到相同构造类别与单位面积热容。
- 同一建筑分配到多个家庭时共享构造抽样；各家庭仍保持现有独立热状态和面积缩放。无需启用共享热源或改变家庭样本数。
- 同一 canonical building ID 在不同家庭行中必须具有一致的来源时期、用途、权重及相关物性元数据；发现冲突时列出全部涉及记录并拒绝准备，禁止依赖首个读入的家庭行选择分布。
- 不同建筑分别抽取；改变家庭枚举顺序、任务并发数、输出目录或请求子集不改变已存在建筑的结果。
- 使用稳定摘要或显式固定的 RNG 算法，不能依赖 Python `hash()` 或一个随遍历顺序前进的全局随机流。一个简单实现是规范化抽样键的SHA256取固定53位，除以2^53得到[0,1)均匀值，再按 `heavy, medium, light, very_light` 的固定顺序做逆CDF，选择首个累计概率严格大于u的类别；记录确切算法与边界规则。
- 行为 profile 文件与事件/hazard RNG 语义保持。物性生成不消费行为随机数，不把构造字段写进冻结 persona 从而改变行为 hash。
- 保存实际类别、概率、抽样值/算法版本，便携运行直接消费冻结结果；重载和 resume 不重新抽样。

每份 matrix 保存一个 `thermal_profile.json`，并计算内容绑定的 `thermal_profile_sha256`。必要字段包括：schema/recipe/策略/table ID、公共表 hash、seed/draw、canonical building ID、来源匹配 hash、时期/类型映射与质量标记、类别概率和选中类别、c 与单位、逐户 C/H/P、面积基准及源字段。身份以规范化的冻结参数和来源内容hash计算，不依赖机器绝对路径；便携重定位可变的定位字段与身份有效负载分开。无效或被改动的冻结物性不得被静默重建覆盖。

将物性身份贯穿 prepare→config→experiment→paired CSV→analysis→rebranch→portable：

1. 旧矩阵保持可读且遵循 legacy 语义，旧运行命令保持数值兼容。
2. matrix、逐任务、结果行、summary、portable、rebranch 和 warmup/checkpoint 身份带 `thermal_profile_sha256`，覆盖实际冻结参数，区分 draw、标准版本和面积策略。
3. `scenario_id` 继续表示设备控制；结果带 `thermal_recipe`、`thermal_draw_id` 和 `thermal_profile_sha256`。跨矩阵分析应按该物性身份明确分组；防止不同 draw 或不同 C 表被静默汇聚。
4. 同一物性与控制情景的两臂从同一完整预热状态分叉。跨 α、C、H、面积或冻结输入的 checkpoint 复用必须拒绝。当前后端 checkpoint 主要保存状态；研究层须在进入 runner 前，将预热来源的实际有效 C/H/P、控制器配置和物性 hash 与评价配置逐项比对，不能只信 run_id 或一份重新计算过的配置 hash。验收须包含“修改C后同时更新评价配置hash，但仍指向旧预热”的反例；该反例应被拒绝。
5. 保留原 `replicate_id`，指标主键至少能够唯一识别 household、thermal profile/draw、control scenario、behavior replicate、arm/window。
6. 分析先按物性 draw 分组；若提供跨 draw 汇总，显式标出物性不确定性，保留所有逐户原始结果与绝对指标。

便携导出继续复用现有 `study/portable.py`：附带小型计数表/manifest、选中建筑的冻结实现及必要匹配审计；引用改为 bundle 相对路径，逐项校验。源文件 hash 与冻结/导出文件 hash 分别记录。搬移 bundle、移除原始本地输入后仍可独立运行，且物性身份不变。

当前 `portable.py` 约88–102行会从原始建筑字段重新计算并核验 C/H/P。新接线应接受由已校验 `thermal_profile_sha256` 绑定的 C-only 覆盖，继续对 H 和 P 执行原始字段校验。保留原来源 C 供溯源；便携导出的运行 C 必须来自冻结覆盖。新增回归分别篡改覆盖 C、源 H、源 P、冻结 hash、建筑 ID，确认每种冲突被拒绝；正常 C 覆盖能迁移、重跑和 rebranch。不要直接删除旧核验或全面放宽参数比较。


### 8.1 三类冻结profile的联合约束

- 分别保存 `thermal_profile_sha256`、`equipment_profile_sha256`、`schedule_profile_sha256`，加上原控制场景、行为画像/seed、活动/天气和源码绑定。任务及结果科学主键必须区分这些维度；具体ID字段名可沿用现有结构，但不允许同名覆盖或混合汇总。
- 新研究每份matrix固定一组物性、设备和日历实现。设备反事实和不同物性draw使用各自新输出根目录；无需建设通用多维实验调度平台。CLI可接受具名研究YAML/JSON配置，最终命令与manifest展示全部解析后的选择。
- 同一paired run的no-DR与DR臂共享三个研究profile及全部物理/行为输入，只有实际发布的事件列表不同。no-DR保留计划hash作为匹配窗口定义，但不注入真实offer或参加记录。
- 事件ID依日历occurrence生成，排除arm、α、设备反事实与物性draw等比较维度；行为重复仍通过原seed语义区别随机数。日期/时刻变化会改变对应occurrence身份。
- 预热/config/checkpoint/rebranch检查应核对实际生效C/H/P、控制参数、载能/转换、三个profile和输入身份。检查旧预热时必须检查其源配置，而非只检查当前调用者重新计算的hash。
- portable同时验证原建筑匹配、C-only覆盖、设备解析/显式覆盖、日历展开及来源hash。其规则应区分允许的已声明字段覆盖与意外变化；禁止删除旧校验来使新场景通过。
- legacy矩阵没有新增profile字段时，走明确的历史兼容路径；禁止借缺字段把新配方降级成legacy或改写旧结果。

## 9. 物理诊断与小样本运行

先完成无需居民、无需DR的1R1C诊断，再按模块递进验收。所有输出写新目录，报告区分解析诊断与实际闭环运行。

### 9.1 逐户解析诊断

对 legacy、四个标准构造类别和选定随机 draw，输出原 21 户的 C、H、tau，以及停热后 1/2/4/6/12 小时室温。固定初温 20°C、室外 5°C、零供热/零得热作为统一诊断：

```text
T(t) = T_out + (T0 - T_out) * exp(-t / tau)
```

另用非零恒定净热输入核对平衡点 `T_out + Q/H`；通过真实物理后端运行，比较解析解、能量积分与储热变化，明确容差和离散子步。只要当前后端采用同一 1R1C，便可做 CPU/JAX 一致性检查，无需新增高阶模型。

输出逐户和类别条件分布、低/高分位、tau<24/48h 的概率或数量；保留绝对温度和原始表，不只给均值。不得将这些零得热完全停热工况写成预测的 DR 效果。

### 9.2 C-only隔离验收与组合小试

内部 smoke 建议选 4 户 `747 202 284 248`，覆盖早期/新期、SFH/MFH、I/II 混合与原低反馈恢复案例：准备2个独立输出根目录，每个含1个物性 draw×1个行为重复，重点运行 α=0 和 0.25 的 DR/no-DR 配对。另在其中一个物性 draw 覆盖 α=1 与 ideal，确认旧四情景链路兼容；fixed/hysteresis 使用既有测试覆盖即可。

这组C-only隔离验收固定 `equipment-recipe=legacy_qb_first_v1`、`schedule-recipe=legacy_single_evening_v1`，只比较热容策略。保持原试验条件：B=2.5 K、offset=1.25 K、T_ref=20°C、14 天预热、72 小时评价、评价第一天18–20点既有事件、52小时恢复、原画像/活动/天气与舒适设置。延续已有900秒预热/300秒评价入口；物理子步60秒。

检查：两臂事件前相同、物性与 profile 一致、事件意愿与实际动作分开计数、完整热量与舒适积分、居民接管后既有恢复语义。按家庭展示事件降温、恢复时间、累计热量和舒适暴露；不要求 α 效应单调或结果出现非零舒适代价。

原21户固定顺序：

```text
446,668,389,684,917,345,691,284,251,947,753,785,788,23,473,721,248,361,747,202,407
```

设备解析验收固定物性与legacy单事件；重复峰段验收固定物性和已解析设备。新组合小试按第6、7节执行，可复用同一组小型任务覆盖多个验收项，避免重复跑相同数值路径。

为上述原21户提供 `geak2009 + survey_primary_v1 + thermal_only_unknown + proxy_fallback=disabled + observed + daily_peak_17_22_v1` 的1个物性draw×10行为重复×4控制情景prepare-only矩阵，共40个paired任务。7事件带来的更多行数另行推导，不沿用旧3360行。其余显式设备副本和标准敏感性提供命令示例，不自动展开所有组合。完整批次、上传及RCP作业由Codex验收后决定；SWE-2只运行本文件指定的有限内部小试。

## 10. 必须通过的验收项目

| 编号 | 实质检查 |
|---|---|
| T1 | 公开计数表来源/hash、类别计数与概率、18个分组、极轻类、单位和两个数值版本正确 |
| T2 | I/II、年代分箱、>2010标记、混合比例对齐、未知/缺失/非法值的确定处理；无静默兜底 |
| T3 | 固定seed/draw重现；计数表行序、家庭重排/子集/并发不影响物性；同建筑共享类别；2009/2016抽到同一类别而C按版本变化；新draw改变抽样键；行为随机流完全不受影响 |
| T4 | legacy旧配置与旧数值轨迹一致；C-only隔离路径只改变C，H/P/设备/日历/得热/行为profile逐项保持 |
| T5 | 解析停热和恒定热输入、能量守恒、CPU/JAX多户多步误差，覆盖轻/中/重/极轻四类与非整数参数 |
| T6 | 新物性进入实际运行参数；同情景两臂配对；不同C/标准/draw/面积身份的warmup与checkpoint复用拒绝 |
| T7 | 不同物性draw不会被结果聚合吞并；旧矩阵加载、rebranch与全部窗口/恢复指标保持 |
| T8 | 便携包在新位置重跑并重载；本地原输入不可用时仍使用同一冻结实现；篡改参数/来源hash被检测 |
| T9 | 非空输出防覆盖、失败attempt保留；真实共享DR接线与原居民接管语义保持 |
| E1 | 第6节设备成对解析、用途/拥有分离、QB回退、冲突、混合份额、no-heat和unknown分类；所有原始类别有审计去向 |
| E2 | 三个accounting-only热源副本热轨迹/动作一致，最终能源按显式转换变化；未知数据为不可用而非零 |
| D1 | 第7节7事件/238h与时区边界、跨日状态/恢复所有权/RNG/checkpoint、日历迁移与多事件窗口加和 |
| I1 | 第8.1节联合身份检查，含重算当前hash仍指向旧状态的反例；新旧reader与独立报告字段完整 |
| T10 | 完成适用全量离线测试，报告实际命令与通过/失败/跳过；不得沿用历史787项作为本轮结果 |

概率测试验证映射与固定抽样数值；分布频率校验如使用较大固定键集合，应设事先确定的合理误差，避免随机不稳定测试。不得用“不同draw必定不同类别”作单建筑断言，因为离散抽样可以重复。

## 11. 实施边界、工作顺序与交回

建议依次提交三组可审查变更：A热容与物性身份；B设备解析、显式载能覆盖和未知能源统计；C循环日历、多事件指标与离线报告兼容。每组均保留隔离验收。不要把新需求用于重做已经通过的建筑地理匹配。

允许修改热参数/设备规范化、study准备和冻结、结果身份、便携导出、研究日历、指标和必要离线分析报告脚本及测试。公共DRSessionManager、仲裁、runner、恢复机制继续复用；发现新公共问题保存最小复现并明确交接，无须在研究层新增执行或恢复器。必要的小幅接口补充须保留旧路径并列出数据流与回归依据。

本轮不实现高阶/多区域模型、水力网络、真实人工行动/到场耗时、参与意愿再校准、舒适带改动、新热泵性能曲线或容量降额、50%未来采纳分配、区域kW上限/目标调度、公平补偿、价格弹性、寒潮/热浪控制器或LLM调用。当前主网页及历史输出不覆盖；可适配现有分析/报告脚本，在新输出目录生成多事件英文样例，不新增复杂前端或直接推广新结果。RCP登录、上传和提交由Codex另行操作。

交付：

1. 独立提交/分支/worktree、准确基线与vendor、实际import路径、变更摘要和真实测试命令/结果。
2. 版本化GEAK计数与标准表；设备完整类别与决策表；日历配置与冻结展开schema；三个profile来源manifest和identity说明。
3. 原21户解析诊断CSV/JSON；全985调查设备审计与有效匹配/实际选择分母；四户热容隔离小试、设备对照与两日重复峰段小试；完整七日轻量fixture的真实证据及资源成本。
4. event ledger、不重叠分区核验、完整周期及储热差；逐户和逐日分布、α=0/.25的代表过程与不利案例；实际成功/拒绝/未知覆盖分开。
5. 可携小试包及移动目录、原输入不可用后的复跑证据；原21户新组合配方prepare-only矩阵与预期任务/窗口数量。
6. 简短结果报告、独立英文报告样例、`SWE2_HETEROGENEOUS_THERMAL_HANDOFF.md`，状态 `ready_for_codex_review`，明确未完成项和所使用的实验假设。

提供实际可复制的本地WSL Bash命令：全量测试、完整legacy回归、C-only解析/闭环、设备识别审计、accounting-only对照、两日重复峰段小试、原21户新组合prepare-only及portable迁移复跑。可以通过具名研究配置文件减少CLI参数数量；所有新命令必须显式记录热容、设备解析/未知策略/代理回退/设备场景、日历、面积策略、物性seed/draw和行为重复数。命令参数与实际实现一致，不能只交伪代码。

现有全量离线测试形式如下，工作目录替换为本轮实际worktree：

```bash
cd /home/zhang/llm_abm/outputs/heterogeneous_thermal_2026-10-18/implementation
JAX_PLATFORMS=cpu PYTHONPATH=src:tests/controls \
  /home/zhang/llm_abm/.venv/bin/python -m pytest tests -q
```

用户转交时可直接指定：按本16号v2完成上述三组实现和离线内部验证，保留旧结果，交回Codex复核后再决定正式运行。无需另行实现讨论中的区域调度或未来普及方案。
