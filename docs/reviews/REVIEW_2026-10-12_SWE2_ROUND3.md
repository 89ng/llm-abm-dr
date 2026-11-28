# SWE-2 第三轮离线交付复验

日期：2026-10-12。固定主项目 f509a3c，AS1 8213c17。

**结论：needs_fixes。上一轮多数机制问题可以关闭；AS1活动随机状态与完整恢复、benchmark有效配置还有可复现遗漏。** 当前交付已具备正常离线运行能力，可以继续调试。正式重复实验和依赖中途恢复的政策对照应先完成下列修复。

## 独立复验确认的进展

本轮通过Windows PowerShell调用WSL Ubuntu，在固定代码快照上使用项目Linux解释器执行；未安装依赖、修改实现、访问付费模型或启动GPU/RCP任务。

- 全量套件：**453 passed，0 failed，0 skipped，6 warnings，40.60秒**。
- 8个交付run配置全部完成：AS1活动源12步、AS1 mock12步、EPW96步、问卷72步、归档48小时576步、LLM mock24步、synthetic_closed_loop72步、synthetic12步。各运行能量平衡违规计数均为0。
- preflight：17 ok / 0 failed。

| 上轮事项 | 本轮独立证据 | 处置 |
|---|---|---|
| R2-01 无舒适事件时活动停滞、活动未入帧 | 舒适无事件运行2小时/24步，两名EnergyAgent各推进24次，0次舒适调用；cook/sleep及声明负荷进入generated_realtime帧 | 两项功能修复关闭；新增随机恢复问题见R3-01 |
| R2-02 日历与已完成delta错误 | delta为[0,300,300,100,300]，hazard=8.5555556e−5，与独立参考一致；18:00观测正确落在evening | 原反例关闭；无offset输入边界见R3-05 |
| R2-03 一次失败事件不重试、误报成功 | 900秒backoff跨3tick，恢复后仍同request_id，成功后无重复；一次失败后仅一次accepted；持续失败degraded，halt停止；普通活动故障也记录失败 | 核心反例关闭；配置/初始化清理遗漏见R3-06/07 |
| R2-04 benchmark恢复切政策 | 原静默切换已被阻止 | 恢复交付尚未完全关闭：异政策arm现在被自身配置冲突拒绝，见R3-02 |
| R2-05 共同画像与replicate | 同params下普通run/benchmark traits相同；review-r777正确进入两侧问卷策略快照 | 问卷与建臂接线修复关闭；AS1内部RNG另见R3-01 |
| R2-06 天气身份 | 不变输入full/resume温度完全相同；同路径EPW变更后正式resume拒绝，原checkpoint/step trace字节不变 | 关闭 |
| 记忆索引与检索 | 非空plan/stream快照恢复后，虚构sentinel检索成功且返回文本一致 | 该记忆检索反例关闭；不据此扩大为完整活动续跑等价 |
| 太阳口径与缺测 | 0→0W，4m²×100W/m²→400W；缺失/负/NaN/Inf拒绝；必需天气缺测哨兵抛错 | 关闭当前反例 |
| 生命周期 | runner拥有的policy在正常、循环内异常和halt后关闭 | 初始化阶段尚有遗漏，见R3-07 |

## 剩余问题与复验要求

### R3-01 [P1] AS1活动随机数未绑定声明种子，非空恢复发生行为与负荷分歧

位置：`/home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py:859`的reset没有消费seed_spec，`:1798`之后的snapshot/restore未保存活动RNG。
真实活动fallback使用进程级random.randint，位置：`/home/zhang/llm_abm/vendor/agentsociety_v1/packages/agentsociety-community/agentsociety_community/agents/citizens/cityagent/societyagent.py:749`、`:763`。

独立probe固定scenario配置、声明种子与确定性LLM，仅改变新进程可能具有的ambient Python RNG状态：两次完整运行在t=600出现cook/160W与sleep/70W的差异。第6步保存已有plan及13/9条stream记忆的checkpoint，再以新policy恢复，t=3300时h002完整运行是cook/160W，恢复运行是sleep/70W。两侧均标为completed。理想恒温使末温都为20°C，行为及电负荷轨迹已发生变化。

