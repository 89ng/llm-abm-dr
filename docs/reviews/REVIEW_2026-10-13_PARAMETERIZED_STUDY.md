# 参数化住户调温与 DR 研究：独立复核

**结论：accepted，适用于声明先验下的离线机制与敏感性研究。** 真实问卷/预测画像、15 分钟家庭轨迹、洛桑天气和四类设备已接入原共享执行链；逐区间能量、占用和舒适暴露与独立积分一致。共享 DR 的参与确认、唯一实际执行者、控制归属和 checkpoint 恢复保持有效。本轮找到一项不影响当前统计的公共日志时间戳问题，已保存最小证据供公共层负责人处理。

**行为检查网格对部分家庭的恢复路径有实质影响。** 在 7 天预热的小试中，900 s 改为 300 s 后，一户在 DR 结束前发生舒适调温，居民取得控制归属，事件结束后保留其目标。该户三天热量差由 −1.046 变为 −4.397 kWh_th，冷度时由 0.170 增至 0.571 K·h。主批次随后采用 300 s 评价网格；动作频次和净节能的精确数值仍须结合这项敏感性阅读。

**初始化历史也会持久影响结果。** 已审读四设备、3 户、7/14 天、17/23°C 初温的预热检查：48 个端点比较中 29 个超过 0.1 K，最大 2.5 K。原因同时包括高热惯性和舒适反馈留下的不同居民目标。当前研究应把完整预热 checkpoint 定义为冻结的操作初态，并据此解释配对结果；14 天尚未消除全部初始化路径差异。物理子步数值稳定与这类行为/状态历史敏感性分别有证据。

## 当前主批次的追加验收

`current300/matrix.json` 的 40 个任务全部完成，覆盖 21 户、10 个随机重复、四种设备和四个分析窗口，共 3360 行配对指标。其 14 天操作预热使用 900 s 检查间隔，3 天评价使用 300 s；两臂复用同一个完整 checkpoint，物理子步均为 60 s。原 900 s 全评价批次保存为 `batch21` 网格参照。新主批次没有重新解释预热历史或重抽画像。

全表独立检查通过：原始输入、源码快照、任务和配置指纹、共同 checkpoint 摘要、家庭/重复/窗口覆盖、各载体闭合、配对差值、三个分窗加和、事件前和非 HVAC 不变量、固定末端零实际 DR 执行。r000 四设备的 8 条完整 gzip 轨迹另行逐段核验，共 6912 个多户区间、672 行单臂窗口指标；代表轨迹的全部 21 户都参与积分复核。

独立汇总得到以下主结果。数值是 210 个家庭×重复配对的均值；热量单位为 kWh_th，每户观察期为 72 h，事件持续 2 h。

| 设备 | 无 DR 绝对热量 | DR 绝对热量 | 事件削减 | 恢复多耗 | 全期 DR−无 DR |
|---|---:|---:|---:|---:|---:|
| ideal room tracking | 172.3313 | 172.3064 | 0.5383 | 0.5133 | −0.0249 |
| WCC fixed terminal | 177.6852 | 177.6852 | 0 | 0 | 0 |
| WCC proportional terminal | 167.1566 | 167.0455 | 0.4393 | 0.3282 | −0.1111 |
| WCC hysteresis terminal | 168.1788 | 168.1766 | 0.5831 | 0.5809 | −0.0022 |

各设备均有 40/210 次参与确认；固定末端没有实际削减通道。比例末端无 DR/DR 占用不舒适为 44.0131/44.0520 K·h，4 个配对的舒适暴露增加、2 个配对最终能源增加。迟滞末端相应为 44.0136/44.0141 K·h，4 个配对舒适暴露增加、12 个配对最终能源增加。理想跟踪与固定末端的舒适配对差均为零；其无 DR 水平分别为 39.0157、74.2136 K·h。较大的基线暴露主要由不利家庭贡献，应与小幅平均 DR 增量一同保留。热量及最终载体能源沿各自口径解释。

