# llm_abm / urban_energy

住宅能源与需求响应闭环仿真：LLM 居民与问卷参数化居民共用同一观测、动作
权限、热物理后端与评价方式。

- 交接与规格：`docs/handoff/`（入口 00_START_HERE.md）
- 安装与运行：`docs/INSTALL.md`
- 来源固定：`docs/SOURCES.md`
- 进度与决策：`docs/progress/`

## 快速自检

```bash
.venv/bin/python -m urban_energy preflight --config configs/local_baseline.yaml --offline
.venv/bin/python -m urban_energy run --config configs/synthetic_closed_loop.yaml --mode offline
.venv/bin/python -m urban_energy run --config configs/epw_closed_loop.yaml --mode offline
.venv/bin/python -m pytest tests/ -q
```
