# 参数化住户温控与需求响应独立研究准备情况

截至 2026-10-12，项目已经实现可独立运行的问卷参数化舒适反馈策略，能够在给定活动轨迹条件下产生在线调温与热物理反馈。开展真实数据的 DR 初步研究前，需要修复公共 DR 链路、完成真实类别规范化，并组装实验和分析入口。

这条工作可以在本地 WSL 与真实 LLM 接口任务并行推进。当前检查只新增隔离测试输出与交接文档，正式实现、原始数据及其他任务的未提交修改保持原状。

## 已有的闭环能力

`survey_feedback_v0` 已有原始问卷与预测概率两类画像，持久类别抽样，基于冷热不适的累计 hazard、响应延迟、冷却期、有界调温，以及 DR 接受、减量、退出和恢复的策略状态。随机数和动态状态能够保存、恢复。

活动、睡眠、在场和非 HVAC 负荷可由已归档轨迹提供。`hvac15min` 已接到共同运行器；洛桑 EPW、热参数行映射器、四种设备控制结构、舒适评价、动作仲裁和 trace 输出也已具备。现有正式示例主要使用虚构住户，缺少将真实轨迹、画像、建筑参数统一冻结为研究 cohort 的入口。

当前随机性主要涉及反应时机、预测类别、每事件接受或拒绝决定，以及 DR 幅度。日常调温步幅是固定参数。数值温度偏好与舒适带采用声明的工程或场景先验；问卷舒适等级提供的是分类证据。

## 本次独立检查发现的研究前修复项

### 公共 DR 链路存在重复降温故障

在 `configs/survey_synthetic_closed_loop.yaml` 的两户示例上，单独增加 1–3 小时的 DR 事件，其余配置保持一致，使用正式离线 CLI 执行 6 小时模拟。

| 检查结果 | 无 DR | 有 DR |
|---|---:|---:|
| 完成区间 | 72 | 72 |
| 能量平衡违规 | 0 | 0 |
| 日常不适调温请求 | 6 | 4 |
| 接受 DR 提交 | 0 | 24 |
| 拒绝 DR 提交 | 0 | 24 |
| 因设备能力检查而拒绝的协议动作 | 0 | 48 |

根因是运行器仅把热设备物理能力和 HOLD 放入住户能力列表，DR 参与协议动作因此被 resolver 拒绝。参与决定重发时仍使用原 request ID 和原抽样结果；配套设定点请求则有新的 ID，基于已降低的当前目标再次减去同一幅度。第二户实际目标出现 `20 → 18.0297 → 16.0595 → 15°C`。

因此，程序完成和能量守恒检查通过仍不足以验收 DR 行为。修复需要覆盖协议能力、永久拒绝与可重试失败分类、配套动作幂等和稳定参考目标。该问题位于共同 runner/resolver 边界，LLM 小试的 DR 阶段也应加入对应验收。

代码定位：

- `src/urban_energy/simulation/runner.py:657`：生成住户能力。
- `src/urban_energy/simulation/action_resolver.py:134`：设备能力检查。
- `src/urban_energy/behavior/survey_feedback/policy.py:750`：参与时计算目标；`:930`：拒绝后重发。
- `src/urban_energy/parameters/thermal/models.py:314`：热设备的物理能力定义。

### 真实调查选项需要规范化适配

现有策略测试主要提供规范短类别。对真实 CSV 词汇的最小复现得到：

| 原始词汇 | 目前直接输入策略后的行为 |
|---|---|
| `1-2°C / 2-4°F` | 不能匹配已有温差类别，容忍区间落为 `(0,0)` |
| `Very likely- I would be happy to adjust my usage` | 长文本未匹配 `very_likely`，使用默认 0.3 |
| `I dont know` | 未识别为未知，来源仍标为 survey，未给先验替代标记 |

真实时段字段含时间范围后缀，预测表使用扁平概率列，均需要到 profile 的明确转换。预测时段类别 `rarely_never` 也缺显式映射。已有 M3 调查字段子集导出保留源值，可作为适配输入，不能替代上述规范化。