## 验收覆盖与关键结果

| 检查 | 实际执行与结果 |
|---|---|
| 原两户六小时样本 | DR/no-DR 各 72 步；全部 `next_state` 与 13 日第三轮验收逐值相同；失败与守恒违规均为零。接受、拒绝、退出各一次；无 DR 有 6 次有效普通调温。 |
| 共享相关回归 | 115 passed，覆盖 DR 协议、真实共享 runner、四设备控制、舒适、守恒、步长及 survey 状态恢复。 |
| 新指标独立手算 | 8 passed：不等 dt、占用语义、未知载体、累计舒适端点差、零幅度/事件去重、缺端点/缺区间拒绝、稀疏显示不变、无损压缩后指标重提及配对绝对值。 |
| 真实一户 | 863；7 天预热、3 天评价。两臂各 288 区间、4 窗指标全部通过独立积分。事件内供热 10.036→0 kWh_th；恢复多用 7.617 kWh_th；全期热量差 −2.419 kWh_th。能源类别为 biomass。 |
| 真实十户四模式 | 8 条评价轨迹、每条 288 区间；320 行家庭/窗口指标全部通过独立积分。固定末端如实拒绝 2 条 DR 配套设定点，热量差为零；其参与确认仍为 2/10。 |
| 真实非空状态续跑 | 863 在 673200 s 暂停，此时 DR 已接受且生效；恢复后全部 288 个评价 `next_state` 与原完整跑逐值相同。事件前 72 个配对物理状态也逐值相同。 |
| 物理子步细化 | 固定行为网格、同一预热 checkpoint，60→30→15 s。863 全期配对热量差 −2.419434→−2.420006→−2.420292 kWh_th；变化 0.0354%。舒适度时保持零。 |
| 迟滞末端物理子步细化 | 十户固定 900 s 行为网格与相同 checkpoint，60→30→15 s；全期配对热量总差 −8.905507→−8.905896→−8.906090 kWh_th（变化 0.00655%），配对舒适差均零。最大单户绝对热量变化 0.0442 kWh；该小样本设备结构差异未被 60 s 切换误差主导。 |
| 行为网格细化 | 固定物理子步 60 s、同一十户 checkpoint，900→300 s；结果见下一节。 |

独立积分脚本 `scripts/study_review.py` 仅用 Python 标准库，从物理起止温度与固定舒适带计算线性段的梯形/三角形暴露面积，核对每段累计舒适增量；同时计算功率×真实 dt、能源分项、占用时长、温度时间均值和能量残差。窗口指标随后与这些独立结果比对。脚本读取原始 JSONL 或无损 gzip，不改写被审核运行。

### 哪些变化来自居民决策时序

真实十户比例末端的 900→300 s 比较均从同一 7 天预热 checkpoint 起跑，两臂保持相同活动、天气、画像和 RNG 状态。

| 家庭 | 900 s | 300 s | 解释 |
|---|---:|---:|---|
| 389，无 DR 普通有效调温 | 36 次 | 46 次 | 响应检查与时延落点变化；供热受到设备条件约束，全期热量保持相同。 |
| 284，无 DR 普通有效调温 | 53 次 | 65 次 | 同上；冷度时 787.400616→787.400520 K·h，热量差仅浮点误差。 |
| 251，DR 普通有效调温 | 0 次 | 3 次 | 更细网格在事件结束前 600 s 执行 `dr_reduce_discomfort`，18→18.5°C。 |
| 251，全期 DR−无 DR 热量 | −1.046147 kWh_th | −4.396813 kWh_th | 居民调温取得归属，事件末恢复为 `superseded`；之后居民升到 19、19.5°C，观察期内未回到原 20°C。 |
| 251，DR 冷度时 | 0.169749 K·h | 0.571235 K·h | 延长的较低目标带来更多舒适暴露，需与较低热量共同报告。 |

恢复机制正确保留居民的后续目标。网格改变了触发机会与后续状态反馈，因此该比较同时反映行为离散化敏感性。单户 863 在两个网格上都没有普通调温，参与/恢复各一次，热量仅有浮点差；十户检查揭示了单户温和案例未覆盖的分支。

