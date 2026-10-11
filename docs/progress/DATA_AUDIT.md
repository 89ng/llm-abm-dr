# 数据资产审计报告（2026-10-11）

来源：只读审计子智能体。仅含结构/统计结论，不含问卷原文、传记或坐标细节；
原始数据在 data/local/raw（只读、不提交）。⚠ 项待 M3 程序复核。

## 与交接规格不符或需修正的事实

1. **result48h.csv 实际仅约 40h**：无 day2；id1–4 各 240 行、id5–10 各 239 行
   （而非规格声称的每人 288 snapshot 覆盖 48h）。rand48.csv 才是完整 48h
   （288/人）。D03 验收对 result48h 须按实际覆盖解释。
2. **survey/agents ID 为稀疏 1–1027**（985 行，约 42 个缺口）；household_id
   为稠密 0–984；trace ID 为 1–10。三套 ID 不可直接互连——crosswalk 必须
   以文件顺序+属性核验构建，id−1 仅前 10 行碰巧成立。
3. **survey `weekday_occupied_blocks2` 列有 978/985 行为 `1.11111E+23`
   垃圾值**——M3 必须显式处理。
4. **household 358**：在户级表中存在（gmm_pred/housing_type 等为空），
   在 15min 数据集中缺席（357→359 跳号）。
5. **hh44/554 并未缺热工 signature**（规格所列坏数据哨兵中此两项有误）；
   hh153/255 确认缺失，hh805/889 `qb_area_era_m2=0` 确认，EGID
   280127382 恰好被 805/889 两行共享。
6. **profile_baseline.json 仅 5 条记录**（id 1–5），非 985。
7. **15min 数据集无 day/t 列**：时间列为 hour(0–23)+time(HH:MM)，
   interval_minutes=15，每户 96 行；occupancy/sleeping 为 0/1 布尔；
   hh669 `total_kw` 缺失恰为 60/96（模式不规则）；`total_kw` ≠ 具名电器
   列之和（存在未列明基载残差），保持权威聚合+标记。
8. **survey CSV 为 CRLF 行尾**且字段含引号/内嵌逗号——解析必须走 CSV
   解析器，不能用 regex/split(',')。
9. **agents.json 无 background_story**（问卷↔QBuilding 对照表）；
   **agentsV3.json 有传记文本**。两者 ID 空间同为 1–1027 稀疏；
   agentsV3 前 500 ID 槽位实有 474 条。
10. **EPW** 8760 小时 TMY 多年拼接确认（1994/95/97/98/99 按月边界，
    当地标准时，HOLIDAYS/DAYLIGHT SAVINGS=No）。

## 已确认的规格声称

- survey 985 行×132 列；comfort_winter/summer 为舒适等级无数值温度；
  temperature_range_set_point_change 为类别（0/1-2/3-4/>4°C，128 行空）；
  willingness_change_set_point×4 时段列存在；heating_system_set_point 为
  频率类别；cooling_needs 实为取暖习惯文本（名列误导）；
  heating_system_set_point_change_time 原题语义未确认。
- household 表 985 行（0–984）；with_qbuilding 变体约 84 列含 qb_* 字段。
- trace t 为当日秒、600s 步长、day 次日 t 重置为 1、day0 起 t=28801；
  result16h=96/人（day0）、result24h=144/人。
- rand48 与 result48h 同 ID/网格但动作不同（同点示例核实）。
- 遗留脚本问题（整栋面积误用、跨日仅按 t 排序、载能 unknown→电回退、
  一次性 DR 抽样、理想容量控制）均逐行确认。
- thoughts 目录缺失（manifest optional）；required_local 文件齐全。

## 待程序复核（M3 执行）

- survey 全列分布与缺失计数、ID 完整缺口清单、EGID 全量重复直方图；
- 15min 其余户 total_kw 缺失统计；occupancy/sleeping 全量唯一值；
- rand48↔result48h 同网格逐行动作对比；map .pb sha256 复核；
- 15min 文件 >4MB 时 grep 行数统计不可信（须程序直接读取）。
