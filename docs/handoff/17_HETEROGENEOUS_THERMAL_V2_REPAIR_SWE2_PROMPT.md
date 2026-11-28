# SWE-2修复任务：16号v2独立验收R1–R7

日期：2026-10-20。请在已交付实现上修复并重新离线验证，交回Codex独立复验。

## 起点与权威要求

工作树：`/home/zhang/llm_abm/outputs/heterogeneous_thermal_2026-10-18/implementation`。
分支：`codex/heterogeneous-thermal-parameters`，待修HEAD `9c7f521`，基线`eecf8e8`，vendor固定`2cf86db`。先核对当前状态，保留任何后续提交及未提交修改。

先完整阅读：

1. `/home/zhang/llm_abm/docs/handoff/16_HETEROGENEOUS_THERMAL_PARAMETERS_SWE2_PROMPT.md`，2026-10-19 v2。
2. `/home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-20_HETEROGENEOUS_THERMAL_V2.md`。
3. `/home/zhang/llm_abm/outputs/heterogeneous_thermal_acceptance_2026-10-20/`下thermal、equipment、dr、root四份分报告及相关独立反例。

本次结论needs_fixes。全量805项通过已由Codex复跑；独立热容/设备要求测试另有14项失败。请针对机制与实际数据修正，不仅修测试期望。16号v2决定科学范围，本文件把独立发现组织成执行顺序。

新内部结果写`/home/zhang/llm_abm/outputs/heterogeneous_thermal_2026-10-18/v2_repair_validation/attempt_01/`；若已存在则选择新attempt。保留原v2_validation及Codex全部证据。不要修改已有成功目录中的config/checkpoint来构造负例。

## R1 设备证据与决策表（优先P1）

先分别规范source/system/技术，再判断兼容，最后生成carrier；旧mapper不能先把Gas/Oil+HP改为electricity后再检查。

必要回归：
- Gas/Oil+Heat pump、Heat pumps+Electric heating必须保留技术冲突。
- Electricity+Boiler按electric_boiler具名假设COP1。
- Electricity+未知system保留电力载能证据，但conversion_unknown；不猜COP1。
- 248为HP；917为direct electric；947电锅炉；ownership-only、DHW-only不能改变主供暖。
- QB opt-in只适用于两个原始调查主供暖字段均未知、有效匹配且来源可用。明确系统、冲突、noheat或conversion_unknown不能绕道回退。
- 按16v2支持ambient别名和HP系统；复合热源只有显式交付热份额时解析，验证标签/份额对齐、有限非负及总和；无份额保留未解决，禁止全部算HP或均分。
- audit、候选筛选、prepare和build_run_config消费同一新解析结果。修复真实938被旧QB noheat误排除；明确survey noheat按16v2处理两臂物理或prepare失败，显式反事实覆盖单列。

独立重算985/849/21审计，给旧新分类迁移表与每类原始词汇处理去向。当前19户矛盾误判、17户电锅炉误判、27户conversion unknown应有清晰去向。

## R2 恢复legacy准备数值兼容（P1）

新prepare总生成equipment_profile，legacy profile覆盖掉thermal_record已经修正的效率/COP。原21户16户发生漂移，详见独立JSON。

让省略新字段的旧CLI与eecf8e8原prepare产生一致的实际设备转换、C/H/P、权限、行为、日历。分别验证“读取旧矩阵”和“新代码重新准备旧配方”。固定真实家庭覆盖油.85、气.90、生物质.80、直接电热COP1及HP COP3，用实际配置构建和闭环能耗确认，不只单测resolver。

不要为了legacy去改变survey_primary的规范决策；两条显式策略分别验收。

## R3 未知最终能源与设备分组（P1）

实现16v2的thermal_only_unknown与strict_final_energy：保留相同样本的供热/温度/舒适结果；未知转换对应最终能源null+具体原因；known totals附覆盖率。unknown热量等值是诊断通道，不能加入已知最终能源。区分已知非电家庭的0电量和输入未知家庭的不可用值。

analysis、分组图及报告消费task冻结effective equipment；同时保留observed，避免当前11/21户旧QB标签错分。counterfactual也按有效场景分组。

补真实含未知家庭的小试、严格模式prepare拒绝及新旧reader兼容。加入独立1小时指标fixture，验证总量、分母、null序列化及report传播。

