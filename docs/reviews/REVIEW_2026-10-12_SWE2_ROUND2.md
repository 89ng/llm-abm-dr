# SWE-2 第二轮离线交付验收

日期：2026-10-12。对象：住宅居民能源闭环离线交付，主项目 a4a8856 / AS1 8213c17。

**结论：needs_fixes。配置修复可关闭，EPW前向运行和真实AS1对象参与温控的链路已验证。当前仍有活动调度、因果时间、故障重试和实验恢复问题，M5暂保留待修复/复验状态。**

本轮可继续使用既有离线组件开展调试。完整AS1活动—能源实验、配对benchmark及重复实验需要先修复下列主要问题。此次检查没有修改实现或项目进度表，也没有触发真实API、GPU或RCP任务。

## 已通过与上一轮问题处置

| 核查内容 | 独立结果 | 处置 |
|---|---|---|
| 全量现有测试 | 429 passed，0 failed，0 skipped，6 warnings，38.37秒 | 确认交付声明 |
| preflight | 17 ok / 0 failed | 通过现有离线自检 |
| survey_synthetic配置 | 72步完成；WCC参数齐全；实际消费嵌套profiles/params | 上轮配置问题#3关闭 |
| EPW配置 | 洛桑8760小时文件驱动24小时/96步；天气随时间变化 | 上轮“EPW未接入前向运行”已解决；时间观测和恢复见下 |
| AS1配置 | 真实EnergyAgent/Memory/blocks，原版agentsV3两人小传进入各自温控dialog；12步完成 | 真实对象温控链路已成立；完整活动源与无事件推进仍需修复 |
| 归档活动配置 | 10户48小时、576步完成 | 回归通过 |
| 其他交付run配置 | llm_mock、synthetic_closed_loop、synthetic均完成 | 7个run配置全部成功，能量平衡违规计数均为0 |
| 文档 | 主要offline/offline-mock及新接线说明已更新 | 上轮主要入口漂移已修复；恢复范围须按本轮结果再同步 |

## 必须先修复的问题

### R2-01 [P1] AS1普通活动依赖舒适触发，活动尚未进入物理输入

位置：`/home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py:770`、`:833`、`:856`、`:939`；`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:571`。

advance只写观测；agent.run仅在舒适/DR due居民的decide中执行。独立反例：两名真实EnergyAgent处于舒适带、无DR和事件，运行3600秒/12步后，两人step_count仍为初始化值−1、没有plan、LLM请求0次，运行标为completed。普通活动规划和活动完成检查由此停滞。

as1_activity目前是观察接口，BehaviorFrame仍由synthetic_constant/归档源驱动。D22中的这一限定没有完成用户要求的“AS1活动与占用进入BehaviorFrame”。固定活动回放应保留为明确的对照模式；在线AS1模式需要单独接通活动、占用与相关负荷映射。

修复与复验：分开活动调度和昂贵温控决策筛选；保证舒适且无DR时仍推进必要活动。验证活动完成/外出/回家进入后续BehaviorFrame，且同一时刻冻结观测、单一时钟和家庭负荷只计一次。

证据：验收目录 `as1_review/results.json` 的 warm_no_event；对应脚本 independent_as1_checks.py。

