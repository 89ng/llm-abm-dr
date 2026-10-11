# 源码与资料索引

历史参考脚本按manual移动到references/legacy，项目材料在references/project。行号针对固定源码起点；修改后用函数/类名定位并更新交接记录。

## AS1 活跃基础

仓库 https://github.com/HildrRipple/AgentSociety ，SHA `d63b794f75241b1300bc8727f50623177df4c26d`。

| 文件或位置 | 意义 |
|---|---|
| Baseline_test/config.py 409至458 | 模型、200并发、500人、288×600秒 |
| packages/agentsociety/agentsociety/llm/llm.py 201至239 | 异步方法中的阻塞退避 |
| 同文件254至270和398 | actor池与共享semaphore |
| 同文件361及调用链 | 请求级300秒超时与配置覆盖问题 |
| packages/agentsociety/agentsociety/simulation/simulationengine.py 1544至1680 | 并行居民、消息、保存、环境推进 |
| packages/agentsociety/agentsociety/message/messager.py 71至119 | 内存消息队列 |
| packages/agentsociety-community/agentsociety_community/agents/citizens/cityagent/energyagent.py 186至250 | hook和每tick能耗记录 |
| 同目录societyagent.py 324至352 | 环境反思、活动提前返回、needs顺序 |
| 同目录needs_block.py 372 | energy_satisfaction是疲劳 |
| core cityagent/blocks/plan_block.py 237及287 | meal_type/workday增强的另一实现 |
| packages/agentsociety/agentsociety/agent/prompt.py 102至104 | 缺context回退Don't know |
| packages/agentsociety/agentsociety/agent/dispatcher.py 121附近 | 强制tool choice动作分派 |

M0核对root workspace、包pyproject与uv.lock版本不一致；M1确认真实导入后再修正定制逻辑。

## AS2 设计参考

仓库 https://github.com/tsinghua-fib-lab/AgentSociety ，SHA `8cc5bb9a9c27d039ec5519375db9d73ccf508cba`。

| 文件 | 意义 |
|---|---|
| packages/agentsociety2/agentsociety2/config/config.py 439至475 | 批任务、默认256、初始16并发 |
| config/llm_dispatcher.py 566至590 | 每运行时AIMD，没有账户级硬上限 |
| society/society.py 796至839 | 居民批次汇合后推进环境 |
| env/base.py 382 | concurrency_safe默认False |
| env/router_base.py 389 | 各环境step使用gather，注册顺序不是依赖顺序 |
| agent/person.py 493至559 | 每tick observe和ReAct，迁入需保留事件gating |
| CHANGELOG.md 2.9.1及2.9.3 | 环境锁、并发、模板缓存优化及同步exec限制 |

AS2自报性能是其内部实现优化，不是本项目迁移收益。参考论文 https://arxiv.org/abs/2607.11895 。

## 本地旧能源实现

源位置为Windows材料根下geospatial_explore/scripts，目标为references/legacy/scripts。

| 文件 | 需要理解或修正的内容 |
|---|---|
| simulate_energy.py 209至266 | 整栋面积用于单户的旧逻辑 |
| 同文件402及414 | comfort等级映射为固定温差的旧假设 |
| 同文件475附近 | 缺基准时使用当前室温，不能作为固定偏好 |
| 同文件371及550附近 | 电器空调和HVAC供冷重复计量风险 |
| 同文件686至705 | 仅按t排序忽略day的跨日回放问题 |
| simulate_hvac_flexibility.py 93至116 | 单户面积与signature缩放 |
| 同文件120至145 | 载能分类与unknown电加热回退 |
| 同文件148至194 | 一次性DR意愿/时段/幅度抽样 |
| 同文件238至260 | 容量受限理想室温控制 |
| join_qbuilding_to_hvac.py | 实际用行顺序映射；旧docstring不应作为ID事实 |
| generate_agents.py 995至1005 | survey_preferences导出不含所有时段/幅度/委托字段 |

## 项目依据与边界

- Workshop正文及references.bib位于references/project，DOI https://doi.org/10.1145/3765611.3815494 。
- Breif Guide基于1.5.4；其root editable安装说明需要按M0修正。
- 旧hvac_flexibility_simulation.md保存历史假设，不作为新模型载能/反弹结论的权威。
- 已讨论的共同原则完整收敛在本包的热控制和接口规格，外部SWE-2不需要访问原聊天。
- WSL https://learn.microsoft.com/en-us/windows/wsl/filesystems 。
- DeepSeek历史版本 https://api-docs.deepseek.com/updates/ 。
- API配置和限额执行前查 https://api-docs.deepseek.com/quick_start/rate_limit/ 和 https://docs.deepinfra.com/account/rate-limits 。
- RCP批量服务边界 https://wiki.rcp.epfl.ch/home/AIaaS/General 。

研究文献、技术案例与工程先验必须分别标记。原始问卷和预测字段不能自动赋予未知设备权限、具体舒适温度或真实响应率。
