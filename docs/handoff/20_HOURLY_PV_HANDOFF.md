# 逐时屋顶光伏模拟交接

接手家庭用能与需求响应（DR）研究时，可以直接调用 `urban_energy.pv`，为所选建筑生成**逐时交流侧光伏发电**。HERUS 的 REAL 决定哪栋楼在何时采用光伏，Sonnendach 提供屋面，洛桑 EPW 典型气象年提供逐时辐照。下游将发电与同一电表边界内的负荷按时刻对齐，即可比较有／无 DR 的购电和光伏自用。

最短的复现路线是用下方样例跑一栋楼。EGID `101083251` 在 2025 年应生成 **8,760 行、10,187.22 kWh 交流电量**。这是按登记装机和典型天气得到的模拟基准。项目权威目录为 `/home/zhang/llm_abm`；文中相对路径均从这里起算。

## 1. 运行同一栋楼的两个入口

已有专用环境位于 `outputs/pv_standalone_runtime/.venv`。以下整段可在**本地 WSL Bash** 运行。它为本次运行创建独立目录，最后比较两个入口的逐时结果。

~~~bash
cd /home/zhang/llm_abm
PV_PY=outputs/pv_standalone_runtime/.venv/bin/python
EPW=data/local/raw/weather/CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw
SNAPSHOT='HERUS_ABM_data/Urban Twin HERUS ABM output/growth_1pct/buildings_2050_M1M2M3.csv'
RUN_DIR=$(mktemp -d)

# 已知建筑清单与装机
"$PV_PY" -m urban_energy.pv --epw "$EPW" --year 2025 \
  --roofs examples/pv/roofs.csv --stock examples/pv/stock.csv \
  --output-dir "$RUN_DIR/stock"

# 同一栋楼，采用状态从 REAL 的指定情景与种子读取
"$PV_PY" -m urban_energy.pv --epw "$EPW" --year 2025 \
  --roofs examples/pv/roofs.csv --real-snapshot "$SNAPSHOT" --seed 20000 \
  --ids-file examples/pv/ids.csv --system-overrides examples/pv/real_systems.csv \
  --output-dir "$RUN_DIR/real"

cmp "$RUN_DIR/stock/hourly.csv" "$RUN_DIR/real/hourly.csv"
cat "$RUN_DIR/real/summary.csv"
~~~

新检出环境可用 Python 3.11 或更高版本创建并激活虚拟环境，在仓库根执行 `python -m pip install -e '.[pv,dev]'`，再将上例的 `PV_PY` 设为 `python`。样例屋面和规模表在 `examples/pv/`；EPW、REAL 快照和已跑结果是本工作区的数据。

## 2. 命令行输入与关联键

每次运行指定 `--epw`、`--year`、`--roofs` 和新的 `--output-dir`，并从下表前两行选择一个状态来源。CSV 支持逗号或分号分隔，数值使用小数点。楼栋和屋面的标识按字符串传递，以保留合成楼编号。