### 四模式的协议与设备能力

十户、首个重复中，四模式的接受/拒绝均为 2/8。ideal、proportional、hysteresis 各执行 2 次 DR 目标并恢复 2 次。fixed terminal 的两条 companion 都返回 `unsupported_action`，没有物理执行和恢复，DR/no-DR 热量及舒适轨迹完全相同。由此，参与率、实际可执行率和供热削减分别统计。

十户四模式全期配对热量差分别为 ideal −0.424、fixed 0、proportional −1.663、hysteresis −8.906 kWh_th。这组数值是有目的选样、一次重复的机制证据；后续扩展结果使用主研究报告及冻结矩阵。本表保留早期小试供审计。

## 研究层问题与修复复验

审读时发现并修正三类指标防护：占用改为与共享观察/舒适评价一致的代表人 `presence`；非零初始时间的舒适端点缺人时报错；窗口和连续区间检查拒绝缺行、重复及跨内部窗口边界的输入。独立手算故意让家庭占用与代表人 presence 冲突，验证了正确口径。

实验编排已补齐源码摘要、任务指纹和输入/配置摘要校验；两臂配置允许的差别只有 DR 事件列表。每次尝试保留独立目录。预热 checkpoint 通过深复制分给两臂；批量完成前检查非 HVAC 回放能量相同、事件前热量/舒适/温度相同。预热输出的保留元数据已区分 checkpoint 与实际提取过的评价指标。

完整 trace 无损压缩后，研究指标读取器会自动从缺失的 `.jsonl` 回退到 `.jsonl.gz`。独立测试验证仅保留压缩证据仍能重提逐值相同的指标。

规范化审计记录 985 条原始回答、985 条预测画像；复用验证通过的 entity_crosswalk，未识别类别为空，非法概率行为空。已知缺失值及缺少预测的日常调温频率使用显式先验。调查冬夏舒适标签、数值偏好先验和 DR 容忍幅度各有独立来源；预测类别在实体/重复内一次冻结。所有配置使用同一 FrozenProfile 的策略及评价舒适参考。

## 公共层交接：PAR-OBS-01

`src/urban_energy/simulation/dr_session.py:654` 的 `part.note(0, "restore_applied")` 将嵌入参与状态日志中的恢复时刻写为零。真实 863 的恢复控制在 676800 s 执行，反馈和 `restore_state=applied` 正确；其 `checkpoint.dr_sessions.parts[*].log` 的最后一条却为 `elapsed_s=0`。

影响限于这条嵌入日志的时间。当前研究用 step/feedback 的区间身份定位执行时刻，统计与图不依赖此零值。另一个读取规则是 `trace/dr_sessions.jsonl` 的行时间为区间起点、参与状态经过区间终点同步；状态绘图须按终点解释。公共 DR 文件本任务保持原样。

最小证据：`outputs/parameterized_study_2026-10-13/baseline_review/public_restore_log_timestamp_repro.json`，包含固定版本、原配置、运行目录、实际恢复事件及参与日志。建议公共层负责人在后续小补丁中传递真实执行时间，并增加非零时刻恢复日志回归。

## 固定环境、成本与证据

- 主基线：`0a654f39e01dcfbb0ed2c9cc9bcb8a6596599a92`；vendor：`e3479ee27e2d35195c55ad18a89bb275ad1249ba`。
- 最终回归通过独立 `outputs/parameterized_study_2026-10-13/vendor_e3479ee` checkout 与显式 PYTHONPATH 固定 vendor；实际导入路径见 `environment_vendor_pinned.txt`。研究基线独立于继续推进的 main，数值实验由各矩阵的源码快照执行。
- 独立分支：`codex/parameterized-dr-study`；工作树：`/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/worktree`。
- WSL Ubuntu，Python 3.12，解释器 `/home/zhang/llm_abm/.venv/bin/python`。共享 tracked 文件无修改，原始数据只读；新代码和报告在独立目录。全部检查离线、API key 为空。
- 一户配对（预热+两臂评价）约 11.7 s，原 trace 7.42 MB，无损压缩和指标共 0.51 MB。十户每模式配对约 27.9–32.1 s、12480 household-steps；原 trace 52.1–54.3 MB，无损保留后约 3.10–4.46 MB。并发运行期间测得，属于本机规模选择依据。
- 早期配置、原第三轮验收和新复核目录彼此隔离，未覆盖旧证据。

