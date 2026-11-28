# 19号独立验收：通过，原21户正式运行包已就绪

日期：2026-10-21。实现`9764836b302d87401a3b1cfd336e0d232a78da27`，vendor固定`2cf86dbbe951e56fee6f30625e26af3d492874a1`。

结论：**accepted，可进入原21户×10次行为重复×α=0、0.25、1及ideal tracking的正式离线运行。** 19号针对当前研究配方的阻塞项已经关闭。此次只完成独立复验、正式矩阵纠正与运行包准备，尚未执行正式40任务或提交RCP。

## 1. 关闭结果

| 19号要求 | 独立复验结果 |
|---|---|
| nullable全链 | 新真实23＋345小试：observed覆盖1/2、HP-accounting覆盖2/2；known层级均值保持−15.331891 kWh，未知不再稀释；2kW＋null→2kW，0＋null→0，全未知→null，分别保留覆盖 |
| 英文图文 | 新α0/.25矩阵实际生成并查看完整HTML/PNG：900/300/60秒、实际α0选例、2次各5小时/累计10小时/6小时尾段均一致；当前matrix入口、全程主图与电力1/2覆盖正确，全部引用图片存在 |
| union/占用 | 8项研究身份保存且冲突拒绝，逐臂可用性和原因保留；presence=None/缺字段保持未知；已知True/False保留；缺union或evaluation不发布数值headline |
| 复合Other/retrofit | 所有正份额组件共同判定，6组顺序与份额交换结果和strict一致；独立合成noheat公开prepare仅具名retrofit准入，observed和纯accounting拒绝 |
| 复合H来源 | 六户真实漏标全部关闭，832户114标记、真实误/漏0；C/H/P、面积、类别与u逐值不变，原21无新增标记 |
| 公开来源及便携 | CSV和manifest真实进入reference/thermal；首次/再次导出hash一致并绑定bundle input_hashes；在独立副本篡改CSV后export明确拒绝 |

全量 **813 passed、6条依赖警告，72.53秒**。原14项设备扩展通过，真实985/849/21审计一致；五类legacy设备与eecf8e8的24步结果相同。已知/未知与HP-accounting两臂各1152行非accounting字段相同。

两α的新两日DR/noDR小试、150秒重分支、export、迁移、bundle再重分支、再export及再次迁移共10个paired任务全部completed；各迁移阶段每α18行配对指标逐字段相同，复用预热均为0新预热步。既有身份拒绝、当前源码绑定与配对输入检查保持通过。

## 2. 正式名单错误已在准备阶段纠正

SWE2交付pilot21_prepare_only虽有21户40任务，但selected_ids是自动筛选的另一批家庭；与原名单仅473、721、947三户重合。该包保留为审查证据，不用于修复前后的配对比较。其base_commit还记录3c8437a，实际源码hash与9764836一致，说明是在提交前准备。

本次已用当前clean提交9764836重新prepare并export，显式冻结原名单及顺序：

```text
446,668,389,684,917,345,691,284,251,947,753,785,788,23,473,721,248,361,747,202,407
```

比较对象为3c8437a阶段、已采用geak2009的原21矩阵：`outputs/heterogeneous_thermal_repair_followup_2026-10-20/root/pilot21_prepare_only/matrix.json`。独立比较确认：10份冻结行为画像文件逐字节一致；C/H/P与building_id逐户一致；未重新地理匹配或重新抽取行为画像。新40任务逐一通过profile和双臂输入一致性检查。

正式配方：geak2009、一个物性draw、survey_primary_v1、observed、QB fallback关闭、thermal_only_unknown；2025-01-15至21每日17–22，最后恢复72小时，评价238小时；14日预热900秒，评价300秒，物理60秒。

**后续唯一推荐入口**：
`/home/zhang/llm_abm/outputs/handoff19_independent_2026-10-21/attempt_01/ACCEPTED_RUN.json`

其中绑定：
- 原生矩阵：`root/pilot21_accepted_original/matrix.json`；
- 可携矩阵：`root/pilot21_portable_original/matrix.json`。

路径均相对于本次attempt_01。此前为追踪SWE2自动名单生成的root/pilot21_accepted及root/pilot21_portable只保留作诊断，已写NOT_FOR_ORIGINAL21_RUN.md，不是推荐运行包。

## 3. 非阻塞记录

仅在合成`1961–1970/>2010`、份额`1/0`时，旧latest_period_proxy分支仍可把H来源标记设true；零份额现代组件无贡献。该形态不在当前832户中，也不在原21户；C/H/P及温度计算不受影响。热分项新增边界测试18通过、1失败已如实保存。后续整理该标记时将旧flags支路同样限定正份额即可，本批次无需为此修改物理设置。

报告复现命令实际运行/续跑绑定matrix，已完成任务按设计跳过；“new output root”的注释应按这个语义阅读。新目录的可携包首次运行不受影响。

## 4. 证据与保护

新证据根：
`/home/zhang/llm_abm/outputs/handoff19_independent_2026-10-21/attempt_01/`

- equipment/EQUIPMENT_REVIEW.md：nullable、复合设备、retrofit和legacy。
- thermal/THERMAL_REVIEW.md：真实六户、数值不变、非阻塞零份额边界。
- dr/DR_REVIEW.md：新HTML/图、union、占用和缺数路径。
- root/ROOT_REVIEW.md：完整迁移、参考文件篡改拒绝、正式名单纠正。
- root/original_cohort_continuity.json、accepted_original_pilot_preparation.json：名单、画像和物性连续性。

上一轮1596项证据全部保持原hash；SWE2本轮1368项manifest全部匹配且无自引用。本次所有运行使用新目录，未改实现源码、原始数据、旧结果或主网页。正式批次和RCP仍未运行，LLM未调用。