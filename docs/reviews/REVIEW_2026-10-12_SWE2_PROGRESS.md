# SWE-2 实际完成情况核查（2026-10-12）

本记录帮助项目负责人判断：当前实现可以做什么，以及完整住宅居民能源闭环还差哪些交付。

**结论：离线核心已实现并通过本轮回归；完整项目仍需收尾。总体交付判定为 needs_fixes。** 当前适合进入分模块独立验收和小规模离线实验调试。完整 LLM 居民对照实验需要先接通 AS1 在线活动规划、实际天气与实验配置，并完成受控真实模型运行。此次为完成度核查和定向复跑，正式逐项科学验收仍待开展。

## 已经完成到什么程度

| 工作包 | 已有实现与本轮证据 | 当前判断 |
|---|---|---|
| M0 环境/契约 | WSL Python 环境、公共契约、固定源码和离线自检；preflight 17/0 | 基线可用；未重新执行干净环境安装 |
| M1 LLM | 请求客户端、并发/超时/重试、原版 persona 透传、温控策略、AS1 局部修正；两人 HTTP mock 经 M5 驱动物理和舒适反馈 | 温控组件可用；完整 AS1 居民链待接线 |
| M2 热物理 | 1R1C、可选 2R2C、四设备模式、载能核算、公共舒适评价和 JAX 数值对照 | 离线物理核心可用；GPU、规模性能与外部模型对照待执行 |
| M3 数据/回放 | legacy/canonical ID、轨迹与15分钟输入、EPW适配、重采样、重复/乱序和恢复检查 | adapter 已实现；EPW尚未接入主闭环 |
| M4 问卷策略 | 无DR主动调温、hazard、延迟/cooldown、DR接受/撤回/恢复、RNG和状态恢复 | 初版舒适反馈子模型可用；实际人群参数校准与完整随机活动生成器仍待后续 |
| M5 集成 | 共享物理闭环、动作仲裁、checkpoint/resume、replay和benchmark CLI | 离线集成已有实证；总体仍为 in_progress |

全部模块当前均未在项目状态表中标为 codex_approved。SWE-2 已完成两路内部检查及修复轮次；本次没有向其发送新指令或修改实现。

## 本轮独立复跑

固定主项目提交：`e694fc76b05ca4c236456ea13a62f1d9aa27a983`。
AS1 修正版本：`8213c1719b9bc8cf83ee65d80f3f3e0db00de14f`。
检查起止时主工作树干净；本记录随后作为独立 review 文件新增。

执行器为 Windows PowerShell，经 wsl.exe 进入 Ubuntu；实际安装环境与测试解释器均为 Linux：`/home/zhang/llm_abm/.venv/bin/python`，Python 3.12.3。代码由固定提交导出到验收目录，原始数据仅供读取。共享现有依赖环境；JAX 本轮显式使用 CPU。未安装依赖、未调用付费API、未启动GPU或RCP任务。

- 全量现有测试：**408 passed，0 failed，0 skipped，6 warnings，32.32秒**。警告来自依赖弃用提示。
- 本地数据 preflight：**17 ok / 0 failed**。
- 单户问卷策略闭环：6小时、72步，completed，能量平衡违规计数0。
- 两人LLM mock闭环：2小时、24步，completed，能量平衡违规计数0；固定mock动作仅验证线路。
- 10户归档活动＋问卷策略＋M2物理：**48小时、576步**，completed，能量平衡违规计数0。活动来自rand48，建筑、天气和画像仍使用显式示例设置。
- fast/paced 回放：各提交576帧；输出字节完全一致。
- 两人LLM mock与survey策略的配对benchmark入口：两臂均完成24步，输出能耗、舒适度时和动作统计。此处验证入口和汇总可运行；政策行为优劣、固定动作公平性及真实预测性能另行评价。
- 随附 `survey_synthetic_closed_loop.yaml`：**退出码1**，缺少WCC末端 emitter 参数，详见下文。
- `run --mode live-smoke`：**退出码2**，入口仍返回未实现提示。

现有套件包括解析/能量、设备差异、舒适参考、hazard/DR、调用故障、回放与恢复检查。测试通过覆盖其实际断言范围；验收矩阵全部必要项尚待逐项签署。

## 影响完整交付的具体缺口

### 1. AS1 在线活动规划尚未接入主闭环

