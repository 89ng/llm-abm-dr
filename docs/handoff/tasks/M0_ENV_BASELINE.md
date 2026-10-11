# M0 环境 仓库与可复现基线

建立新WSL开发项目，修复安装和入口的可复现性，并交付公共接口0.1。阅读项目背景和公共契约后开始；M1至M4依赖本工作包的接口提交。

## 所有权与目录

目标根目录 `/home/zhang/llm_abm`。负责根pyproject/lock、`src/urban_energy/contracts/`、命令行骨架、`configs/`基础模板、`tests/contracts/`、`tests/preflight/`、仓库锁定记录和安装文档。M1拥有行为/API代码；M2拥有物理；M3拥有数据/回放。公共类型先形成可导入的小包，三者通过接口工作。

推荐结构：

~~~text
llm_abm/
  docs/handoff/
  vendor/agentsociety_v1/
  references/agentsociety2/
  references/legacy/
  references/project/
  src/urban_energy/
    contracts/ parameters/ comfort/ thermal/ controls/
    behavior/ replay/ simulation/ telemetry/
  configs/ tests/
  data/local/raw/          # 本地输入 不进入Git
  data/local/derived/      # 本地crosswalk和派生数据
  data/fixtures/synthetic/ # 可提交的虚构测试数据
  outputs/                # 每run独立目录 不进入Git
~~~

由项目负责人提供受控远程仓库。AS1建立可持续维护的fork，AS2先作只读固定版本参考；需要修改AS2时另建分支/仓库。父项目用submodule或同等可核验source manifest固定来源，不能把两套代码直接混成一个包，也不能无意提交嵌套仓库的大量历史。

## 仓库起点

AS1 HildrRipple/AgentSociety，SHA `d63b794f75241b1300bc8727f50623177df4c26d`。AS2 tsinghua-fib-lab/AgentSociety，SHA `8cc5bb9a9c27d039ec5519375db9d73ccf508cba`。保留完整上游归属与许可证。

WSL Bash 中只读克隆的示例，执行前确认目标目录为空或不存在：

~~~bash
git clone https://github.com/HildrRipple/AgentSociety.git /home/zhang/llm_abm/vendor/agentsociety_v1
git -C /home/zhang/llm_abm/vendor/agentsociety_v1 checkout --detach d63b794f75241b1300bc8727f50623177df4c26d
git clone https://github.com/tsinghua-fib-lab/AgentSociety.git /home/zhang/llm_abm/references/agentsociety2
git -C /home/zhang/llm_abm/references/agentsociety2 checkout --detach 8cc5bb9a9c27d039ec5519375db9d73ccf508cba
~~~

开发分支从固定点建立；原样提交和修正后提交分开记录。外部Devin的Linux根目录可以不同，所有运行路径通过项目配置解析，不硬编码用户的/home。

## Python 和系统依赖

先以Linux x86_64、Python3.12做目标。root的pyproject是uv workspace，不是可直接pip editable安装的应用包。必须确保以下两个本地包都来自同一fork：

~~~bash
# 本地 WSL Bash 仅展示正确的包路径 最终安装结合经验证的依赖锁
cd /home/zhang/llm_abm/vendor/agentsociety_v1
python -m pip install -e ./packages/agentsociety -e ./packages/agentsociety-community
~~~

声明版本为1.5.4和0.3.3，但提交中的uv.lock记录1.5.1和0.3.2。保存原锁，调查差异，产生新的可重复安装锁和变更说明；不能未经验证声称 `--frozen` 可用，也不升级所有包来回避问题。AS2使用独立环境。

当前城市模拟器下载器固定v0.2.2，仓库不带Linux可执行文件。记录取得地址、平台和SHA256，验证已有文件而非仅检查存在。WSL需要Linux x86_64二进制。下载器也支持macOS ARM，但不能把其二进制复制到Linux复用。

使用Qdrant/bm25的本地检索缓存需明确首次下载和离线缓存路径。基线使用SQLite，第一轮不用额外引入MQTT、Redis或PostgreSQL。调用远程LLM时，本地模拟进程无需因为“运行LLM agent”而申请GPU。

## 入口和实际接线

现有 `Baseline_test/config.py` 依赖cwd，agentsV3.json、地图和home_dir均为相对路径。保留原入口用于定位，但提供按配置文件或仓库根解析路径的新launcher；从任意cwd运行结果一致。

打印并记录两个Python包的 `__file__`、版本、EnergyAgent继承链、NeedsBlock/PlanBlock来源。当前baseline使用community链路，而部分workday/meal_type改动位于core链路。M0形成明确诊断和复现manifest，M1负责修正行为接线并增加测试。不要在不知实际调用路径时同时修改两份同名文件。

`number=500` 当前取agentsV3前500条。保持历史配置的实际选择语义，并记录选中ID；新分层抽样另建配置，不称为历史精确复现。

## 无API自检

实现目标CLI `python -m urban_energy preflight --config ... --offline`，只做导入、路径、schema、数据hash、采样ID、地图与二进制检查，不启动付费LLM调用。没有有效key也能完成公共契约和虚构fixture测试。

新增两个明确模式：`offline`使用mock，`live-smoke`需要模型、endpoint、预算与小规模agent/step参数。默认不执行500人48小时。

密钥改由环境或受控secret注入，manifest、日志和fixture不包含key。现有源码含字面量credential assignment及可能dump config的日志路径，发布新fork前清理当前代码和打包内容；原提交仅用于受控追溯。

## 容器和UI边界

现有Dockerfile.rcp构建了Go二进制却没有复制到最终stage，且WORKDIR与baseline相对路径冲突，不能直接作为可用部署镜像。M0记录问题并提供headless运行契约，M5完成容器。

`_dist` 是指向作者macOS绝对路径的symlink。第一阶段不以UI成功为前提；可选UI需重新build frontend并指向可移植的真实产物。不要复制Windows虚拟环境、node_modules或失效symlink来“迁移环境”。

## 验收

- 从干净Linux环境按锁安装成功，两个包均来自固定fork。
- 公共契约0.1的类型、校验和examples测试通过，供M1至M4使用。
- 离线preflight无外部LLM请求，缺少binary/data时精确报告所缺路径。
- launcher从不同cwd解析同一数据并选出同一agent集合。
- 小型mock仿真输出run manifest、状态和日志并正常退出，不遗留本次创建的服务。
- 交付来源SHA、依赖锁、文件hash清单、已知历史复现差距，以及M1至M4可直接引用的接口提交。
