# M3 数据适配器（behavior/adapters）

把受限本地归档转成 contract v0.1 `BehaviorFrame` / 天气输入。所有适配器
实现 `contracts.BehaviorSource`（`reset/frame/snapshot/restore`）。

## 字段映射（归档轨迹 → BehaviorFrame）

| 源字段 | 处理 | 目标字段 |
|---|---|---|
| `day`,`t` | `absolute=day*86400+t`，`elapsed=absolute-28801`，按 agent+absolute 排序 | `elapsed_s` |
| 快照 | 控制后续区间 `[elapsed, next_elapsed)`，末快照 `final_hold_s=600`（manifest 声明） | `dt_s` 语义 |
| `action` 自由文本 | `activity_map_v1` 确定性词典/规则（禁 LLM/eval），未命中 → `unknown` + 覆盖率统计 | `activity_code` |
| 活动类别 → 位置先验 | home/away/unknown（声明假设，记录在 mapping_provenance） | `occupants_present`(0/1 单 agent 计数)、`household_occupied` |
| `status`/`profile` 多层 JSON | `safe_json` 限深/限大解析，仅诊断；`energy_wh_*` 累计量绝不逐步累加 | 不进入 frame（diagnostics） |
| `parent_id` | 同 id 内可变，位置引用 | 不作 ID 映射键 |

## 15 分钟家庭数据 → BehaviorFrame

| 源字段 | 处理 | 目标字段 |
|---|---|---|
| `hour`,`time`,`interval_minutes=15` | `[start, +900)` 区间；按区间重叠积分重采样（功率=能量/区间长，类别不插值） | `elapsed_s`/`dt_s` |
| `occupancy`,`sleeping` | 0/1 **家庭布尔**，不是人数 | `household_occupied/sleeping` + `occupancy_semantics=household_presence_boolean`（`expand_to_members=True` 才显式启用 `legacy_all_members_present`） |
| `total_kw` | ×1000 → 聚合权威功率；缺失保持 `None`（未知≠0），不全等于电器列之和 → flag `aggregate_composition_unverified` | `non_hvac_electric_power_W` + `authoritative_power="aggregate"` |
| 10 个 `*_kw` 电器列 | ×1000；非权威诊断 | `appliance_states` |
| `Total_number_members` | 仅 `expand_to_members` 时使用 | `occupants_present` |

## EPW

- `hour=1..24`、`minute=0`；行 H 覆盖当地标准时 `[H-1, H)`（不施加 DST）。
- TMY 源年份按月拼接（非连续年），`source_year` 仅溯源。
- 辐射列 Wh/m²（时积分）→ 输出时均 W/m²。
- 缺小区间 KeyError，不以 0 填充。

## 坏数据策略（data_quality.py）

`missing_load`/`aggregate_missing`/`missing_thermal`/`zero_area`/
`missing_floor_area`/`no_heat_source`/`composite_source`/`type_sentinel`/
`shared_egid` → `reject | flag | impute:<source>`，全部可断言（D06）。
共享 EGID 不自动建立供热耦合。