`src/urban_energy/simulation/sources.py:119` 的工厂支持 constant、archived_trace 和 hvac15min；主runner直接调用LLM温控策略。`behavior/llm/as1_bridge.py:66`、`:99` 的状态/动作桥接函数没有src运行调用方。vendor舒适hook已实现，但绑定测试使用stub，尚缺真实AS1活动规划、hook和M5单一时钟的完整运行。

现有两人小传出站测试覆盖虚构fixture与HTTP mock。真实 `agentsV3.json` 居民经完整AS1链路的小规模验证仍需补上，按D15保持原版小传。

### 2. 天气与实际实验配置仍需接线

`src/urban_energy/simulation/runner.py:375` 遇到 `scenario.weather.epw_path` 会抛出 NotImplementedError；当前闭环仅采用恒定天气。EPW解析器已有组件测试，运行级集成待完成。

48小时归档演示使用真实活动与占用，同时使用明确标记的示例建筑参数、恒定天气和scenario画像。进入实际家庭比较前需把经审核的建筑、天气和共同画像接入同一配置，并保留来源与质量状态。

### 3. 一个交付示例配置尚未适配新入口

触发方式（本地WSL Bash，验收快照中）：

```bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-12_e694fc7/source
PYTHONPATH="$PWD/src" URBAN_ENERGY_ROOT="$PWD" /home/zhang/llm_abm/.venv/bin/python -m urban_energy run --config configs/survey_synthetic_closed_loop.yaml --mode offline
```

实际错误：`h001: WCC terminal modes require emitter params`。该配置还将画像和参数放在顶层 `policy:`，而 `simulation/runner.py:660` 仅读取 `closed_loop:`，实际加载 wiring 为空。需同步示例的WCC设备参数、profiles和policy接线，再增加该交付配置的运行检查。此问题属于配置/集成收尾，已有四控制器单元及闭环测试均通过。

### 4. 真实模型与部署尚未交付

`src/urban_energy/__main__.py:61` 附近的live-smoke入口仍返回未实现。客户端存在endpoint配置能力；需补齐明确模型、密钥环境变量、预算和人数/步数限制的正式入口，并验证真实调用。

本轮未发现新的可交付容器/RCP模板、RCP运行证据或GPU规模性能报告。当前主runner固定创建CPU ThermalBackend，JAX是独立后端及性能函数。Modelica/BOPTEST等选定外部参考工况对照也未见报告。夏季完整控制与扩展动作按D12/D13已延期，应按约定阶段处理。

### 5. 交付文档需要同步

`docs/INSTALL.md` 仍描述offline走M0 mock，实际已改为真实闭环；M0 mock现在由offline-mock选择。状态表M5下一步仍写replay/benchmark CLI，而两项已实现。应补充当前运行指南、各验收项证据、受支持的恢复范围和完整实验指标；本轮先保留原状态表给实现协调者更新。

## 下一轮交付与复验顺序

1. 修复上述随附配置并同步安装/运行文档，提供可直接运行的离线配置集合。
2. 接通AS1在线活动、温控hook与M5时钟；用真实原版小传、离线捕获出站请求先验证完整调用链。
3. 接入EPW及审核后的家庭/画像配置，完成固定动作公平性、四模式×两政策、恢复及预热/反弹评价矩阵。
4. 再按明确模型预算和资源参数开展真实API小试、GPU性能、headless容器与RCP验证。

## 证据位置与复现

权威项目：`/home/zhang/llm_abm`。
验收目录：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_e694fc7`。

- `verification.json`：固定提交、AS1版本和解释器。
- `tests.log`、`pytest.xml`：完整现有测试结果。
- `preflight.json`、`preflight.log`：离线输入和来源检查。
- `cli-results.json`：各入口的完整命令、退出码和结果；逐项日志同目录。
- `config-probe.json`：随附配置的接线字段检查。
- `final-checks.json`：测试计数及fast/paced一致性hash。
- `source/outputs/`：本轮独立运行轨迹、状态和checkpoint。

本地WSL Bash复跑现有测试：

```bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-12_e694fc7/source
PYTHONPATH="$PWD/src" URBAN_ENERGY_ROOT="$PWD" PYTHONDONTWRITEBYTECODE=1 JAX_PLATFORMS=cpu /home/zhang/llm_abm/.venv/bin/python -m pytest tests/ -q -ra -p no:cacheprovider
```