这次记忆索引恢复已验证正确；剩余问题是活动执行随机状态及其与声明seed_spec的绑定。

修复：使用按replicate/entity/purpose隔离的随机流，覆盖AS1活动路径实际使用的随机源，并纳入checkpoint。避免多个居民/并发任务共享可被完成顺序改变的进程级RNG。复验相同声明种子跨新进程、不同replicate，以及非空中途恢复的活动、占用、负荷、决定、物理和反馈轨迹。

证据：验收目录as1_activity_review/independent_as1_activity.py、results.json、summary.json。probe显式改变ambient random用于模拟进程重启；项目seed配置始终保持一致。

### R3-02 [P2] 异政策benchmark arm的冻结配置声明冲突，无法恢复

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/cli.py:238`附近构造arm_cfg时保留基础scenario；恢复重新执行load_wiring的一致性校验。

独立调用真实benchmark入口，使用LLM基础配置建立LLM和survey两臂，仅令底层runner在两步后正常保存partial checkpoint。LLM臂resume返回0；survey臂返回2，错误为closed_loop.policy=survey_feedback_v0与scenario.resident_policy=llm冲突。原先的静默切换已经消除，异政策分支仍无法继续运行。

修复：为每个arm构造自身一致的有效scenario和wiring，使冻结文件可独立通过load_wiring。复验同一benchmark的每个异政策arm中途恢复，并与对应不中断运行比较；不能仅验证与基础配置同种政策的arm。

证据：验收目录identity_probe.py、identity_review/results.json中的heterogeneous_arms。

### R3-03 [P2] 冻结配置改变目录，未保存相对输入路径语义

位置同R3-02的effective_config.yaml写入；运行使用原cfg.parent，恢复则使用arm目录。

独立用相对persona路径personas.json运行LLM benchmark：首次两步成功；恢复在arm目录寻找personas.json而失败，返回1。原文件实际位于基础配置目录。当前交付的@root路径可用，文档允许的配置相对路径存在这一缺口。

修复：冻结时规范化所有输入路径，或保存并一致使用原始基准目录。覆盖persona、轨迹、天气等配置相对输入，连同manifest/hash核查恢复位置一致。

证据：identity_review/results.json中的relative_input；仅使用虚构persona fixture。

### R3-04 [P2] 事件切分后的BehaviorFrame.tick_id倒退，与观测/物理结果不一致

位置：`/home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py:1734`采用elapsed_s//dt_s。常量source和归档adapter也存在同类算法，应统一修复。

700秒边界下，t=600/dt=100的帧号为6，观测和StepResult为2；t=700/dt=300的帧号退回2，观测和StepResult已为3。本轮elapsed、delta与数值积分仍正确；消息身份、跨trace对齐和依赖tick的去重/回放会出错。

修复：tick由协调器分配，或由有明确状态与恢复协议的source序号生成，不能从当前dt反推。验证每个source在事件切分、末尾短区间和恢复后，与Observation/Decision/StepResult保持同一tick身份。

证据：as1_activity_review/summary.json中的tick_ids；root还在常量source上独立复现，见frame-clock-check.json。

### R3-05 [P2] 无offset的夏季起点被两个组件按不同时间解释

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:491`；`/home/zhang/llm_abm/src/urban_energy/simulation/weather.py:99`。

输入calendar_start=2025-07-15T12:00:00、calendar_timezone=Europe/Zurich时，runner按夏令时+02解释，EPW provider按固定标准时+01解释。实际观测12点应对应标准时11点，天气却读取12点；合成小时温度实际12°C，正确为11°C。

带明确offset的当前交付配置以及春秋DST探针均正常。统一生成一个aware起始时刻供全部组件使用，或入口明确拒绝无offset日期；复验冬夏、春秋换时与恢复。

