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
.venv/bin/python -m urban_energy run --config configs/synthetic.yaml --mode offline
.venv/bin/python -m pytest tests/ -q
```

- preflight 不发起任何 LLM 调用、不需要 API key；缺数据/二进制时报告精确路径。
- `run --mode offline` 目前执行 M0 mock 闭环（占位物理，见
  src/urban_energy/simulation/mock_loop.py），输出 `outputs/<run_id>/`
  下 manifest.json、status.json、run.log 与 trace/*.jsonl。
- 任意 cwd 下运行结果一致：`@root/` 前缀解析到仓库根，其他相对路径相对
  配置文件目录；也可用环境变量 `URBAN_ENERGY_ROOT` 显式指定根。

## 4. 密钥

密钥只经环境变量或受控 secret 注入（如 `DEEPSEEK_API_KEY`），不写入
config、manifest、日志或 fixture。`api_key="YOUR_API_KEY"` 之类字面量占位
仅存在于 vendor 原样 fork 中（Baseline_test/config.py），新入口一律读环境。

## 5. 已知不可用项

- Dockerfile.rcp：Go 模拟器产物未 COPY、WORKDIR 与相对路径冲突、硬编码
  LDAP 账户，不作为可用镜像（M5 重做）。
- `packages/agentsociety/agentsociety/_dist`：指向作者 macOS 路径的失效
  symlink，UI 第一阶段不参与验收。
- 城市模拟器 Linux 二进制尚未取得（记录地址+SHA256 后启用）。
- 真实 LLM `live-smoke`：待模型/endpoint/预算明确后开放。
