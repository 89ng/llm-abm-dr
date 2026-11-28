# SWE-2 implementation task: alpha feedback, paired pilot and English report

请实现本任务并完成离线内部验证，随后交回 Codex 独立复核。主要代码生成由 SWE-2 完成；用户负责转交本提示词。真实 LLM 阶段已由用户暂停，本任务全程离线，不调用任何 LLM API、不修改正式调用账本。

## 1. Outcome and baseline

项目权威位置：`/home/zhang/llm_abm`，执行环境为本地 WSL Linux。给用户的命令统一使用 WSL Bash。

2026-10-15 已核对：

- main: `d3377d3cd949f01164fca8371cca38d7ac3a89a7`。
- main vendor: `2cf86dbbe951e56fee6f30625e26af3d492874a1`。
- 既有独立研究 worktree: `/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/worktree`，分支 `codex/parameterized-dr-study`，HEAD `2353d53fa609c16ed5721feefbd0a0afb256ba9f`。
- main 有未跟踪的交接/验收报告；研究 worktree 干净。保留所有现有文件、原始数据、报告和运行证据。

交付目标：

1. 在现有连续比例 WCC 末端中增加可配置的室温反馈强度 alpha，手调设定点能力始终保留。
2. 打通参数、CPU/JAX、研究配置、配对结果和指标分组。
3. 提供原21户样本的 alpha=0/0.25/1 与 ideal_room_tracking 比较入口。
4. 重构新报告的结果组织，加入英文的机械阀/alpha机制说明；旧报告保留。
5. 提供可在 RCP CPU 容器运行的离线入口和最小可移植数据包方案。RCP登录、上传、作业提交由 Codex 负责。

先读：

- `CODEX_START_HERE.md`。
- `docs/handoff/13_SHARED_DR_INTERFACE_M6.md`（含 C-01/C-02 更新）。
- `docs/reviews/REVIEW_2026-10-13_STAGE_C_FIX_ACCEPTANCE.md`。
- `docs/reviews/REVIEW_2026-10-15_ALPHA_PREIMPLEMENTATION.md`。
- 研究 worktree 的 `docs/studies/PARAMETERIZED_STUDY.md`。
- `/home/zhang/llm_abm/outputs/parameterized_alpha_2026-10-15/review_notes/report_spec.md`。
- 用户通用 AGENTS.md 中的报告、图表和写作要求。

交接/验收文档中有未跟踪文件，请从上述主目录读取；新worktree不会自动携带这些文件。将本次规范纳入交付分支时只复制明确相关的文档，保留主目录的原件。

## 2. Isolated integration and ownership

使用新分支 `codex/parameterized-alpha`、新 worktree，例如：
`/home/zhang/llm_abm/outputs/parameterized_alpha_2026-10-15/implementation`。

从上述 main 创建，整合已经提交的 `codex/parameterized-dr-study` 研究模块。先审查两分支差异，保留当前 main 的共享 DR 和 AS1 修复。发生冲突时按已验收接口处理并记录解决内容。不要直接在 main 或旧研究 worktree 上开发，不合并 main，交回独立提交供 Codex 复核。

确保实际 import 使用新 worktree 的 src。vendor 固定在已验收的 `2cf86db`；如创建只读 vendor worktree，放在本次输出目录。禁止升级共享 .venv 来掩盖路径问题。需要绘图依赖时使用独立环境或既有独立 plot_deps。

建议并行分工：

- 控制实现：thermal/models.py、wcc_terminals.py、jax_backend.py 及定向测试。
- 研究运行：study/cohort.py、prepare.py、experiment.py、结果身份、可移植输入与入口。
- 图表报告：study/analysis.py、报告脚本、英文机制解释；须先与研究运行工作者确定 scenario identity schema。

公共 DRSessionManager、仲裁、执行和恢复继续复用。原有日常舒适反馈和居民满意后停止调节的行为保持原样。alpha扩展不需要第二套 DR 执行器，也不需要把所有事件结束都强制恢复20°C。

## 3. Exact control law and compatibility

只扩展 `wcc_proportional_terminal`，不新增一组与现有物理并行的设备实现。

```text
T_eff = T_ref + alpha * (T_air - T_ref)
u = clip((room_target_C + close_offset_K - T_eff) / proportional_band_K, 0, 1)
```

建议配置字段为 `terminal.room_feedback_alpha` 和 `terminal.feedback_reference_C`；若采用其他名称，所有配置、结果、说明统一对应，并给出迁移映射。

