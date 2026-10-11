# M5 集成 配对验证与 RCP 运行

将M1居民、M2物理、M3回放和M4问卷策略接入一个因果协调器。统一评估后再部署RCP；主机与容器中的路径、资源和模型服务独立配置。

## 所有权

负责 `src/urban_energy/simulation/`、`simulation/action_resolver.py`中的公共ActionResolver、整体checkpoint、`tests/integration/`、容器、RCP配置模板和性能报告。不私自重写其他工作包算法；接口变更通过统一PR和测试。

## 协调器

按公共协议执行快照、事件筛选、并行政策、验证/合并、物理推进、反馈和checkpoint。每个家庭的热状态只更新一次；同户多人的意图按稳定规则仲裁。共享建筑容量只在明确建模配置下集中分配。

行为600/900秒网格不限制物理子步。已知事件和控制到期切分区间，舒适触发在检查点及时交给政策。所有外部等待不改变模拟时间。

将AS1原来的推进和新增thermal推进协调为单一权威时钟，避免两个引擎各自推进一次。checkpoint保存城市环境可恢复状态；若城市模拟器无法完整恢复，不得只恢复热模块后宣称端到端无损resume，应声明受支持的恢复边界并保留受控重放路径。

## 目标 CLI

以下是需要实现的用户入口，参数名在M0冻结后保持一致：

~~~bash
# 本地 WSL Bash 或 RCP 容器 shell
python -m urban_energy preflight --config configs/synthetic.yaml --offline
python -m urban_energy replay --config configs/synthetic.yaml --mode fast
python -m urban_energy replay --config configs/synthetic.yaml --mode paced --sim-seconds-per-wall-second 600
python -m urban_energy run --config configs/llm_smoke.yaml --mode live-smoke
python -m urban_energy resume --run-dir outputs/RUN_ID
python -m urban_energy benchmark --config configs/paired_comparison.yaml
~~~

每个run独立目录含manifest、输入hash、行为/决定/执行trace、物理/舒适结果、统计、失败与降级记录。默认offline命令不需要key；live-smoke设置人数、步数、费用/token/request预算和终止方式。

## 集成顺序

- scripted policy加synthetic建筑，四控制模式全部闭环；
- 两种adapter注入相同标准动作，证明共享物理一致；
- archived 10人48h轨迹及15分钟合法小样本回放；
- 问卷参数化反馈策略加回放活动的闭环，多seed和恢复；
- LLM mock集成，再受控真实API小试；
- 本地984户数据质量合格子集和RCP规模测试；
- 同事生成器到达后替换adapter，保留其算法与来源标识，重跑共同验收。

## 速度与行为对照

工程层比较非阻塞重试、配额和存储；行为层另比较反思频率、事件策略、prompt长度、thinking。不要一次改变模型、框架和行为机制后仅报总加速。

记录每仿真日墙钟时间、每人调用/token、有效in-flight、p50/p95/p99延迟、429/失败/降级、人群活动指标、舒适、DR接受/退出及恢复电能。相同固定fixture在改变并发和运输节奏后结果应一致；真实LLM不要求逐字相同，而比较重复运行分布。

共享账户使用全局配额。RCP AIaaS公开服务面向交互，批量正式实验需商定服务或使用CaaS专用推理。API供应商与模拟运行位置独立：RCP上的CPU模拟也可调用外部开放模型API。

## 容器和 RCP 路径

WSL源 `/home/zhang/llm_abm` 是开发代码，不是RCP存储路径。部署时由用户给出远程项目/共享存储位置；容器推荐只读 `/app` 代码、只读 `/data` 数据、可写 `/outputs` 结果。在run manifest中记录实际host到container映射，配置中用容器路径。

不要照搬旧testjob2.yaml的账户、镜像、UID/GID和路径。参考本项目现有RCP材料后由用户提供可用project、registry、存储和资源池。只在对应授权下推送镜像、上传数据和提交资源任务。

修复Dockerfile.rcp中的Go构建产物未COPY、工作目录和数据路径错配，固定基础镜像和模拟器hash。headless容器先通过离线fixture；UI后续单独验证。LLM API运行不必占用GPU；JAX重复物理计算和自托管推理分开申请资源、分别计时。

上传前检查源文件hash和目标清单，传输后复核；不传本地venv、node_modules、缓存、密钥或整个Windows材料目录。输入只读，结果带run_id。

## 完成条件

验收矩阵全部必要项有结果；四控制器与两类政策接口均可用；1R1C主线与2R2C可选项有清晰配置和参数限制。随机生成器尚未交付时，明确完成的是问卷舒适反馈子模型与活动回放组合，以及后续生成器adapter接口。

最终交付一个全新Linux环境可遵循的安装和运行指南、离线fixture、版本锁、RCP模板、性能与科学假设报告。未实际执行的GPU/API/RCP步骤标为待执行，并给出具体命令和缺失条件，不用推测填结果。