定位：`behavior/survey_feedback/profiles.py:47`、`:237`，`parameters/behavior/survey_feedback.py:393`，以及 `behavior/adapters/build_derived.py:49`、`:190`。

### DR 提议幅度尚未约束居民执行幅度

当前策略从居民容忍类别抽样，尚未使用 `DRSpec.offered_delta_K`。研究前需明确“运营方提议—居民容忍—实际调整”之间的关系，并增加边界测试。这决定不同 DR 强度实验的解释。

## 真实数据研究需要补齐什么

真实轨迹覆盖 984 户、一天 96 个时段。合并属性表有 985 户；使用现有严格热参数映射器，849 户能够构造参数，125 户缺面积、11 户缺比热容量。与轨迹交集为 848 户，再排除总负荷缺失家庭后为 847 户。该交集仍需审查能源载体、效率、容量和建筑到家庭尺度，最终 cohort 由审计决定。

当前可构造家庭的 C/UA 时间常数约 39–259 小时，中位约 66 小时。第一批研究需要预热与初态收敛检查，记录活动轨迹重复铺展假设，并保留事件后的恢复期。

`data/local/derived/entity_crosswalk.csv` 已重新验证：5 个绑定源文件 hash 全部匹配，985 行通过、0 失败，四个身份字段均唯一。当前研究可以直接复用。旧数据 ID 差异是阶段性问题，后续统一 ID 进入公共接口。故障测试的 derived fixture 含故意错误数据，应与研究样本分开。

现有 benchmark 主要循环 policy arms，摘要包含总 HVAC 能耗、期末舒适累计量和动作数量。研究任务仍需外层实验编排、家庭与事件指标、DR/noDR 配对、多随机重复，以及新 trace 的绘图脚本。现有 `unmet_totals_K` 是逐步温差求和，科学分析应按真实时长积分并使用正确单位。

策略画像与舒适评价目前从配置的不同位置初始化。研究构建器应从同一冻结画像同时填充 `policy.profiles` 和 `scenario.persons`，并检查一致性。

## 可以产出的初步结果

完成上述修复后，先做少量家庭冬季配对运行，能够回答：

1. 不舒适在何时触发调温，温度与功率随后怎样变化，设备能力如何限制结果。
2. DR 事件期间削减多少热量和各载体能耗，恢复反弹消耗多少，舒适损失和退出率如何变化。
3. 固定末端、比例末端、迟滞末端与理想跟踪下，上述结果对控制结构和行为先验有多敏感。

这些是条件于已有活动轨迹和声明先验的机制研究。完整随机活动生成器尚待交付，当前可以先分析温控随机性；未来加入多套活动轨迹后再区分活动与温控的不确定性。

## 检查方法与复现证据

执行环境：Windows PowerShell 发起，实际运行在 WSL Ubuntu；解释器 `/home/zhang/llm_abm/.venv/bin/python`，JAX 设置 CPU。本次定向运行 `tests/behavior/survey_feedback` 得到 **86 passed**。两户无 DR 与有 DR 配置均完成；DR 的上述故障由完整调用输出核实。问卷策略源码在本次检查前后 hash 一致，主项目版本和精确运行命令保存在 verification.json。M6 同时存在活动修改，因此后续修复应以最新工作树重新复现。

证据目录：`/home/zhang/llm_abm/outputs/parameterized_readiness_2026-10-12/`。

- `verification.json`、`pytest.log`、`pytest.xml`：版本、源码 hash 和定向测试。
- `no_dr.yaml`、`with_dr.yaml`：两份独立配置。
- `runs/synthetic-no_dr/`、`runs/synthetic-with_dr/`：完整观察、决定、控制、物理与反馈。
- `smoke_summary.json`：动作类别与仲裁结果计数。
- `data_readiness.json`：真实数据覆盖与热参数映射检查。

本地 WSL Bash 读取：

```bash
cd /home/zhang/llm_abm
less docs/reviews/REVIEW_2026-10-12_PARAMETERIZED_READINESS.md
```

新任务说明：`/home/zhang/llm_abm/docs/handoff/11_PARAMETERIZED_STUDY_PROMPT.md`。Windows 中同名文件仅作便于预览的小文档副本，WSL 文件为后续维护依据。