- alpha默认1，限定有限实数[0,1]；T_ref默认20°C，限定有限实数。
- 保留公共模型原有 B 和 closing offset 默认值。新研究显式指定 B=2.5K、offset=1.25K、T_ref=20°C。
- alpha=1必须保留旧计算路径。CPU可直接使用原T_air；JAX使用等价选择，避免 `T_ref+(T_air-T_ref)` 额外舍入改变旧轨迹。
- alpha=0保留对room_target_C的敏感性，不能设为无本地设定点能力、固定全开或恒定热功率。
- 手动override的既有优先级、target缺失行为、fixed/hysteresis模式不变。
- `T_eff`只用于阀门响应计算。散热器换热继续使用真实T_air，供水曲线仍由室外温度和已有中央控制决定。
- T_ref是固定设备参数，不随DR目标、个人舒适带、当前室温或时间步重新赋值。
- alpha表征代表性室温反馈强弱；不把它输出为实测设备故障率或人口群体固有属性。

实现位置：

- `src/urban_energy/parameters/thermal/models.py`: TerminalParams。
- `src/urban_energy/controls/equipment/wcc_terminals.py`: proportional_opening。
- `src/urban_energy/thermal/jax_backend.py`: household arrays、打包和substep。
- `src/urban_energy/parameters/thermal/mapping.py`: 真实YAML override到TerminalParams贯通。
- `src/urban_energy/study/cohort.py`: EngineeringPriors与thermal_record。
- `src/urban_energy/study/prepare.py`: 显式设备参数入口与冻结。
- `src/urban_energy/study/experiment.py`: 场景身份与逐户配对输出。
- `src/urban_energy/study/analysis.py`: alpha比较维度和汇总。

## 4. Study identity and pilot recipe

用户所说的“现有20建筑测试”实际冻结列表是21个家庭。直接复用：

```text
446,668,389,684,917,345,691,284,251,947,753,785,788,23,473,721,248,361,747,202,407
```

来源：`/home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/current300/matrix.json.selected_ids`。
不要重新抽20户或按重复EGID合并家庭。当前重复EGID作为独立建筑原型处理，没有启用共同热源。

新的首批正式比较：

- 4种情景：WCC alpha0、alpha0.25、alpha1，以及ideal_room_tracking参考。
- 同一21户、同一10重复的画像与随机种子语义。
- 新研究B=2.5K、offset=1.25K、T_ref=20°C。
- 同一活动、天气、建筑参数、载能和日常舒适反馈；保留已有冻结画像版本，避免同时改行为/舒适先验。
- 14天预热、900s行为检查；72小时评价、300s行为检查、60s物理子步。
- 评价第一天18–20点同一DR事件，后续52小时恢复观察。
- 每个控制情景重新预热；同情景DR/no-DR必须从相同完整冻结状态分叉。
- 新B下alpha1与旧B2结果属于不同设备参数，旧批数值只用于兼容回归/历史，不混入新主比较。

新输出：`/home/zhang/llm_abm/outputs/parameterized_alpha_2026-10-15/pilot21/`，内部小试另用 `swe2_smoke/attempt_*`。

关键：当前analysis按(mode,window)分组，会把三个alpha合并。建立稳定的 `scenario_id`，至少识别mode、alpha、T_ref、B和offset；贯穿task key、warmup key、结果行、CSV、summary、图表、代表案例和下载。ideal情景的alpha为不适用，不伪填0或1。

参数必须进入配置hash、manifest和复用身份；跨alpha或参数不一致的warmup/checkpoint不得静默复用。记录实际源码快照、vendor及import位置。缺输入或参数身份冲突应给出可定位错误。

内部验证只需少量家庭、短时真实离线smoke；完整21户矩阵由Codex独立复跑。可提供dry-run/prepare入口，不能生成虚构完成状态或结果数字。

## 5. Meaningful acceptance tests

