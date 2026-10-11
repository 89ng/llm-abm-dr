# Windows 到 WSL 的手动文件准备

新开发项目放在本地 WSL Ubuntu 的 `/home/zhang/llm_abm`。复制材料后保留现有Windows目录，便于回查论文和旧结果。WSL中的虚拟环境、源码checkout和频繁写入的运行结果放Linux文件系统，不放在挂载的switchdrive目录中。

## 路径对应

| 用途 | 路径 |
|---|---|
| 当前Windows材料根目录 | `C:\Users\zhang\switchdrive\Institution\llm_abm` |
| 当前交接包 | `C:\Users\zhang\switchdrive\Institution\llm_abm\handoff_swe2` |
| 拟建WSL项目 | `/home/zhang/llm_abm` |
| Windows访问拟建项目 | `\\wsl.localhost\Ubuntu\home\zhang\llm_abm` |
| RCP存储及容器路径 | 部署阶段另行确认，不能复用以上地址 |

Ubuntu是这里的发行版示例，先核对实际名字；已有同名项目时先检查其内容，不覆盖。项目目前位于Windows文件系统，打开WSL终端不会自动把它变成Linux项目。

## 第一步 创建空目标并放入指南

Windows PowerShell：

~~~powershell
wsl --list --verbose
# 若发行版确为Ubuntu且用户名为zhang
wsl -d Ubuntu -- mkdir -p /home/zhang/llm_abm/docs/handoff
~~~

复制此交接包的内容到 `\\wsl.localhost\Ubuntu\home\zhang\llm_abm\docs\handoff`。文件管理器可直接打开该UNC目录。只放文档到docs/handoff，原始数据按下一步放到data/local。

WSL文件的权威位置是 `/home/zhang/llm_abm/docs/handoff`。Windows UNC是同一目录的访问方式，不是第二份数据。Linux路径中不要写 `/wsl.localhost/...`。

## 第二步 必要材料

[文件清单](file_manifest.csv) 列出每个文件的源相对路径、目标相对路径、大小、SHA256和使用模块。源相对路径相对于上面的Windows材料根；目标相对路径相对于新WSL项目根。

第一轮复制 `required_local` 和 `reference` 两组，共26个文件、约113.67MiB。仓库git clone不包含在这个体积里。

| 材料 | Windows根目录下的位置 | WSL项目中的目的地 |
|---|---|---|
| 小轨迹轻量版 | `rand48.csv` | `data/local/raw/traces/rand48.csv` |
| 16 24 48小时详细轨迹 | `Small Simulation/result16h.csv`、`result24h.csv`、`result48h.csv` | `data/local/raw/traces/` |
| 调查与家庭参数 | `geospatial_explore/data_survey_for_llm.csv`、两个household CSV | `data/local/raw/households/` |
| 15分钟行为输入 | `geospatial_explore/hvac_flexibility_15min_dataset.csv` | `data/local/raw/households/` |
| 调查匹配agent资料 | `geospatial_explore/outputs/agents.json` | `data/local/raw/personas/agents.json` |
| AS1人物资料 | `analysis_repos/hailan-agentsociety/Baseline_test/agentsV3.json`和`profile_baseline.json` | `data/local/raw/personas/` |
| AS1当前地图 | `analysis_repos/hailan-agentsociety/data/map_with_poi_fixed2.pb` | `data/local/raw/maps/` |
| EPW气象 | `geospatial_explore/CHE_VD_Lausanne.Intl.AP.067100_TMYx/`内的epw | `data/local/raw/weather/` |
| 旧脚本与说明 | manifest中的5个scripts和2个docs | `references/legacy/` |
| 项目依据 | Brief Guide实际名为`Breif Guide.docx`、会议纪要、更新版项目描述、论文tex/bib/pdf | `references/project/` |

rand48根目录版和geospatial副本字节相同，只复制前者。详细result文件虽然名字相近，须按不同source_run_id管理的归档轨迹处理，不作拼接。

地图和AS1人物资料也存在于git仓库，但独立data/local副本用于固定输入hash；后续实验明确使用哪个路径，避免随源码更新悄悄替换数据。

## 可选材料

- `optional_local` 约18.56MiB：三个thoughts文件和旧HVAC结果，用于本地诊断。
- `optional_large` 约339.13MiB：完整QBuildings两张区域表、HERUS两张表。只有重做空间匹配或扩大人口源时再复制。
- 第一轮不需要375MB的Lausanne GIS ZIP、多个压缩包副本、旧HTML图、node_modules、虚拟环境和所有缓存。
- 地图`.pb.cache`可重建；Linux城市模拟器不在仓库，由M0取得正确平台版本，不能搬入其他系统二进制。

