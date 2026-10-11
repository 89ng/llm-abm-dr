# M0 基线报告（2026-10-11）

负责人：协调者（主会话）。范围：环境与可复现基线、公共契约 0.1、CLI 骨架、
离线 preflight、mock 冒烟、来源/依赖清单、诊断记录。

## 交付物与状态

| 交付 | 位置 | 状态 |
|---|---|---|
| Git 初始化 + .gitignore | repo root | 完成（data/local、outputs、嵌套 checkout 已排除） |
| AS1 fork 固定 | vendor/agentsociety_v1 @ d63b794 | 完成，HEAD 已验证 |
| AS2 只读参考固定 | references/agentsociety2 @ 8cc5bb9 | 完成，HEAD 已验证 |
| 公共契约 0.1 | src/urban_energy/contracts/ | 完成；examples 全部通过校验 |
| 契约测试 | tests/contracts/ | 15 项，通过 |
| preflight CLI | `python -m urban_energy preflight` | 通过；缺数据精确报路径 |
| 任意 cwd 解析 | @root/ + config 相对 | 测试覆盖（E02） |
| mock 冒烟 | `run --mode offline` | 12 tick 正常退出，产出 manifest/status/log/trace |
| 依赖锁 | requirements.txt / requirements-lock.txt | 主环境锁定；AS1 安装后统一再生 |
| 来源清单 | docs/SOURCES.md | 完成 |
| 安装文档 | docs/INSTALL.md | 完成 |
| raw 数据 hash | data/local/derived/raw_data_hashes.sha256 | 完成（本地，不提交） |

## 已核实的环境/仓库问题（诊断）

1. AS1 根 pyproject 是 `[tool.uv.workspace]`（members=packages/*），应用包
   须用 `-e packages/agentsociety -e packages/agentsociety-community` 安装。
2. uv.lock 记录 agentsociety 1.5.1 / community 0.3.2，与 pyproject 声明
   1.5.4 / 0.3.3 不一致；`--frozen` 未经验证不可用。原锁保留未动。
3. Baseline_test/config.py 依赖 cwd：`../agentsociety_data`、
   `../data/map_with_poi_fixed2.pb`、`agentsV3.json` 均为相对路径；
   `api_key="YOUR_API_KEY"` 字面量占位；`number=500` 取文件前 500 条
   （preflight 已实现该选择语义并记录选中 ID hash）。
4. llm.py 异步方法内 4 处 `time.sleep` 阻塞退避（约 208–239 行）——M1 修复。
5. Dockerfile.rcp：stage0 构建的 agentsociety-sim-oss 未 COPY 入最终镜像；
   CMD 为 `python -m Baseline_test.config`，相对路径在 /app 之外；硬编码
   LDAP 账户。记录为不可用，M5 重做。
6. `packages/agentsociety/agentsociety/_dist` 是指向
   /Users/claudia/Desktop/... 的失效 symlink；第一阶段不以 UI 为前提。
7. 未发现硬编码真实 API key；仅 YOUR_API_KEY 占位。发布 fork 前仍需全面清理。
8. 城市模拟器下载器 v0.2.2 无 Linux 二进制随库；取得后登记地址与 SHA256。

## 验收映射（矩阵 E 组）

- E01 固定 SHA + Python/依赖锁 + 两包路径可追溯：达成（preflight source:* 校验）。
- E02 任意 cwd 同一输入：达成（tests/preflight 两个 cwd 断言输出一致）。
- E03 无 API preflight：达成（无 key 完成，缺失精确报告）。

## 测试证据

- `pytest tests/ -q`：21 passed（contracts 15、preflight 4、mock 2）。
- `preflight --config configs/local_baseline.yaml`：17 ok / 0 failed，含
  7 个 raw 输入 hash 与 agentsV3 前 500 选择（id_list_sha256 记录）。

## 待 Codex 验收

状态：`ready_for_codex_review`（M0 离线范围）。

## 未执行的外部步骤

- AS1 editable 安装已完成并验证：agentsociety 1.5.4 / community 0.3.3 均
  解析到 vendor fork 路径；EnergyAgent 继承链
  EnergyAgent→SocietyAgent→CitizenAgentBase→Agent（community 链路，与
  交接索引一致）。pydantic 升至 2.14.0（agentsociety 要求 >=2.10.4），
  urban_energy 依赖相应放宽为 >=2.10.4,<3，契约测试全过。
- 模拟器 Linux 二进制取得与登记。
- 真实 LLM live-smoke、容器与 RCP：等用户给定资源参数。
