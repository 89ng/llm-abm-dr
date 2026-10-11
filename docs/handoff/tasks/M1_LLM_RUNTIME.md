# M1 LLM 居民链路与舒适决策

在固定AS1 fork上保留已有persona和日程机制，修正调用链、提升API可靠性，并接入共同的舒适观测与动作契约。先阅读公共接口、热控制规格和回放测试要求。

## 所有权

负责 `src/urban_energy/behavior/llm/`、`src/urban_energy/telemetry/llm/`、对应测试，以及AS1 fork中LLM、EnergyAgent和明确选定的community行为链修改。不得另写热平衡/COP/供暖控制器；通过M0 contracts与M2通信。交叉目录变更通过集成负责人协调。

## 基线修正先行

实际入口是community EnergyAgent。把workday、meal_type、跨日绝对时间和调查约束接到实际运行的context；保留唯一权威实现或明确委托关系。测试渲染prompt，必要字段缺失直接失败，不悄悄渲染成Don't know。

记录原样fork与修正后基线的差异。修正后重测日程/活动指标；不把新结果标成原论文精确复现。人物选择、prompt模板、memory、needs参数与模型设置全部版本化。

## API 层

保持文本、JSON、tools及强制tool_choice。现有dispatcher需要真实tool_calls，HTTP200或JSON字符串不能替代验收。

支持可配置OpenAI-compatible endpoint；旧provider=vllm只是接自定义base_url的标签，不意味着必须自建vLLM。默认只选一个明确开放权重模型，不把不同模型放进轮询配置混为一个实验。居民与辅助模型若不同，要明确角色并分别统计。

必须实现：

1. async函数中异步退避，消除time.sleep阻塞。
2. 连接/读取/排队/单次尝试/总deadline的清晰关系，消除60秒配置被300秒默认覆盖的歧义。
3. 可重试错误分类、Retry-After、抖动、有限尝试，避免SDK重试乘以外层重试。
4. 按账户/endpoint/model配额组的统一并发预算；多实验共享账户有同一个协调入口，分别管理需要的RPM/TPM。
5. thinking及provider特定参数的受控传递，记录实际发送设置；模型不支持时显式错误。
6. queue/service/end-to-end latency、p50/p95/p99、成功/失败/重试、输入/输出token和缓存命中统计。
7. 取消和失败时释放许可、关闭连接和本次actor，不产生无限等待。
8. 默认不使用替代模型，不输出完整prompt或密钥到公共日志；调试数据留受控路径。

AS2的自适应并发可借鉴，但必须有全账户硬上限。AS2默认居民、coder、embedding可能使用闭源型号；本项目任何迁入组件都要显式设置开放模型或离线替代。

## 舒适反馈

增加独立thermal_sensation、discomfort_duration、comfort_reference、last_action_outcome、DR状态和控制请求。energy_satisfaction原本表示疲劳，保持原义。

每个物理检查点用普通程序更新触发标记。把舒适/DR检查放在“当前活动未结束就return”之前；长时间睡眠或工作仍能响应必要事件。事件包括计划结束、到家、DR到达、持续越界和控制未生效。

政策看到当前快照和权限，提出hold、local_setpoint、DR接受/拒绝/退出等明确动作；不直接更改温度、供热或评价舒适带。有效行为动作通过resolver生效，拒绝结果进入下一次决策。

M2只返回舒适状态，不代替LLM作人类决策。相同接口也供M4问卷参数化策略及未来随机生成器使用。

## 调用减少的实验开关

当前reflect_to_environment在每步活动完成检查之前可能调用LLM。加入 `reflection_policy=legacy_every_tick|event_only|periodic`，保持legacy模式可追溯。事件模式减少重复调用，但必须作为行为消融，而非无损优化。

同样记录thinking、prompt压缩、记忆选择和最大输出。稳定的公共prompt前缀可帮助供应商缓存；不跨居民缓存完整回答。活动已确定且没有事件时执行已有计划，不额外调用LLM判断是否该思考。

## 独立测试

用本地mock endpoint测试文本、JSON、tool call、429、5xx、超时、取消和乱序完成。模拟一个请求退避时其他请求仍能完成。实际in-flight不得超过总上限。

用scripted API fixture输入冷环境和DR事件，检查请求包含当前comfort、权限和上次结果，并输出可被resolver接收的调整。对长活动中途插入温度事件，证明会在允许检查点响应。此测试不依赖真实API。

真实API小试在预算明确后进行：先少量固定prompt，再少量居民和几个tick。比较10/25/50/100/200并发时受账户额度约束的真实吞吐，不能仅看最大并发数字。

## 验收与交付

交付修正后基线manifest、adapter、调用统计、离线故障测试和小试报告。行为层报告每人每天调用/token、活动频次与时段、约束违例、DR参与/退出和舒适代价。把工程修复与行为策略改变分成独立提交和结果表。