证据：weather_review/results.json。

### R3-06 [P2] comfort.max_attempts配置被忽略

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:253`至ComfortPolicyConfig构造结束，未传max_attempts。

probe配置2次，实际仍使用默认3次并调用三次。持久重试和默认耗尽机制已通过；配置覆盖尚未生效。

修复：接通并验证该参数，增加经正式配置加载的非默认值测试，并明确数值范围及失败策略。

证据：retry_review/results.json中的effective_max_attempts与comfort_calls。

### R3-07 [P2] 初始化失败仍遗留AS1线程

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:419`创建policy、`:436` reset；try/finally从`:553`开始。

缺少一名居民的小传时reset正确抛AS1PersonaError，runner拥有的as1-agent-loop仍存活。正常与循环内故障的关闭已通过。探针最后主动清理，threads_remaining=[]。

修复：让资源所有权与finally覆盖政策创建后的reset、bind、天气初始化和恢复验证等全部失败路径。复验连续正常/失败调用后线程与服务无增长。

证据：retry_review/results.json中的reset_error_cleanup。

## 本轮可接受范围与下一步

可接受本轮已经实测的前向功能：问卷和AS1正常离线闭环、恒定及带明确offset的EPW天气、独立活动推进与活动负荷接线、持久失败重试、共同画像传递、问卷replicate接线、天气身份守卫，以及非空记忆索引恢复。

总体M5保留needs_fixes：先修R3-01的AS1随机状态与R3-02/03的benchmark恢复，再统一消息tick和剩余配置边界。保留已通过功能，无需重写物理与行为模块。下一轮在固定提交上复跑这些反例、453项基线和交付配置，按问题编号提交关闭证据。

live-smoke、GPU规模、RCP/容器、外部参考工况及约定延期夏季控制仍为未执行范围；本轮没有以外部资源事项阻塞已授权的离线开发。

## 环境、版本与复现证据

主项目：f509a3c1b71ee9fab2f942062538378eb17430a7；AS1：8213c1719b9bc8cf83ee65d80f3f3e0db00de14f。开始及最终证据汇总时工作树干净，随后新增本验收报告。

解释器：/home/zhang/llm_abm/.venv/bin/python，WSL Linux/Python3.12.3。固定源码导出后复用现有依赖，JAX显式CPU；未验证全新环境安装。原始数据保持只读，所有反例修改均在独立验收目录。

验收目录：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_f509a3c`。

- verification.json、final-checks.json：版本、环境、工作树和测试计数。
- pytest.xml、tests.log：453项回归结果。
- cli-results.json、preflight.json：完整命令与8个run配置结果。
- temporal_review：上轮时间反例通过证据；frame-clock-check.json：帧tick不一致证据。
- identity_review：benchmark身份、相对路径、共同画像和seed证据。
- as1_activity_review：活动推进、帧、非空记忆、RNG与恢复反例。
- retry_review：重试、幂等、故障上报及资源清理。
- weather_review：天气恢复、太阳/缺测、DST及naive时间边界。

本地WSL Bash环境与复现命令：

```bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-12_f509a3c/source
export PYTHONPATH="$PWD/src"
export URBAN_ENERGY_ROOT="$PWD"
export PYTHONDONTWRITEBYTECODE=1
export JAX_PLATFORMS=cpu
/home/zhang/llm_abm/.venv/bin/python -m pytest tests/ -q -ra -p no:cacheprovider
/home/zhang/llm_abm/.venv/bin/python ../temporal_probe.py
/home/zhang/llm_abm/.venv/bin/python ../identity_probe.py
/home/zhang/llm_abm/.venv/bin/python ../as1_activity_review/independent_as1_activity.py
/home/zhang/llm_abm/.venv/bin/python ../retry_review/probe_retry.py
/home/zhang/llm_abm/.venv/bin/python ../weather_review/verify_weather.py
```

Probe退出0表示证据采集完成，判断依据为对应results/summary字段；报告不包含真人小传原文。
