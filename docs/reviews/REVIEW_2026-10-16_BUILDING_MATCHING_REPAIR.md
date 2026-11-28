# 建筑匹配修复独立验收与交接（2026-10-16）

结论：本轮建筑输入修复可用于后续离线研究。原始985户的身份连接和属性合并正确；主要问题来自原地图脚本将问卷点击位置连接到最近的QBuildings记录，允许匹配非住宅、混合用途或小于该户问卷面积的建筑。修复后，21户试验样本全部具备合格住宅热参数，284和389此前的严重低温基线消除。正式采用范围为这份已验证建筑输入包及一次配对复跑；完整10次重复统计和主网页更新留待下一轮。

## 问题从哪里进入

原始generate_agents.py在邮编候选池中优先选择Residential标签；624个带点击位置的家庭走最近QBuildings坐标点分支，跳过邮编候选池及其住宅偏好。这一分支产生21户样本中的10个无住宅用途匹配。原始id_class需要按斜线拆分后精确识别：I、II为住宅；753虽标为Residential，其I/III仍含行政用途。复合EGID还可能表示多个建筑汇总，完整字符串需作为一个源记录保留。

原join_qbuilding_to_hvac.py实际使用enumerate按行序连接，全部985户的qbuilding属性均忠实进入CSV。其文件头仍写id−1，属于过时说明；975户的ID间隙使该算术规则失效，现有经属性核验的身份对照应继续使用。

热模型C=比热容×问卷面积×3600、H=比热损失×问卷面积×1000的单位换算正确。面积问题在原匹配中已存在：284问卷170m²对应ERA30m²，389为160/100m²。研究层将供热功率按min(1,问卷面积/ERA)分配，同时C和H按完整问卷面积缩放，使这两户供热能力与热负荷的面积口径失配。QBuildings供热signature是设计功率，按面积分配给家庭属于明确的工程假设；原数据未提供独立测量的户内设备容量。

## 已完成的修复

实现固定于分支codex/building-matching、提交801592d，隔离工作目录为/home/zhang/llm_abm/outputs/building_matching_2026-10-16/implementation。新输入包位于同一输出目录的new_matches。

985户中，548户保留合格原代理，301户重新选择住宅代理：208个带点击位置的家庭使用距原位置最近、1500m范围内的合格源记录；93个无点击位置的家庭在原邮编多边形内选择。合格要求为纯I/II用途、有效用途比例、正且有限的C/H/设计功率，以及家庭面积≤建筑ERA。另136户保留原记录并明确排除：125户缺问卷面积，11个无点击位置家庭缺邮编几何或建筑覆盖。

这一分支选择保留原位置证据：家庭坐标、身份、问卷和行为参数均沿用原始来源。21户中14户更换建筑热代理，7户保留；修复涉及建筑数据入口、验证和研究配置消费，需求响应及热物理核心执行逻辑沿用原实现。原始数据、旧输出和旧报告均保留。

## 实际复跑说明了什么

复跑使用同一21户、同一冻结行为画像、一次r000重复，覆盖理想跟踪和三个WCC比例末端反馈设置（α=0、0.25、1）。每组包含14天预热、72小时评估，预热阶段决策检查900秒、评估阶段300秒，热物理步长60秒，并配对无事件和需求响应情形。

下表为无需求响应基线、WCC比例末端α=1时的结果。温度为72小时平均/最低值；舒适代价按既定有人时舒适带积分，单位K·h。

| 家庭 | 平均温度：修复前→后（°C） | 最低温度：前→后（°C） | 舒适代价：前→后（K·h） | 容量受限：前→后（小时） |
|---|---:|---:|---:|---:|
| 284 |7.799→19.773|7.064→19.643|806.497→0|56.33→0|
| 389 |16.253→19.760|15.929→19.645|117.779→0|0→0|

设计功率还用于末端换热器尺寸配置，较低设计值会通过末端限制实际供热。表中的容量受限标记记录热源功率裁剪；389旧WCC虽持续偏冷，该标记仍为零。理想跟踪模式提供额外容量检查：284、389修复后均保持20°C，原先均有72小时容量受限。全部21户×4设置的84个无事件家庭工况均实现零舒适带外代价、零容量受限时间。具体绝对温度和热量保存在review/before_after_all21_no_dr.csv，284/389细表为review/before_after_284389.csv。

行为画像逐项一致；保留原建筑的7户在4设置、2事件分支、864个输出区间中共48,384个区间的温度、热量、舒适和目标值完全一致。事件前配对差值也为零。这些结果将变化定位于更换建筑热参数的家庭，并保留需求响应时序的原有行为。

## 独立检查与证据

独立检查重新读取原始QBuildings数据，未调用实现者的资格或匹配函数。全部985户的身份、非建筑字段原始字符串、所选源建筑属性及哈希一致；849户有效记录的C/H/功率计算和地理分支均通过。208个点击位置修复与独立最近候选结果逐户一致，93个邮编修复均位于对应多边形内；136个未解决记录无填造热参数。保留建筑位于邮编外的情况有显式标记，建筑移动距离为零。明细在origin_audit/independent_final_check.json及independent_final_pilot21.csv。

