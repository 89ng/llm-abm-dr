# SWE-2 第四轮离线交付复验

日期：2026-10-12。主项目6a8d735，vendor a6c9617。

**结论：R3-01至R3-07的原始反例均通过独立复验，可以关闭对应问题。总体验收仍为needs_fixes，剩余两项：同文记忆事件的检索索引覆盖，以及相对输入路径的benchmark manifest缺hash。**

当前正常离线主链、声明种子的活动重现和新格式checkpoint恢复已具备本轮证据。下一轮可集中修复以下两个具体问题，保留已经通过的实现。

## 本轮验证结果

全部运行在WSL Ubuntu/Linux，使用固定源码快照和项目Linux虚拟环境；未修改实现、vendor、依赖或原始数据，未调用付费模型或启动GPU/RCP任务。

- 全量现有测试：**464 passed，0 failed，0 skipped，6 warnings，50.87秒**。
- 8个交付run配置全部完成：AS1活动12步、AS1 mock12步、EPW96步、survey72步、归档48小时576步、LLM mock24步、synthetic_closed_loop72步、synthetic12步。能量平衡违规计数均为0。
- preflight：17 ok / 0 failed。

| R3事项 | 独立复验结果 | 结论 |
|---|---|---|
| R3-01 AS1随机流与非空恢复 | 相同声明种子、不同ambient RNG的两次2小时运行，24个BehaviorFrame内容完全一致；6步后已有plan及9/15条记忆的checkpoint换新policy恢复，完整24帧与不中断运行一致 | 原反例关闭，精确恢复范围限定为包含完整RNG状态的新格式checkpoint |
| R3-02 异政策arm恢复 | 实际benchmark生成LLM与survey两臂，两步partial后分别resume，均rc=0且保持本臂政策 | 关闭 |
| R3-03 相对路径恢复 | 相对personas.json正确冻结为绝对路径，正式resume rc=0 | 原恢复反例关闭；输入hash缺口见R4-02 |
| R3-04 消息tick | 700秒事件切分后Frame/Observation/StepResult均为0,1,2,3,4,5；完整套件另覆盖Decision通道 | 闭环身份反例关闭 |
| R3-05 日期解释 | 夏季naive12:00按Zurich+02解释，实际送入物理的是EPW标准时11点；与显式+02配置结果一致；冬季及春秋DST正常 | 关闭 |
| R3-06 max_attempts | 配置2实际尝试2次后degraded，halt停止；0在创建政策前拒绝；同request_id重试及一次接受保持有效 | 关闭 |
| R3-07 资源清理 | 构造失败、reset、source.bind、天气缺失、恢复身份拒绝、正常和循环内故障均无AS1线程遗留 | 关闭 |

原先通过的共同画像、问卷replicate、时间delta/hazard、天气变更拒绝、太阳面积/缺测和非空记忆sentinel检索继续通过。恢复精度证据对应具体探针及当前支持路径，没有扩展为真实服务或所有AS1模块的验证。

## R4-01 [P2] 确定性point ID覆盖不同记忆事件的检索索引

位置：`/home/zhang/llm_abm/vendor/agentsociety_v1/packages/agentsociety/agentsociety/vectorstore/vectorstore.py:88`至`:109`。

本轮将uuid4改为uuid5，ID由collection、本批序号i和文本doc组成。真实StreamMemory.add每次传单条文档，因此i总为0。同文事件即使时间或topic不同，也得到相同ID并被upsert覆盖。

独立使用真实agent.memory.stream，在t=0和t=300各写入一次activity，在t=600写入一次cognition，三条使用相同虚构文本。结果：

- stream deque保留3个节点；
- Qdrant仅剩1个point；
- 按activity筛选检索返回Nothing；
- cognition检索只返回最后一次事件；
- snapshot/restore后仍是3节点、1索引，前两次activity不可检索。

原始节点仍在，丢失的是这些独立事件的检索入口及时间/主题可见性。这会影响反思和历史活动检索。不同居民的store仍保持隔离，本轮未发现跨人物串记忆。

建议修复：让确定性ID绑定稳定的“记忆事件身份”，例如人物命名空间与持久memory node ID，而不是只绑定文本。应同时满足不同事件不碰撞、同一事件重建/upsert幂等、跨进程和恢复后ID稳定；保持声明随机流与重现能力。

复验：同文不同时间、同文不同topic均可分别检索；恢复后各事件和索引对应不变；同一事件重复重建不增加重复索引；居民隔离与R3-01随机恢复无回归。

证据：验收目录as1_review/supplement.py、supplement_results.json中的repeated_memory/restored_repeated_memory。测试文本为虚构sentinel，未输出真人小传。

