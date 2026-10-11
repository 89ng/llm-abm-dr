# 来源固定清单（source manifest）

父项目通过本清单加只读 checkout 固定外部源码来源；不把两套代码混成一个包，
vendor/references 下的嵌套 git 仓库不进主仓历史（见 .gitignore）。

## 固定源码

| 角色 | 目录 | 仓库 | 固定 SHA | 包版本 |
|---|---|---|---|---|
| 活跃基础 (AS1, Hailan fork) | `vendor/agentsociety_v1` | https://github.com/HildrRipple/AgentSociety | `d63b794f75241b1300bc8727f50623177df4c26d` | agentsociety 1.5.4; agentsociety-community 0.3.3（pyproject 声明） |
| 设计参考 (AS2, 只读) | `references/agentsociety2` | https://github.com/tsinghua-fib-lab/AgentSociety | `8cc5bb9a9c27d039ec5519375db9d73ccf508cba` | agentsociety2 2.9.3 |

获取命令（目标目录须为空或不存在）：

```bash
git clone https://github.com/HildrRipple/AgentSociety.git vendor/agentsociety_v1
git -C vendor/agentsociety_v1 checkout --detach d63b794f75241b1300bc8727f50623177df4c26d
git clone https://github.com/tsinghua-fib-lab/AgentSociety.git references/agentsociety2
git -C references/agentsociety2 checkout --detach 8cc5bb9a9c27d039ec5519375db9d73ccf508cba
```

验证：`python -m urban_energy preflight --config configs/local_baseline.yaml --offline`
中的 `source:*` 检查会比对各 checkout 的 `git rev-parse HEAD`。

## AS1 版本差异（已核实）

- pyproject 声明 agentsociety=1.5.4、agentsociety-community=0.3.3；
- 仓库内 uv.lock 记录 agentsociety=1.5.1、agentsociety-community=0.3.2（editable workspace）；
- 因此 `uv sync --frozen` 不可作为已验证路径直接使用。当前以 pip editable
  安装两包（见 docs/INSTALL.md），差异与解决记录于
  docs/progress/M0_BASELINE_REPORT.md。保留原 uv.lock 不改动。

## 模拟器二进制

城市模拟器下载器固定 v0.2.2，上游仓库不带 Linux x86_64 可执行文件；
Dockerfile.rcp 的 Go 构建产物未 COPY 进最终镜像（见 M0 报告）。WSL/RCP
需要取得 Linux amd64 二进制后记录地址与 SHA256 再启用；当前 headless
第一阶段不依赖该二进制。

## 本地原始数据

`data/local/` 不进入 Git（问卷、persona、坐标、thoughts 属私有材料）。
raw 文件 hash 清单保存在 `data/local/derived/raw_data_hashes.sha256`（本地
派生、不提交）。虚构可提交 fixture 位于 `data/fixtures/synthetic/` 与
`docs/handoff/examples/`。