证据根目录：`/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/baseline_review/`。

| 文件 | 内容 |
|---|---|
| `results.json`、`independent_audit.json` | 六小时基线运行、旧状态逐值比较、独立热量/舒适核对 |
| `tests.log`、`pytest.xml` | 115 项共享相关回归 |
| `metrics_tests.log`、`metrics_pytest.xml` | 8 项独立手算与保留证据重提回归 |
| `metrics_independent_review.json` | 基线 12 行窗口指标独立核对 |
| `mechanism_checks/results.json` | 合成基线非空 DR 恢复及物理细化 |
| `real_pilot_audit.json`、`real_ten_audit.json` | 真实 1 户/10 户原始区间与窗口核对 |
| `real_checks/results.json` | 真实物理细化、非空 DR checkpoint、配对初态 |
| `real_checks_hysteresis/results.json` | 十户迟滞末端的物理细化与非空 DR 续跑 |
| `decision_grid/results.json`、`decision_grid_ten/results.json` | 900/300 s 决策网格结果与因果路径 |
| `four_mode_protocol_audit.json` | 四设备参与、执行、拒绝与恢复 |
| `batch21_matrix_review.json` | 原 900 s 评价批次的 40 任务、3360 行及 8 条保留原始轨迹 |
| `current300_raw_review.json` | 当前 300 s 主批次的 8 条保留原始轨迹、6912 个区间与 672 行单臂指标 |
| `current300_matrix_review.json`、`current300_independent_summary.json` | 当前主批次全表/冻结身份校验及独立绝对值汇总 |

本地 WSL Bash 复核命令：

```bash
cd /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/worktree
export PYTHONPATH="$PWD/src" PYTHONDONTWRITEBYTECODE=1 JAX_PLATFORMS=cpu
export RCP_API_KEY= OPENAI_API_KEY= DEEPSEEK_API_KEY=
/home/zhang/llm_abm/.venv/bin/python -m pytest tests/study/test_metrics_review.py -q -p no:cacheprovider
/home/zhang/llm_abm/.venv/bin/python scripts/study_review.py \
  --run-dir /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/pilot_one/runs/main-wcc_proportional_terminal-r000/attempt_01/with_dr \
  --output /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/baseline_review/recheck_pilot_one.json
/home/zhang/llm_abm/.venv/bin/python scripts/study_review.py \
  --matrix /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/current300/matrix.json \
  --output /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/baseline_review/recheck_current300.json
```

完整研究的重新冻结和执行命令由主研究报告给出。`baseline_review/run_real_checks.py`、`run_hysteresis_physics_grid.py`、`run_decision_grid.py`、`run_decision_grid_ten.py` 保存了本次细化/续跑的完整操作；重新运行须先给其 `OUT` 指定一个新目录，脚本会拒绝覆盖已存在的细化运行。

## 使用范围

本验收确认所声明模型的接线、计算、配对与恢复行为。样本由设备载体和热惯性有目的选取；活动为同事提供的一天参数化随机轨迹，跨日 tiled replay；数值温度偏好、行为速率和设备换热/效率来自声明先验。未知载体保留独立能量栏；燃气、生物质和区域热量须沿各自载体解释。极端冷暴露、容量不足、观察期末仍未恢复及行为网格敏感性均应保留在结果层。

预热长度、代表性和进一步重复的结果由主研究的敏感性产物给出；扩大规模沿用固定输入和全步统计，并保留代表及失败轨迹。