## R4 热容输入、同建筑一致性与来源（P1/P2）

- 多时期无法与用途/份额对齐时，按16v2拒绝选中歧义记录并给原因。删除未经批准的等权年代混合。原21户不受此限制，勿为了凑全849而改先验。
- 同canonical建筑先验证所有来源组成一致，再抽一次；冲突列出家庭/来源并失败。覆盖户序、子集和并发；修复24→40MJ的独立反例。
- 验证原始数组槽位，空槽不能删除后对齐；按非负规则允许零份额，正确处理总和。
- 保存公开18格CSV、标准表、来源manifest，冻结ERA面积策略、来源hash和H外推标记等要求字段；保持当前已验证正确的数值及两个标准共同类别抽样。
- 完成低α的C-only双draw隔离小试，保持H/P/设备/日历/行为不变；不以必须产生明显降温作为通过条件。

## R5 多事件账本、指标与英文样例（P1）

- CSV布尔字段显式解析；失败/False不得计为执行，协议accepted与物理executed分开。
- 事件账本按户/人/event保留完整分母、确认基线、目标、实际apply、withdraw、每次restore尝试/状态、时刻和占用。不得只输出若干动作列表或结尾session标签。
- 从冻结schedule动态读取event_i/gap_i/post_recovery/day_i，增加全部事件并集。逐臂核对热量、输入能源和舒适积分的分区加和；温度均值按时间、极值按相应极值聚合。
- 给每事件边界、下次事件开始及期末的温差与储热差；保留未恢复量及censored。两臂只在首事件前要求一致。
- 修复analysis旧event/recovery空组及English writer的KeyError 'mean'。交付独立英文样例，清楚呈现逐户/逐日分布、α0/.25代表过程和不利案例。当前主网页不覆盖。

Codex已独立验证共享层三种控制的跨日接管/恢复与两处checkpoint，真实4户survey七日续跑也一致。保持这些机制；新增失败恢复、零幅度、重试/迟到/新事件所有权的研究回归，不重写共享DR层。

## R6 联合身份、预热和portable（P1/P2）

- 明确区分legacy与新schema；新任务缺任一必要profile/hash必须失败。
- 同时验证实际config与task的人群覆盖、日历/时区、warmup/evaluation边界、统计windows和冻结schedule，不只比较horizon/events。
- 在源预热上绑定三profile和实际输入身份。本轮按16v2拒绝跨日历/设备/物性profile复用，包括当前已真实复现的17–22→16–22复用。
- 保留现有C/H/P源配置检查及便携路径规范化，确保去除路径拼写时仍验证内容和来源。
- 修复rebranch后profile复制与task引用，以及portable profile/config校验。必须实际跑通：native小试→rebranch→export→移动→离线复跑；portable小试→rebranch→再次export→移动复跑。
- 原成功smoke的warmup_config现与源C不一致，原rebranch hash已失效。保留该证据，在新目录生成干净正例；所有篡改副本在单独负例目录生成。

## R7 配方、验证范围及交付（P2）

正式prepare-only矩阵恢复：原21户，geak2009/survey_primary/observed，QB fallback disabled、thermal_only_unknown；一个物性draw×10行为重复×α0/.25/1/ideal。Jan15–21每天17–22，Jan24 22结束，238小时；14日预热900秒，评价300秒，物理60秒。提供直接获取预热checkpoint的途径，避免为重分支先白跑一遍完整评价。

按16v2测试本地日历、DST不存在/含混时刻、冲突参数和窗口；配置输入不能静默取整或忽略冲突。日历时间变化时event身份按约定变化。

完成有限低α小试与实际英文样例、全部独立失败反例及适用全量离线回归。绘图环境可用独立环境/现有工具解决；勿升级共享venv，准确记录环境与实际导入。

交回：
1. 分组提交、干净状态、实际import路径及固定vendor；
2. R1–R7逐项修复表，引用源码、测试、真实数据影响和遗留项；
3. 新985/849/21审计、正确正式矩阵、有限小试、portable完整迁移证据、英文样例；
4. 实际可复制的WSL Bash命令、资源成本和真实测试结果；
5. 新交接报告，状态ready_for_codex_review。

用户协调转交后由Codex复验。正式40任务、RCP上传/提交、LLM、区域目标分配、未来热泵采纳及舒适模型调整仍在本轮之外；无需合并main或覆盖现有网页。