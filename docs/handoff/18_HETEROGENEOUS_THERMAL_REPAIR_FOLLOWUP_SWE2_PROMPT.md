# SWE-2收尾任务：17号修复后的剩余问题

日期：2026-10-20。继续现有分支`codex/heterogeneous-thermal-parameters`，起点`12e2f2589738b69bf51eef2d01dafa02c701ce7c`，vendor仍固定2cf86db。先核对后续提交和未提交状态，保留已有工作。

权威范围仍为16号v2＋17号。先读：
- `/home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-20_HETEROGENEOUS_THERMAL_REPAIR.md`
- `/home/zhang/llm_abm/outputs/heterogeneous_thermal_repair_review_2026-10-20/attempt_01/`下四份THERMAL_REPAIR_REVIEW、EQUIPMENT_REPAIR_REVIEW、DR_REPAIR_REVIEW、ROOT_REPAIR_REVIEW及相关反例。

上一轮的19项独立热容/设备要求测试现已全部通过，全量805通过。核心热容、legacy设备转换和共享恢复应保留；修复范围集中在以下六组。不要用更新测试期望替代修复实际字段/数据流。

## 1. 最终能源契约与分组（P1）

统一pair CSV、load_completed、union、summary、report可用性字段。当前无前缀hvac_final_available被按dr_hvac_final_available读取，导致最终能源known覆盖及依赖它的能耗—舒适交叉统计归零。

未知总量null必须延伸到未知载能分量、电功率峰值和时间序列，按各指标已知覆盖统计；已知Gas的0电量保留。Other中明确accounting_equivalent_only的未定来源也从known final energy排除；具体Solar类给明确边界，不按单个other标签全部判定。

按task的effective equipment分组，observed字段独立保留。用真实23 Gas＋345未知验证1/2覆盖；HP-accounting两户应2/2且都进入electricity组。保留两组热轨迹与动作一致。必须检查不利能耗/舒适交叉计数仍存在，不能只测试总量null。

## 2. 连续DR指标与英文交付（P1/P2）

- 关键窗口/字段缺失时不能把None默写0并发布headline；从同一新matrix/result重新生成summary、所有图及英文HTML。
- paired/union保留min/max/峰值、可用性原因和研究身份；并集均温按时长、极值取成员极值。
- 事件起止/下次开始/期末给两臂温度、配对温差及C×配对温差存量，另保留窗口内储热变化。apply时刻查实际占用，未知保留None。
- 全程图覆盖全部事件与恢复；局部放大要有全程概览。明确N次×单次时长、并集时长和最后恢复，不能写成单次35小时事件。
- 优先α0/.25机制例；读取task/实际run的900秒warmup与300秒评价；复现命令绑定本配方。
- 使用现成只读plot_deps即可完成绘图，无需升级共享venv。本次Codex已实际生成图并发现上述截断及文字错误，交付前检查真实图文与数值。

## 3. 联合身份和迁移闭环（P2）

明确新schema/非legacy配方：全部profile字段缺失也必须拒绝。比较task/profile/config schedule_identity与源warmup身份，堵住本轮“改schedule、保留旧SI、外层hash更新后继续复用”的真实反例。

rebranch源warmup比较改用规范路径＋输入内容＋有效参数＋profile身份；不要因../与../../或outputs_dir拼写差异拒绝同一输入，也不要删除旧hash/C/H/P检查。

本轮已经通过native直接export→迁移run→rebranch→run→re-export→迁移run。还须通过native先rebranch→run→export→迁移run→再次rebranch。独立证据root/chain_checks.json与chain_followup.json准确区分两条链。

将公开Pongelli CSV及GEAK manifest携入portable并校验小文件hash；当前数值嵌入表可运行，但来源文件缺失。

## 4. 热参数来源与输入边界（P2）

H外推依据原H来源年代/类别定义，不能由共同年代广播flag推断；修正真实151误标/34漏标，原21误标202/753/785/788/917、漏721。保持数值H/C不变。

同canonical建筑在抽样前核对来源用途、年代、份额及原始H/ERA等共同物性；原始字段冲突明确失败。不同住户面积缩放不属于冲突。保留已通过的17歧义处理、6项热容反例、共同标准类别与子集稳定性。

日历小数参数显式验证：不支持的start_hour=17.75、event_days=2.9、tail=72.5等拒绝，或按明确精度支持，不能int截断。保留已通过DST检查。

## 5. 复合设备及已声明代理边界（P2）

按原始槽位对齐source、system、交付热份额；不删除空/unknown槽位后重新匹配。逐component应用技术：Electricity/Gas＋Heat pump/Boiler的电力组件应COP3；燃料＋HP技术矛盾保留冲突；system未知的电力转换仍unknown。

补QB已知Electricity＋HP、同类重复合并、严格模式一致性和具名noheat反事实覆盖。具体失败输入在equipment/expanded_boundary_results.json。真实985本轮无复合调查，可用小fixture验收，不用扩样。

## 6. 交付与证据保护

Codex已经准备正确矩阵：
`/home/zhang/llm_abm/outputs/heterogeneous_thermal_repair_review_2026-10-20/attempt_01/root/pilot21_prepare_only/`

保持相同21户及顺序、1物性draw×10行为重复×α0/.25/1/ideal，Jan15–21每日17–22、Jan24 22结束，14日900秒预热、300秒评价、60秒物理。修复后新目录重新prepare并绑定新source hash；本轮仍不运行正式40任务。

所有新证据写独立新目录并拒绝非空trace输出。复用Codex探针时先复制、审阅并替换所有OUT/硬编码路径；严禁直接执行指向旧目录的原件。旧证据保持当前状态，不再截断、覆盖或“恢复”以求通过。负例只修改单独副本；为本轮交付保存文件hash清单。

交回分组提交、上述六组关闭表、实际全量与独立测试结果、低α＋unknown＋accounting新实跑、两种迁移链路、完整英文样例及新prepare-only矩阵。源码与证据必须同版本；报告区分功能通过与缺失验证。

已测公共热物理和DRSessionManager恢复保持，未发现必须重写的公共机制。LLM、RCP、价格/区域调度、舒适模型和新物理模型继续留在后续。完成后ready_for_codex_review。