### R2-02 [P1] 居民日历时间固定，已完成区间时长误用下一段dt

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:561`、`:562`。

calendar_time始终为scenario.calendar_start。独立复跑EPW演示后，elapsed_s=64800时实际应为18:00，观测仍是00:00；问卷策略读取的时段为night，正确时段为evening。这直接影响按早/午/晚/夜定义的DR意愿和行为。

observation_delta_s采用当前即将推进区间的dt_eff，契约要求它表示上一个已完成区间。700秒事件切分的反例：在t=600时，过去经过300秒，观测却声明100秒；在t=700时则相反。M4对重复积分有保护，但短报的时间无法补回。在相同物理轨迹和策略条件下，独立参考只修正输入delta后，累计hazard应为8.5555556e−5，原路径得到6.1111111e−5，少计200秒对应的反应机会。

修复与复验：基于权威elapsed和calendar_timezone产生当前日历时刻；delta从相邻观测/完成区间计算并纳入恢复状态。测试覆盖事件切分、有效期届满、末尾短区间、恢复、跨日和DST边界。

证据：验收目录 temporal_probe.py、temporal_review/temporal-results.json。参考路径只在独立probe中替换输入delta，项目实现未改动。

### R2-03 [P1] 一次性AS1事件调用失败后不再重试，最终仍报告成功

位置：`/home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py:864`；`/home/zhang/llm_abm/src/urban_energy/behavior/llm/policy.py:294`；vendor `.../agentsociety_community/agents/citizens/cityagent/societyagent.py:392`。

独立probe只在t=0发布一次comfort_breach，并令脚本LLM在温控请求时抛TimeoutError，其他请求保持原逻辑。整小时温控仅调用1次；memory仍保留due=True及事件标志，但后续调度只看当前观测的事件，失败没有重新排入due。最后status=completed、first_failure=null。

修复与复验：持久化未完成事件与重试排程，将失败/耗尽重试明确反馈给协调器；默认应按约定暂停或记录显式降级。覆盖“仅一次事件、第一次失败、第二次成功”和持续失败两种用例；校验同一逻辑请求的幂等性。

证据：as1_review/results.json 的 single_event_timeout；模拟故障仅作用于离线温控请求。

### R2-04 [P1] benchmark恢复会静默更换政策

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/cli.py:315`—`:331`。

resume从原始YAML重新构建wiring，忽略benchmark arm的manifest.policy。独立probe按benchmark相同方式从LLM基础配置建立survey arm，运行两步后调用公开resume_offline。恢复返回0/completed；manifest.policy仍为survey_feedback_v0，恢复后的status.policy已成为llm。

修复与复验：每个arm保存完整的有效配置，恢复使用同一arm配置；验证策略类型、版本、画像和随机状态兼容。对所有受支持政策执行中途checkpoint→新实例恢复，比较不中断运行的决定、物理与反馈轨迹。

证据：config_review/probe_config.py、config_review/results.json、benchmark_partial_survey产物。probe使用runner的max_ticks生成有效中途checkpoint，没有手工拼造策略状态。

### R2-05 [P1/P2] 配对切政策会丢共同画像，声明的replicate_id未生效

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/cli.py:205`；`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:283`、`:411`。

benchmark替换整个policy字段。修好的示例将共同画像保存在policy.profiles中；当arm仅声明政策及相同params时，这些画像被丢弃并退回scenario默认值。独立probe中，同一居民的dr_delta_class由1_2变0，adjust_category由sometimes变null，问卷特征来源也随之丢失。算法参数可按实验设计变化；共同画像须独立于政策保存并传递。

另一个probe声明scenario.seed_spec.replicate_id=review-r777，实际survey策略快照仍为r000。仅改变声明的replicate ID无法产生预期独立随机重复。

修复与复验：在构造实验arm之前规范化并冻结共同画像；保留显式参数覆盖规则。统一读取seed_spec的全部必要字段，检查不同replicate有独立流，同一replicate在并发/恢复变化下保持一致。

证据：config_review/results.json 的 nested_profiles、scenario_seed_replicate。

### R2-06 [P2] EPW内容变更能静默混入恢复运行

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/cli.py:35`、`:305`；`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:670`；`/home/zhang/llm_abm/src/urban_energy/simulation/weather.py:143`。

manifest的输入hash只覆盖行为源，checkpoint没有天气身份。独立probe在第一小时结束后，仅修改验收专用合成EPW的下一小时温度10→30°C，YAML不变；公开resume仍返回0/completed，同一运行的trace包含两个不同天气hash。原始洛桑EPW没有被修改。天气保持不变时，full与resume最终温度完全相同（19.84718251219881°C）。

修复与复验：将加载时的完整EPW hash、标准时映射、太阳模式等绑定manifest/checkpoint，恢复拒绝不兼容输入。status应记录实际加载数据身份；避免在结束时重新读已变动文件而覆盖来源。

证据：weather_review/verify_weather.py、weather_review/results.json。

## 同轮应处理的支撑问题

这些问题优先级低于上述实验正确性问题，已保留证据供模块负责人处理。

