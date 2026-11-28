# SWE-2 第五轮定向复验：离线修复通过

日期：2026-10-12。主项目c105cf2，vendor e3479ee。

**结论：accepted（本轮R4修复与离线回归范围）。R4-01、R4-02均通过独立复验，可以关闭。本轮范围内未发现新的阻断问题。**

此前已关闭项的定向回归也通过。可以将本报告固定的提交组合作为下一阶段的已核验离线基线。真实模型调用、部署和外部科学验证仍按各自范围另行验收。

## R4-01：记忆事件索引身份——通过

使用真实StreamMemory写入同文的三次事件：08:00 activity、08:05 activity、08:10 cognition。

- 保留3个stream节点和3个独立索引。
- 两条activity按各自时间可检索，cognition独立可检索；时间筛选返回正确事件。
- 另一居民无法检索该虚构记忆，人物隔离成立。
- 对同一事件重复重建两次，索引ID、payload和数量保持一致。
- snapshot恢复两次后，仍为3条索引，ID和payload与原状态一致。
- 真实KVMemory的两个同文键具有两个独立ID；分别更新内容后，ID稳定、数量仍为2、各键内容正确。

实现依据：`/home/zhang/llm_abm/vendor/agentsociety_v1/packages/agentsociety/agentsociety/vectorstore/vectorstore.py:104`使用显式文档身份；`/home/zhang/llm_abm/vendor/agentsociety_v1/packages/agentsociety/agentsociety/memory/memory.py:360`以持久stream节点身份写入；KV写路径使用键身份；`/home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_runtime.py:2059`恢复时使用相同身份。

证据：验收目录as1_review/identity_results.json、memory_identity_probe.py。

## R4-02：manifest输入hash——通过

从非项目cwd调用真实benchmark入口，复跑相对weather.epw和trace.csv原反例：

- 两个运行均completed。
- 冻结配置指向实际绝对输入路径。
- manifest以实际解析路径为键，分别记录洛桑EPW的完整SHA256（fbfbd309…）和rand48轨迹SHA256（75dcc00c…），与实际文件逐字节计算的hash相同。
- 异政策LLM/survey两臂中途恢复均rc=0并保持对应政策；相对persona路径冻结与恢复仍成功。
- 交付运行中的EPW、轨迹、真实/虚构persona输入hash均与实际文件一致。纯虚构常量输入配置没有外部文件，允许空input_hashes。
- 全量回归覆盖相对、绝对、@root路径以及声明输入不存在时显式报错。

实现依据：`/home/zhang/llm_abm/src/urban_energy/simulation/cli.py:33`起的manifest生成明确接收输入解析基准并计算已声明source/EPW/persona的hash；benchmark传递实际原配置目录与仓库根。

证据：验收目录manifest_probe.py、manifest_review/results.json、identity_review/results.json、final-checks.json。

## 无回归证据

- **全量466 passed，0 failed，0 skipped，6项既有依赖弃用警告，46.79秒。**
- **8个交付run配置全部完成**：AS1活动源12步、AS1 mock12步、EPW96步、问卷72步、归档48小时576步、LLM mock24步、synthetic_closed_loop72步、synthetic12步；各运行能量平衡违规计数为0。
- preflight：17 ok / 0 failed。
- 相同声明种子、改变ambient RNG的两个2小时AS1运行，24帧JSON内容一致。
- 已有plan和非空记忆的6步checkpoint恢复后，完整24帧与不中断运行一致；记忆sentinel检索文本一致。
- 700秒事件切分后的Frame/Observation/StepResult tick均为0至5；既有套件继续覆盖四通道身份一致性。
- 共同画像与问卷replicate ID保持一致，异政策及相对路径恢复无回退。

## 本次通过的适用边界

通过范围为当前离线替身、已声明配置与相关确定性检查。尚未执行：真实live-smoke、GPU规模性能、RCP/容器、外部参考工况对照，以及已约定延期的夏季完整控制。

精确恢复结论使用包含完整RNG状态的新格式checkpoint。旧checkpoint缺RNG时维持带warning和notes的兼容恢复，随机连续性未保留，不计入精确恢复通过范围。未显式提供document_ids的调用方保持此前内容定名语义，本轮未扩大其功能范围。

本轮没有重新执行全新环境安装，也没有修改正式实现、vendor、依赖或原始数据。项目进度表仍由实现协调者维护；本报告是本轮独立验收结论。

## 固定版本与证据

主项目：`c105cf28e5a046df75583b8f0b51d3d6e4d15b32`。
AS1 vendor：`e3479ee27e2d35195c55ad18a89bb275ad1249ba`。

开始时源码和vendor无未提交修改；主项目保留两份未跟踪的既有Codex报告ROUND3/ROUND4。本轮随后新增本验收报告和隔离输出，未覆盖已有报告。

执行入口为Windows PowerShell，实际检查和测试均在WSL Ubuntu/Linux中执行，解释器为 `/home/zhang/llm_abm/.venv/bin/python`，Python3.12.3；JAX显式CPU。源码从固定提交导出，复用现有Linux依赖。

验收目录：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_c105cf2`。

- verification.json、final-checks.json：版本、工作树、测试计数及输入hash核对。
- pytest.xml、tests.log：全量测试。
- cli-results.json、preflight.json：完整命令、8个run配置和自检。
- manifest_review、identity_review：原manifest反例、冻结配置及恢复。
- as1_review：独立stream/KV身份、重复重建、居民隔离、随机流和非空恢复结果。

本地WSL Bash复现：

```bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-12_c105cf2/source
export PYTHONPATH="$PWD/src"
export URBAN_ENERGY_ROOT="$PWD"
export PYTHONDONTWRITEBYTECODE=1
export JAX_PLATFORMS=cpu
/home/zhang/llm_abm/.venv/bin/python -m pytest tests/ -q -ra -p no:cacheprovider
/home/zhang/llm_abm/.venv/bin/python ../manifest_probe.py
/home/zhang/llm_abm/.venv/bin/python ../identity_probe.py
/home/zhang/llm_abm/.venv/bin/python ../as1_review/memory_identity_probe.py
/home/zhang/llm_abm/.venv/bin/python ../as1_review/independent_as1_activity.py
```

独立probe退出0表示完成证据采集；对应results字段及本报告给出验收判断。
