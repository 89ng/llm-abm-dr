# 参数化住户调温与 DR 离线研究

本流程研究问卷约束的住户在冬季供暖中怎样调温、接受或退出需求响应，以及不同设备控制结构怎样改变事件削减、恢复补热和舒适代价。它消费同事提供的15分钟随机活动/占用及电器负荷模拟文件，使用原有 `survey_feedback_v0`、`DRSessionManager`、仲裁、热物理、舒适评价和 checkpoint。全部实验无需 LLM API。

## 当前结果与阅读路线

本轮权威输出根目录：`/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13`。

1. `current300/analysis/report.html`：当前研究报告、三幅主要图、绝对水平和配对变化。
2. `current300/paired_metrics.csv`、`analysis/summary.json`：全部指标及家庭/重复分布。
3. `docs/reviews/REVIEW_2026-10-13_PARAMETERIZED_STUDY.md`：独立积分、恢复、网格和公共问题复核。

当前展示为21户×10重复×四设备×DR/无DR，评价72小时。初始温度20°C；14天预热使用900s行为检查，完整冻结状态在两臂共享；正式评价使用300s行为检查与60s物理子步。预热暴露与能耗排除。循环的一天活动输入和典型年天气限定了结果的解释范围。

主过程图优先采用 WCC 比例末端的机制示例：从实际执行 DR 且发生居民舒适调温的案例中，按重复与家庭编号排序选择。它展示连续末端调节、舒适反馈与恢复控制权；四种设备的全样本比较仍完整保留。

机械阀动作的后续修订依据见 [TRV_PHYSICAL_REFERENCE.md](TRV_PHYSICAL_REFERENCE.md)：居民改变温控头设定，感温状态、阀体特性和压差共同决定水流。该原理核查保留为研究依据，尚未替换本批模拟的工程先验。

研究历史单独保留：`baseline_review` 为既有样本和独立复核，`pilot_one`/`pilot_ten` 为早期小试，`batch21` 为同初态900s评价，`warmup_review` 为初始化检查，`sensitivity_*` 为行为先验筛选。它们保留原配置和证据。

## 全新 WSL shell 复现

以下命令由**本地 WSL Bash**执行；Windows PowerShell 需先 `wsl -d Ubuntu -u zhang`。原始数据和项目环境沿用 `/home/zhang/llm_abm`。

```bash
cd /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/worktree
bash scripts/run_parameterized_study.sh \
  /home/zhang/llm_abm/outputs/parameterized_reproduction
```

脚本在新的输出目录冻结配置，先生成共同预热及900s评价对照，再从同一预热状态分支300s评价。已有非空目标目录拒绝覆盖。可用 `STUDY_WORKERS=2` 降低并发。默认四进程，当前主批实跑细网格采用八进程。

只重建当前图表与报告：

```bash
cd /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/worktree
export PYTHONPATH="$PWD/src:/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/plot_deps"
/home/zhang/llm_abm/.venv/bin/python -m urban_energy.study.analysis \
  --matrix /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/current300/matrix.json
/home/zhang/llm_abm/.venv/bin/python scripts/write_study_report.py \
  --matrix /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/current300/matrix.json
```

绘图依赖单独安装在本研究 `plot_deps`，共享 `.venv` 未改动。安装命令和精确版本见输出 `plot_install.log` 与 `plot_requirements.txt`。计算本身沿用项目既有依赖；图表用 Matplotlib 3.9.2。

最终全量回归另用独立 `vendor_e3479ee` checkout 固定 AS1 导入，避免共享安装的 editable 路径跟随主线更新。研究基线始终为 main `0a654f3` / vendor `e3479ee`，实际导入位置记录在 `environment_vendor_pinned.txt`。参数化运行不调用 AS1；复跑包含 AS1 的全套测试使用：

```bash
export PYTHONPATH="$PWD/src:$PWD/../vendor_e3479ee/packages/agentsociety:$PWD/../vendor_e3479ee/packages/agentsociety-community"
export URBAN_ENERGY_ROOT="$PWD" PYTHONDONTWRITEBYTECODE=1 JAX_PLATFORMS=cpu
RCP_API_KEY= OPENAI_API_KEY= DEEPSEEK_API_KEY= /home/zhang/llm_abm/.venv/bin/python -m pytest tests -q -p no:cacheprovider
```

再次执行已冻结矩阵时使用它自己的源码快照：

```bash
export PYTHONPATH=/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/current300/source_snapshot/src
/home/zhang/llm_abm/.venv/bin/python -m urban_energy.study.experiment \
  --matrix /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/current300/matrix.json --workers 4
```

已完成任务经输入、源码、任务和配置核验后复用。失败任务保留原 attempt，在新 attempt 从共同预热重跑。共享 runner 的事件中 checkpoint 续跑由独立测试验证；批量外层采用保留失败证据的整段重试。

## 参数入口和数据口径

`python -m urban_energy.study.prepare --help` 提供选户、样本数、设备、重复、画像版本、时长、网格、偏好、舒适带和反应率入口。更细参数通过 `build_run_config(..., priors=EngineeringPriors(...), policy_params=...)` 配置。`parameterized_study_template.yaml` 是去标识化的先验参考文档；实际执行的配置由 prepare 冻结为标准 runner YAML。

- `normalization.py` 显式映射全部使用的真实字段与选项；未知新词和非法概率报错。已知缺失回答采用有标签的先验。原始回答和预测画像保留两个输入版本。
- 复用 `entity_crosswalk` 并核验五份绑定源摘要及985个身份；不用算术ID连接。
- 每个实体/重复的类别和可选数值偏好只采样一次。相同 FrozenProfile 同时提供策略与评价的温度参考，构建时验证相等。事件、舒适 hazard 与类别随机流分开。
- 严格热参数可用849户、加完整轨迹后847户、排除明确无热源后842户。缺值均进入 inclusion/exclusion 清单；原始文件只读。
- 建筑容量按住宅面积份额分配；热参数、末端和载体效率来源逐项记录。未知载体保持 unknown；太阳得热关闭；重复EGID按原型复用处理。
- 总负荷沿用供应文件的聚合语义，未解释的具名分项差保留。每户只计一份负荷，一个代表性在家决策者。当前hvac15min保留在家/睡眠布尔值，但未提供命名活动；策略活动率采用已记录的 unknown 类别，睡眠布尔值本身未在观测中变为 sleeping 活动。

## 指标与复核

事件窗口为评价第一天18–20点；恢复52小时；完整评价72小时。能量读区间值或按真实dt积分，舒适取累计量的窗口端点差。结果保留供热、各载体最终能源、HVAC电耗和非HVAC电耗的独立通道。

每个配对验证事件前能耗/温度/舒适相同、非HVAC输入相同。代表案例保留全量gzip trace；所有运行保留逐步压缩CSV、完整窗口指标、画像、配置、摘要、种子、checkpoint和恢复端点。统计在缩减显示数据之前完成。独立脚本 `scripts/study_review.py` 从原始温度段与占用重新核算；gzip证据可直接重提指标。

初始化路径依赖、容量不足、固定末端不可执行、恢复期末残余储热和不利舒适变化均随当前结果报告。参数化行为先验仍需未来外部响应数据校准。

公共交接 PAR-OBS-01：共享参与日志内 `restore_applied` 被写入时间0；真实执行和反馈时间正确。本研究按反馈区间统计，保留最小复现给公共层负责人。共享实现、live配置和原验收证据均未在本分支改写。