全套780项测试通过，记录为review/pytest_final.xml。首次预检中的3项失败源于隔离工作目录缺AS2参考路径；补齐环境链接后通过，原日志仍保留。本次复验使用本地离线参数化策略，LLM住户实验仍暂停。

## 后续使用与边界

住宅热代理提供可复现的物理输入，问卷坐标继续保留。208个点击位置修复中14个候选距原位置超过500m，最大约1.46km，距离与原匹配证据一并记录。问卷楼面面积与ERA仍采用近似可比口径；燃料、供热系统及年代与问卷的分歧已显式展示。缺失输入继续排除，后续可通过补充原始资料提高覆盖。

parameterized study.prepare/build_run_config已支持显式消费验证包。LLM阶段恢复前，应从同一验证包重建物理场景，使两类策略共享修正后的建筑输入。用户暂停的LLM实验继续保持暂停；本轮隔离任务保留主原始数据、当前线上LLM配置和公开runner原状。

以下命令在本地WSL Bash执行，各输出目录需尚未存在。prepare沿用实现固定默认base_seed=20261013，家庭顺序与实际复跑一致；先完成900秒决策网格，再复用其预热检查点重建300秒评估分支：

```bash
cd /home/zhang/llm_abm
export PYTHONPATH="$PWD/outputs/building_matching_2026-10-16/implementation/src:$PWD/outputs/building_matching_2026-10-16/match_deps"
.venv/bin/python -m urban_energy.building_assignment \
  --data-root "$PWD/data/local" \
  --households "$PWD/data/local/raw/households/hvac_flexibility_household_dataset_with_qbuilding_attributes.csv" \
  --agents "$PWD/data/local/raw/personas/agents.json" \
  --qbuildings '/mnt/c/Users/zhang/switchdrive/Institution/llm_abm/geospatial_explore/Buildings Public Data/Qbuildings/Qbuildings_survey_plz_region.csv' \
  --postal '/mnt/c/Users/zhang/switchdrive/Institution/llm_abm/geospatial_explore/ch-maps-master/geo/ch-plz.geojson' \
  --legacy-matcher "$PWD/references/legacy/scripts/generate_agents.py" \
  --max-clicked-distance-m 1500 \
  --output "$PWD/outputs/building_matching_2026-10-16/reproduce_matches"
.venv/bin/python -m urban_energy.study.prepare \
  --data-root "$PWD/data/local" \
  --building-assignments "$PWD/outputs/building_matching_2026-10-16/reproduce_matches" \
  --output-dir "$PWD/outputs/building_matching_2026-10-16/reproduce_grid900" \
  --households 446 668 389 684 917 345 691 284 251 947 753 785 788 23 473 721 248 361 747 202 407 \
  --replicates 1 --warmup-days 14 --evaluation-days 3 \
  --decision-check-s 900 --physics-substep-s 60 \
  --scenario ideal_room_tracking \
  --scenario 'wcc_proportional_terminal:a=0,tref=20,b=2.5,o=1.25' \
  --scenario 'wcc_proportional_terminal:a=1,tref=20,b=2.5,o=1.25' \
  --scenario 'wcc_proportional_terminal:a=0.25,tref=20,b=2.5,o=1.25'
PYTHONPATH="$PWD/outputs/building_matching_2026-10-16/reproduce_grid900/source_snapshot/src:$PWD/outputs/building_matching_2026-10-16/match_deps" \
  .venv/bin/python -m urban_energy.study.experiment \
  --matrix "$PWD/outputs/building_matching_2026-10-16/reproduce_grid900/matrix.json" --workers 2
.venv/bin/python -m urban_energy.study.rebranch \
  --matrix "$PWD/outputs/building_matching_2026-10-16/reproduce_grid900/matrix.json" \
  --output-dir "$PWD/outputs/building_matching_2026-10-16/reproduce_current300" \
  --decision-check-s 300
PYTHONPATH="$PWD/outputs/building_matching_2026-10-16/reproduce_current300/source_snapshot/src:$PWD/outputs/building_matching_2026-10-16/match_deps" \
  .venv/bin/python -m urban_energy.study.experiment \
  --matrix "$PWD/outputs/building_matching_2026-10-16/reproduce_current300/matrix.json" --workers 2
```

权威报告为/home/zhang/llm_abm/docs/reviews/REVIEW_2026-10-16_BUILDING_MATCHING_REPAIR.md。Windows预览目录C:/Users/zhang/switchdrive/Institution/llm_abm/outputs/building_matching_2026-10-16_review仅存本报告、21户无事件前后结果及21户建筑匹配对照的小型副本；完整985户资料和原始数据留在WSL。