- **AS1记忆恢复范围尚未达到声明。** 新实例restore后stream nodes恢复1条，Qdrant索引由原1条变为0条；`/home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py:1125`仅恢复deque/counter，未重建索引。现有恢复测试在首次决策前取空快照，固定脚本回复也不依赖记忆，未覆盖该情形。实际stream.search另遇当前qdrant依赖缺少NamedSparseVector的AttributeError。需要完成可检索记忆的恢复和依赖兼容验证，或精确收窄可恢复边界。
- **AS1反馈未完整进入下一次温控提示。** as1_runtime.py的hook（主项目绝对路径同上，725行）未呈现已存memory的具体last_action_outcome/current_applied_control。应验证被拒/限幅/执行成功的信息确实影响下一次请求条件。
- **严格persona仍接受空小传。** on_missing=error且现有ID对应空文本时reset成功，agent使用默认故事。检查非空原文并拒绝静默替换。
- **AS1资源清理缺口。** `/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:710`只关闭policy.client，没有关闭AS1私有loop。两个独立运行返回后线程仍存活；使用finally覆盖正常与异常退出，按资源所有权关闭。
- **太阳有效面积校验。** `/home/zhang/llm_abm/src/urban_energy/simulation/weather.py:185`将0当缺失、允许−4；GHI=100W/m²时负面积产生−400W太阳得热。面积应明确区分缺失与0，并验证有限且非负。对应热参数字段为 `/home/zhang/llm_abm/src/urban_energy/parameters/thermal/models.py:198`。
- **EPW格式/缺测范围。** 合成99.9°C和9999W/m²缺测哨兵会进入物理，hourly minute=60被拒。当前洛桑文件没有这些哨兵值，8760行/8760唯一格点，因此未影响本次演示；应明确支持格式并处理缺测。缺2/29目前明确抛错，符合声明。

AS1反例、空小传、线程与索引统计均在as1_review/results.json；报告不包含真人小传文本。太阳/缺测统计在weather_review/results.json。

## 建议的修复与复验顺序

1. 先修复R2-01至R2-03：活动源、两个时间字段、持久化失败重试。用舒适/不适、无DR/有DR、长活动和故障场景交叉验证。
2. 修复R2-04至R2-06：固定实验arm身份、共同画像、完整seed_spec及天气身份；逐一验证恢复一致性和输入变化拒绝。
3. 补记忆恢复、错误反馈、小传与资源清理边界，更新声明和文档。
4. 合并固定提交，复跑全量、交付配置和本报告独立反例。提交验收矩阵中对应E05/E06/E08、B03/B05/B06/B07、I01/I03的证据及仍未执行项。

live-smoke、GPU规模性能、容器/RCP、外部模型参考工况与约定延期的夏季控制仍列待执行。本轮结论基于已有授权的离线验收范围；这些外部事项未被当作本轮代码失败。

## 固定版本、环境与证据

主项目：`a4a885670de724290c09d6e767d4baf9f8d0922d`。
AS1：`8213c1719b9bc8cf83ee65d80f3f3e0db00de14f`。
开始及证据汇总时主工作树干净；报告随后作为独立文件新增。

宿主入口Windows PowerShell，所有安装环境检查与测试执行均通过WSL Ubuntu Linux；解释器 `/home/zhang/llm_abm/.venv/bin/python`，Python3.12.3。代码由固定提交导出，复用现有Linux依赖，JAX显式CPU。未重新验证干净环境安装。vendor与原始数据通过链接读取；独立反例只修改验收目录内的合成输入。

验收目录：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_a4a8856`。
包含verification.json、pytest.xml、tests.log、preflight.json、cli-results.json、final-checks.json、7个场景的独立输出，以及temporal_review/as1_review/weather_review/config_review反例。

本地WSL Bash复现命令：

```bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-12_a4a8856/source
export PYTHONPATH="$PWD/src"
export URBAN_ENERGY_ROOT="$PWD"
export PYTHONDONTWRITEBYTECODE=1
export JAX_PLATFORMS=cpu
/home/zhang/llm_abm/.venv/bin/python -m pytest tests/ -q -ra -p no:cacheprovider
/home/zhang/llm_abm/.venv/bin/python ../temporal_probe.py
/home/zhang/llm_abm/.venv/bin/python ../as1_review/independent_as1_checks.py
/home/zhang/llm_abm/.venv/bin/python ../weather_review/verify_weather.py
/home/zhang/llm_abm/.venv/bin/python ../config_review/probe_config.py
```

完整CLI命令与退出码见验收目录cli-results.json。独立probe按结果字段暴露差异；脚本退出0表示证据采集完成，并非所有被检机制通过。