## 可选的按清单复制方式

以下Windows PowerShell由你在准备目标后执行。只复制required_local和reference；验证源hash和目标hash，遇到已有但内容不同的目标就停止，不删除或覆盖它。

~~~powershell
$sourceRoot = 'C:\Users\zhang\switchdrive\Institution\llm_abm'
$targetRoot = '\\wsl.localhost\Ubuntu\home\zhang\llm_abm'
$manifestPath = Join-Path $sourceRoot 'handoff_swe2\file_manifest.csv'
$selected = Import-Csv -LiteralPath $manifestPath | Where-Object { $_.group -in @('required_local','reference') }
foreach ($entry in $selected) {
    $src = Join-Path $sourceRoot $entry.source_relative
    $dst = Join-Path $targetRoot $entry.target_relative
    if (-not (Test-Path -LiteralPath $src -PathType Leaf)) { throw "Missing source: $src" }
    if ((Get-FileHash -LiteralPath $src -Algorithm SHA256).Hash -ne $entry.sha256) { throw "Source changed: $src" }
    if (Test-Path -LiteralPath $dst) {
        if ((Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash -ne $entry.sha256) { throw "Different target exists: $dst" }
        continue
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst) | Out-Null
    Copy-Item -LiteralPath $src -Destination $dst
    if ((Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash -ne $entry.sha256) { throw "Copy verification failed: $dst" }
}
~~~

如源文件已更新，不应绕过hash校验；让M0/M3更新输入版本和manifest。复制后在本地WSL Bash检查：

~~~bash
cd /home/zhang/llm_abm
find docs/handoff -maxdepth 2 -type f
ls -lh data/local/raw/households/hvac_flexibility_15min_dataset.csv
~~~

这一步只放入材料，Python依赖、源码fork和运行环境交给M0。

## 仓库安排

M0从固定Git提交重新clone，避免把Windows checkout、失效Mac symlink和旧环境一起复制过去。活跃AS1放vendor/agentsociety_v1，AS2参考放references/agentsociety2。若网络受限，现有analysis_repos可用作离线来源，但仍由M0核验commit、平台和symlink。

M0需要你提供新项目及AS1 fork的远程仓库地址/访问方式。密钥通过各环境的secret设置，不能写进任务提示或源码。RCP账号、project、registry、存储和资源池可等M5部署时再配置，不阻塞离线开发。

## 手动给各 SWE 2 的材料

每个智能体都得到完整文档包和自己的任务提示；共享代码仓库使用各自分支/checkout。

| 工作包 | 可先直接提供 | 后续按需提供 |
|---|---|---|
| M0 | 文档、公开仓库、虚构examples | 本地数据检查输出、受控raw路径、远程仓库位置 |
| M1 | 文档、已清理的AS1源码、虚构persona/观测与mock API | 允许共享的小量脱敏persona；真实API预算与secret由环境注入 |
| M2 | 文档、虚构天气/热参数/行为fixture | 15至25户必要热参数、匿名占用/负荷片段 |
| M3 | 文档、数据字段和质量统计 | 在本地或获授权环境处理raw，输出审阅过的派生fixture |
| M4 | 文档、问卷类别词汇、虚构trait与舒适场景 | 允许共享的问卷必要类别/概率，不需要地址、传记或thoughts |
| M5 | 已合并代码、统一fixtures、验收结果 | 全量本地/RCP数据与实际资源信息 |

外部Devin不能自动看到你WSL的文件。文档ZIP不包含原始调查数据；可以先用虚构examples启动开发。需要真实样本时，由M3在本地导出最小派生包，经你检查后手动提供。导出只保留必要数值和替代ID，去掉地址、坐标、原EGID、自由文本传记与thoughts。

## 团队后续资料

当前ID差异只在归档兼容层处理；新参数化模拟输出将采用团队统一ID。你与同事对齐后提供ID命名空间和字段规范即可，开发主线不需要永久维护两套编号。

后续还需明确total_kw组成及共用电器分摊、问卷change_time原题含义、行为生成器逐步反馈和checkpoint能力。缺少这些资料时，先用明确情景参数和survey_feedback_v0完成可审计闭环，不把假设写成数据事实。

[微软WSL文件系统说明](https://learn.microsoft.com/en-us/windows/wsl/filesystems)支持将Linux工具的活跃项目放在WSL文件系统中。上传RCP时由M5记录本地、远程存储和容器路径映射。
