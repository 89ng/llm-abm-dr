# llm_abm / urban_energy

住宅能源与需求响应闭环仿真：LLM 居民与问卷参数化居民共用同一观测、动作
权限、热物理后端与评价方式。

- 交接与规格：`docs/handoff/`（入口 00_START_HERE.md）
- 安装与运行：`docs/INSTALL.md`
- 独立屋顶光伏小时模拟：[模块交接与下游接口](docs/handoff/20_HOURLY_PV_HANDOFF.md) · [英文运行说明](docs/PV.md)
- 来源固定：`docs/SOURCES.md`
- 进度与决策：`docs/progress/`

## 快速自检

```bash
.venv/bin/python -m urban_energy preflight --config configs/local_baseline.yaml --offline
.venv/bin/python -m urban_energy run --config configs/synthetic_closed_loop.yaml --mode offline
.venv/bin/python -m urban_energy run --config configs/epw_closed_loop.yaml --mode offline
.venv/bin/python -m pytest tests/ -q
```

## 按问卷邮编校核的占用峰时研究

在新实现的仓库根目录用本地 WSL Bash 执行下列命令，冻结 ordinary、moderate、
strong 三组工况的输入。命令生成配置和输入清单，仿真由单独的 `run` 阶段启动。

```bash
STUDY_ASSIGNMENTS=/home/zhang/llm_abm/outputs/postal_matching_2026-11-25/assignments_final \
  bash scripts/run_occupied_peak_study.sh prepare \
  /home/zhang/llm_abm/outputs/postal_matching_2026-11-25/formal_prepare_reproduction \
  --corrected-building-match --allow-unresolved-households
```

原 21 户中的 202 缺少匹配所需的问卷邮编面。上面的显式授权只冻结其余
20 户，每个工况包含 10 次重复和 4 种控制模式。原始请求队列和排除原因见
`study_manifest.json` 与各工况的 `matrix.json`。去掉
`--allow-unresolved-households` 会在发现未解析住户时停止。历史 21 户复现使用
`run_occupied_peak_study.sh` 的默认建筑匹配包和旧版物理输入校验。