1. 旧配置省略新增字段与显式alpha1的结果和固定旧参考一致；包括非整数温度、远离T_ref的温度、CPU与JAX各自的多步轨迹。
2. B2.5、offset1.25、T_ref20、target20时：alpha0在T=16/20/24均u=.5；alpha.25为.9/.5/.1；alpha1在18.75全开、21.25关闭。
3. alpha0时target20→19→18，u=.5→.1→0；真实room变化仍影响散热器Q。检查u边界、配置NaN/Inf与alpha越界。
4. 通过真实runner→DRSessionManager→resolver→backend→feedback，验证alpha0居民调温、接受DR、退出/结束恢复以及居民后续覆盖的既有语义。
5. CPU/JAX多户异质alpha、现有容量分配、1R1C/2R2C、非空checkpoint续跑；fixed/hysteresis回归保持。
6. 同一标准动作经过参数化和离线LLM mock路径执行一致；零真实API。该项沿用已有测试，不扩展真实LLM阶段。
7. 同情景两臂预事件轨迹一致，活动和非HVAC负荷一致；画像/随机流与原定义一致。不同alpha结果绝不被汇总成一个mode。
8. 独立核算事件热量、恢复热量、整窗能量、舒适累计量和末端储热差；确认参与记录与实际物理动作计数分开。
9. 非空目录防覆盖、失败attempt保留、跨情景复用拒绝、便携路径重定位后运行及结果reload。
10. 完成适用的全量离线测试；报告真实通过/失败/跳过，不沿用历史测试数。

## 6. English report and continuity

参考 `outputs/parameterized_alpha_2026-10-15/review_notes/report_spec.md` 的完整文案和验收清单。

结果优先：问题与主要发现→绝对DR/no-DR轨迹与削减/恢复→舒适和住户动作→代表案例→alpha机制→方法与下载。全篇英文，图轴、图例、帮助和下载名一致。

- 主要比较保留绝对能耗、温度、舒适水平，差值作为补充。
- alpha1与ideal明确分列；alpha0仍可手调。
- 舒适带、住户设定、T_ref、WCC供水与实际室温分别解释；单位和窗口可直接读懂。
- 机制部分保留两个视角：固定s看u(T_room)，固定T_room看u(s)。解释B、alpha、T_ref与导通程度；B/T_ref是本研究参数，不将产品旋钮标度当室温可达边界。
- 代表案例按事先声明的规则从新结果选择，并显示整组对照；不硬写旧家庭251故事或旧数值。
- 保留静态导航、展开方法、全分辨率PNG、PDF、CSV/JSON/matrix下载。已有页面没有筛选器，不必新造复杂前端。
- 当前结果所有摘要、图表、案例与下载一起再生；旧current300及历史诊断保持原文件，放一次历史入口。
- 不把样本数、提交号、测试数放成主要结果；不把本次对话问答零散插到主结果前。
- 机制说明直接解释作用、条件和结果，避免反复否定后再改述的防御性句式。
- 检查实际渲染的桌面与窄屏、图例字号、帮助可访问性和下载链接。

Codex验收后会把新网页复制到Windows展示目录并更新浏览入口；不要在SWE-2内部小试时覆盖现有用户页面。

## 7. RCP portability (prepare only)

准备CPU运行优先的入口，资源并发由命令行指定。不要引入GPU分布式优化作为本轮前置，不执行远程登录/上传/提交。

- 使用相对数据路径或明确的输入根目录参数，不能依赖本地/home/zhang或共享editable安装。
- 当前本地数值参考为Python3.12.3、NumPy1.26.4、Pydantic2.14.0、PyYAML6.0.2、JAX/JAXLIB0.4.30、pytest8.3.3，记录在 `outputs/parameterized_alpha_2026-10-15/local_environment_reference.json`。完整依赖以实际导入与可移植smoke为准，不沿用flow-flex的JAX训练版本。
- 包含必要源码、依赖说明、冻结矩阵、最小运行输入、校验和及批量/重试入口。排除密钥、正式LLM账本、venv、缓存和旧大输出。
- 运行输入优先导出只含实际消费字段的冻结cohort、profiles、活动和天气；姓名、详细地址、原始小传不进入数值运行包。
- 保留原始输入hash与导出数据hash的映射；运行矩阵身份使用内容而非根目录路径。
- 提供一个1–2户短时离线smoke、一个正式pilot21入口，以及以后全cohort×alpha批次的准备入口。正式批次必须由Codex在smoke及结果一致性通过后启动。
- 只在已有共享DR链路运行，不另建远程专用执行层。
- 报告CPU核数、实际时间、输出体积；resume/缓存复用必须验证源码、设备参数和输入身份。

## 8. Handoff back to Codex

交回：分支、worktree、主提交与vendor固定版本；文件变更摘要；准确测试命令和结果；新字段配置示例；smoke证据目录；一条WSL Bash复现命令；RCP可移植入口；英文报告预览；已知未完成项。

状态写 `ready_for_codex_review`。所有正式结果须来自实际运行。较大的新公共问题保存最小复现并交回，不顺手扩大修改范围。

本轮不展开家电任务执行、空间全样本批量、夏季供冷或LLM真实模拟。它们在alpha控制和pilot21独立验收后继续。
