# 安装与运行（Linux / WSL）

目标环境：Linux x86_64，Python 3.12。所有路径通过项目配置解析，不硬编码
用户 home 目录。

## 1. 获取固定源码

见 docs/SOURCES.md 的克隆命令与 SHA 验证。

## 2. 主环境（urban_energy + AS1 fork）

```bash
cd /home/zhang/llm_abm
python3.12 -m venv .venv
.venv/bin/pip install -e .                 # urban_energy + 锁定运行时依赖
.venv/bin/pip install pytest==8.3.3        # dev
.venv/bin/pip install \
  -e vendor/agentsociety_v1/packages/agentsociety \
  -e vendor/agentsociety_v1/packages/agentsociety-community
```

完整锁定集合见 requirements-lock.txt（每次依赖变更后由协调者统一重新生成；
不要多分支并行修改同一虚拟环境）。

注意：AS1 根 pyproject 是 uv workspace，不是可直接 pip 安装的应用；必须用
上面两个 `-e packages/...` 路径。uv.lock 与 pyproject 声明版本不一致
（1.5.1/0.3.2 vs 1.5.4/0.3.3），`uv sync --frozen` 尚未验证，勿默认使用。

## 3. 离线自检与冒烟

```bash
.venv/bin/python -m urban_energy preflight --config configs/synthetic.yaml --offline
.venv/bin/python -m urban_energy preflight --config configs/local_baseline.yaml --offline
.venv/bin/python -m pytest tests/ -q
```

- preflight 不发起任何 LLM 调用、不需要 API key；缺数据/二进制时报告精确路径。
- 任意 cwd 下运行结果一致：`@root/` 前缀解析到仓库根，其他相对路径相对
  配置文件目录；也可用环境变量 `URBAN_ENERGY_ROOT` 显式指定根。

## 4. 运行入口（当前行为）

```bash
# 真实闭环：行为源 → 冻结观测 → 策略 advance/decide → 仲裁 → M2 物理
# → 舒适积分 → 反馈 → 每 tick 原子 checkpoint
.venv/bin/python -m urban_energy run --config configs/synthetic_closed_loop.yaml --mode offline
.venv/bin/python -m urban_energy run --config configs/archived_trace_closed_loop.yaml --mode offline
.venv/bin/python -m urban_energy run --config configs/survey_synthetic_closed_loop.yaml --mode offline
.venv/bin/python -m urban_energy run --config configs/epw_closed_loop.yaml --mode offline
.venv/bin/python -m urban_energy run --config configs/llm_mock_closed_loop.yaml --mode offline

# M0 占位 mock 闭环（占位物理，仅作环境自检）
.venv/bin/python -m urban_energy run --config configs/synthetic.yaml --mode offline-mock

# 从 checkpoint 续跑（校验 run_id / schema_version / config_sha256）
.venv/bin/python -m urban_energy resume --run-dir outputs/<run_id>

# 行为源定时回放（fast | paced | fault 注入），产出 committed 帧 + manifest
.venv/bin/python -m urban_energy replay --config configs/archived_trace_closed_loop.yaml --mode fast

# 配对政策对比：closed_loop.benchmark.policies 各 arm 同一闭环，
# 产出 outputs/<run_id>-benchmark/comparison.json
.venv/bin/python -m urban_energy benchmark --config configs/<benchmark 配置>.yaml

# live-smoke：真实付费端点入口，待模型/预算明确后开放（当前返回未实现）
.venv/bin/python -m urban_energy run --config <cfg> --mode live-smoke
```

产物：`outputs/<run_id>/` 下 manifest.json（配置 hash、输入 hash、git
HEAD）、status.json（steps、first_failure、energy_balance_violations、
weather 来源描述）、run.log、checkpoint.json、trace/*.jsonl
（behavior_frames / observations / decision_batches / actions /
validated_controls / step_results / feedback / checkpoints）。

## 5. 配置结构约定

```yaml
scenario:      # 契约 v0.1 冻结字段：run_id/horizon/persons/households/
               # weather/permissions/seed_spec + 声明式 behavior_source、
               #               resident_policy（作为 closed_loop 默认值生效）
closed_loop:   # M5 运行级接线：policy(kind/params/profiles/persona/llm)、
               # source、weather、dr_events、events、household_overrides、
               # buildings、benchmark、replay
outputs_dir: "@root/outputs"
```

严格校验：顶层或 `closed_loop` 中出现未识别键直接报错（错位置字段如顶层
`policy:` 会提示 `did you mean closed_loop.policy?`）；`closed_loop` 中的
policy/source 与 scenario 声明冲突同样报错。天气：`scenario.weather`
可给恒定值或 `epw_path`（时变天气，标准时映射，GHI 需每户
`solar_aperture_factor` 或 `closed_loop.weather.solar: off`）。

## 6. 密钥

密钥只经环境变量或受控 secret 注入（如 `OPENAI_API_KEY`），不写入
config、manifest、日志或 fixture。`api_key="YOUR_API_KEY"` 之类字面量占位
仅存在于 vendor 原样 fork 中（Baseline_test/config.py），新入口一律读环境。

## 7. 已知不可用项

- Dockerfile.rcp：Go 模拟器产物未 COPY、WORKDIR 与相对路径冲突、硬编码
  LDAP 账户，不作为可用镜像（M5 重做）。
- `packages/agentsociety/agentsociety/_dist`：指向作者 macOS 路径的失效
  symlink，UI 第一阶段不参与验收。
- 城市模拟器 Linux 二进制尚未取得（记录地址+SHA256 后启用）。
- 真实 LLM `live-smoke`：待模型/endpoint/预算明确后开放。