| 输入 | 字段或参数 | 使用方式 |
|---|---|---|
| 建筑清单 `--stock` | 必填 `egid, active`；选填 `installed_kwp, coverage_fraction, roof_egid` | 每栋一行；`active` 接受 true/false 或 1/0，描述整个目标年。 |
| REAL 快照 `--real-snapshot` | 读取 `seed, egid, pv_adoptionYear`；同时指定 `--seed` | 文件路径决定增长情景和技术采用模型，种子选择一次重复。按采用年重建 2025–2050 年内的状态。 |
| 选楼与定容 | `--ids-file` 只需 `egid`；REAL 的 `--system-overrides` 以 `egid` 关联 `installed_kwp, coverage_fraction, roof_egid` 中所需字段 | 前者限定样本，后者补装机或指定代理屋面。批量跑多个情景时分别保存各次输出。 |
| Sonnendach 屋面 `--roofs` | `GWR_EGID, DF_UID, FLAECHE, KLASSE, NEIGUNG, AUSRICHTUNG` | 楼栋键用 `roof_egid`，缺省用目标楼的 `egid`；`DF_UID` 是屋面键。面积单位 m²，坡度与朝向单位 °。保留等级 3–5。 |
| 可选月辐照 `--monthly-radiation` | `DF_UID, MONAT, MSTRAHLUNG_MONAT` | 每个入选屋面给齐 1–12 月的长期平均辐照，单位 kWh/m²/月。对应官方表 `SOLKAT_CH_DACH_MONAT`。在线地图的最近十二个月估计与气候平均月值口径不同。[官方字段定义，表 4](https://pubdb.bfe.admin.ch/de/publication/download/9665#page=14) |

REAL 时间按季度起点解释。值 `0` 表示从未采用；`2025.0` 按 2025 年 1 月 1 日起生效，包含年初已有和首季采用两种情况；`2031.25` 对应 2031 年 4 月 1 日。已建成但未投运的楼在相应小时输出零。晚于目标年建成的 `SYNB_<年份>_…` 楼栋从该年样本剔除。已投运楼若缺适宜屋面或定容依据，命令报错；开启月校准时也会检查重复与缺失月份。全部所选楼成功后才发布三个结果文件。

## 3. 计算口径与可调参数

每小时先用 pvlib 的经典 Perez 模型算各屋面斜面总辐照，再按各面承载的直流装机换算交流功率，最后应用投运时间。Sonnendach 的正南为 0°，朝西为正；引擎用 `(AUSRICHTUNG + 180) % 360` 转为 pvlib 朝向。全体楼栋采用 EPW 站点的太阳位置和天气，地面反照率为 0.25。

- **有登记容量**时，`installed_kwp`（直流峰值 kW）优先。容量按适宜屋面面积占比拆到各面。此时改变组件效率会改变反推的铺设面积，逐时功率在相同辐照和性能比下保持一致。若等效覆盖率超过 1，结果保留原容量，可据此复查登记或屋面匹配。
- **以屋面定容**时，逐栋 `coverage_fraction` 优先于全局 `--coverage`。覆盖率的分母是 3–5 级屋面总面积。按标准辐照 1 kW/m²，直流装机 kWp 等于适宜面积 × 覆盖率 × 组件效率。覆盖率由情景显式给出；`--module-efficiency` 默认 0.20，`--performance-ratio` 默认 0.80。交流功率采用常数性能比，当前模型没有逆变器削顶曲线。
- **校准**发生在辐照层。提供月表时，每片屋面的逐时辐照在各月内按比例缩放至月目标，然后再应用装机和性能比。这样覆盖率变化能传到最终电量，年中投运也只计投运后的小时。局部遮挡对月总量的影响由参考月值带入，具体时刻的遮挡形状仍取决于逐时模型。
- **时间轴**使用 EPW 固定当地标准时间（洛桑样例全年 UTC+01:00）。EPW 小时字段为 1–24、分钟为 0，太阳位置取区间中点，输出时间戳标记区间起点。目标年为闰年且源文件整天缺少 2 月 29 日时，沿用 2 月 28 日辐照并重算当天太阳位置。

## 4. 在 Python 中调用与读取输出

在同一 EPW 和目标年内复用一次 `prepare_weather` 的返回对象。下面是**本地 WSL 中的 Python** 示例，工作目录为项目根，使用与命令行相同的 PV 环境。

~~~python
from urban_energy.pv import RoofPlane, prepare_weather, simulate_building

weather = prepare_weather(
    "data/local/raw/weather/CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw", 2025
)
roof = RoofPlane(area_m2=79.2413323089, tilt_deg=37,
                 azimuth_deg=22, suitability_class=5)
pv = simulate_building(weather, [roof], active=True, installed_kwp=8.36)
print(pv["ac_kwh"].sum(), pv.attrs["coverage_fraction"])
~~~

`simulate_building` 的关键字参数为 `active`、`installed_kwp`、`coverage_fraction`、`module_efficiency`、`performance_ratio`、`calibrate_monthly`、`activated_at`。Python 调用方自行关联建筑、屋面和投运日期；启用月校准时，将 12 个一月至十二月的目标值按序传给各 `RoofPlane` 的 `monthly_radiation`。返回 pandas DataFrame，索引名为 `timestamp`，`attrs` 另含定容来源、装机、覆盖率和适宜面积。

| 命令行输出 | 下游读取约定 |
|---|---|
| `hourly.csv` | 每个 `egid, timestamp` 一行。正值 `ac_kw` 表示该小时平均交流发电功率，`ac_kwh` 表示该小时发电量。常年每栋 8,760 行，闰年 8,784 行。 |
| `summary.csv` | 每栋一行。包含 `egid, year, active, activated_at, roof_egid, suitable_area_m2, installed_kwp, coverage_fraction, capacity_source, annual_ac_kwh`。`capacity_source` 取 `measured`（使用提供的容量）、`roof_coverage`（由面积推算）或 `inactive`。 |
| `settings.json` | 保存输入路径、目标年、REAL 种子、全局参数、辐照来源、时间约定及 pvlib 版本。联跑应把该文件与对应负荷情景一起保留。 |

**接到负荷与 DR 时**，用楼栋键和带偏移的区间起点对齐，在同一气象、装机和电表边界下给有／无 DR 两臂使用同一条发电曲线。若要与 15 分钟负荷比较，可按小时内恒功率近似处理。四个时段各沿用 `ac_kw`，各计 `ac_kw × 0.25` kWh。公寓楼先约定共享屋顶发电的电表范围，每栋发电只计一次。无储能时，逐时段自用量取同表发电与用电的较小值，再汇总计算自用率、自足率。负荷、储能、购售电与这些指标均由下游负责。

## 5. 验收与下一批数据

| 可复验项目 | 已知结果或预期 |
|---|---|
| 2025 洛桑样例 | 2 个屋面中 1 个达等级要求，适宜面积 79.2413 m²。登记的 8.36 kW 按直流峰值解释，等效覆盖率 52.75%。采用 EPW 原始辐照时，年交流发电 **10,187.22 kWh**，最大小时平均功率 **6.943 kW**。Sonnendach 给出的 20,514 kWh/年对应铺满适宜屋面的技术潜力，和这套已定容系统的发电量分别记录。 |
| 自动测试 | 在项目根的本地 WSL Bash 执行 `outputs/pv_standalone_runtime/.venv/bin/python -m pytest -q tests/pv tests/data/test_epw.py`。覆盖屋面筛选与朝向、无光伏、定容优先级、月度守恒、投运前置零、闰日及失败输出。 |
| 独立复算证据 | `outputs/pv_standalone_validation/` 下有 `stock_2025/`、`real_2025/` 及 `check_physics.py`、`check_cli.py`。两个真实入口对同一 EGID 的逐时结果逐字节一致。月校准用受控目标值检验守恒；上述示例运行未加载官方气候月表。 |

**下次扩到 HERUS 样本时，先补齐每栋已采用光伏楼的屋面与定容依据。** 既有楼用真实 EGID 关联 Sonnendach 与登记装机；未来合成楼优先使用同一增长情景的楼栋底表和供体 EGID，或显式填写有依据的 `roof_egid`。代理只提供屋面和辐照特征，容量需按目标建筑另给。待 HERUS 提供新增系统的 kWp 或覆盖率规则，可更新规模表或情景参数，复跑同一接口。仓库中的两片示例屋面只覆盖上述一栋楼。

实现入口在 `src/urban_energy/pv/engine.py`（物理计算）、`src/urban_energy/pv/__main__.py`（CSV、REAL、命令行输出）与 `src/urban_energy/pv/__init__.py`（公开 Python 接口）。英文使用说明见 `docs/PV.md`。