## R4-02 [P2] 相对天气/轨迹路径运行成功，但benchmark manifest缺少输入hash

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/cli.py:295`调用_write_manifest；解析与跳过逻辑在`:38`至`:52`。

冻结文件已经使用规范化的绝对路径；_write_manifest仍收到规范化之前的arm_scenario/arm，却以新effective_config.yaml目录解析相对路径。文件未在该目录找到，exists分支静默略过hash。

独立通过实际benchmark入口验证两种配置：

| 输入 | 运行 | 冻结路径 | manifest.input_hashes |
|---|---|---|---|
| 相对weather.epw | completed，rc=0 | 指向真实洛桑EPW且存在 | {} |
| 相对trace.csv | completed，rc=0 | 指向真实rand48且存在 | {} |

路径读取和此前的恢复功能已经修正；当前缺口是manifest无法单独确认此次运行消费的数据版本。输入文件通过验收目录的只读链接访问，原始数据未被修改。

建议修复：由同一份规范化有效配置同时驱动运行、manifest与恢复，或将正确的原始路径基准显式传给manifest。已声明并实际消费的输入无法记录hash时应明确报错，避免静默缺项。

复验：相对、@root、绝对天气/轨迹路径的manifest均含实际文件SHA256；配置冻结后切换cwd仍一致；恢复输入变更拒绝仍有效。可扩展检查persona等正式实验输入的来源记录，但不要扩大或重写已通过的运行流程。

证据：验收目录manifest_probe.py、manifest_review/results.json及两个benchmark产物。

## 已声明的恢复与运行边界

新格式checkpoint保存了std Python与NumPy个人随机流，当前固定活动路径的原恢复反例已通过。兼容加载缺RNG旧checkpoint时，程序会记录warning和rng_restore_notes，并以新鲜流继续。独立probe确认此时帧轨迹与不中断运行不同，因此该路径应描述为**带警告的兼容恢复，未保留随机连续性**；本轮精确恢复通过结论仅覆盖带完整RNG状态的checkpoint。

固定dt replay与闭环协调器tick分配分别沿用各自协议。当前离线替身、未覆盖的AS1模块及真实LLM retry路径继续按交付说明保留范围边界。live-smoke、GPU规模、RCP/容器、外部参考工况及约定延期的夏季控制均未执行。

## 版本、工作树和证据

主项目：6a8d7352faf2b6b72cf0ae7347a3d8050cbe90f8。
AS1：a6c96172b19a58ca7333353b922d1c7295de0c58。

检查开始时主项目存在上一轮Codex未跟踪报告 `/home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-12_SWE2_ROUND3.md`；源码无未提交修改，vendor工作树干净。该报告已保留，本轮仅新增报告与隔离证据。

执行器入口Windows PowerShell，实际命令经WSL Ubuntu/Linux；解释器 `/home/zhang/llm_abm/.venv/bin/python`，Python3.12.3。源码从固定提交导出；复用现有依赖，JAX显式CPU；未重做干净环境安装。

验收目录：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_6a8d735`。
包含verification.json、final-checks.json、pytest.xml/tests.log、cli-results.json、preflight.json，以及identity_review、temporal_review、as1_review、retry_review、weather_review、manifest_review各项反例和结果。

本地WSL Bash复现环境：

```bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-12_6a8d735/source
export PYTHONPATH="$PWD/src"
export URBAN_ENERGY_ROOT="$PWD"
export PYTHONDONTWRITEBYTECODE=1
export JAX_PLATFORMS=cpu
/home/zhang/llm_abm/.venv/bin/python -m pytest tests/ -q -ra -p no:cacheprovider
/home/zhang/llm_abm/.venv/bin/python ../identity_probe.py
/home/zhang/llm_abm/.venv/bin/python ../temporal_probe.py
/home/zhang/llm_abm/.venv/bin/python ../manifest_probe.py
/home/zhang/llm_abm/.venv/bin/python ../as1_review/independent_as1_activity.py
/home/zhang/llm_abm/.venv/bin/python ../as1_review/supplement.py
/home/zhang/llm_abm/.venv/bin/python ../retry_review/probe_retry.py
/home/zhang/llm_abm/.venv/bin/python ../retry_review/probe_cleanup.py
/home/zhang/llm_abm/.venv/bin/python ../weather_review/verify_weather.py
```

独立probe退出0表示证据采集完成；判定依据为各results/summary中的机制结果。

下一次交付请仅针对R4-01、R4-02提供修复提交、针对性回归及上述已关闭项无回归证据，再交Codex复验。
