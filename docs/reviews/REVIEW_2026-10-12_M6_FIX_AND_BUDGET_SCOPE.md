# M6 修复复验与预算适用范围

日期：2026-10-12。主项目0f8bcca，vendor e3479ee。

**结论：M6-02、M6-03可关闭；M6-01的失败记账、崩溃恢复及墙钟中止反例已修复，仍有一项预算语义待校正。总体暂记needs_fixes，剩余范围限于“估计预留”与“严格上界”的区分，不需要继续扩建复杂计费系统。**

200次请求、100万输入、10万输出、30分钟是用户批准的首次接口小试范围。它们不是正式多Agent实验的科学设置，正式实验应有独立运行配置，以完成预定人数、时长和重复次数为目标。

## 独立复验结果

- 固定快照全量 **552 passed，0 failed，0 skipped，3项依赖弃用警告，49.90秒**，JAX显式CPU。
- original请求body与vendor原调用一致，四个null恢复；original→smoke→original复原。
- model/messages/tools/max_tokens等未批准extra_body覆盖以及错误类型在发送前拒绝。
- tick_id与elapsed_s分列，首tick为0。
- 阶段A的17个构造响应case按预期判定：有效文本/JSON/tools通过，坏内容、缺字段、错误类型、缺tool、错误函数和length截断失败；400/422与401/500/无HTTP状态区分；thinking证据不足明确unknown。
- 未知usage失败保守占用、失败后成功两次分别记账、在途崩溃重载、取消和损坏账本均已修复原反例。
- 显式max_tokens=32但剩余输出额度16时，发请求前拒绝，HTTP=0。
- 墙钟限制0.02秒时，在途mock约0.023秒被截断；请求次数限制继续有效。

本轮全部为HTTP MockTransport和本地测试，未读取真实密钥或发起推理。正式账本仍为attempts=1（此前鉴权GET）、输入/输出token=0、wall_started_at=null。

## 尚待校正：默认输出上界实际上没有约束服务端

位置：`/home/zhang/llm_abm/src/urban_energy/behavior/llm/live_budget.py:337`；`/home/zhang/llm_abm/src/urban_energy/behavior/llm/client.py:718`；`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:479`。

当调用方省略max_tokens时，default_output_ceiling只用于本地账本预留。original仍发送max_tokens:null，没有把该数字施加给服务端。因此它不会主动截断模型回答，也不能作为已经执行的服务端最大输出长度。

独立mock反例：default_output_ceiling=16、整轮输出预算16，实际返回24token后调用成功，账本output=24且stopped_reason=null。交付配置中的2048具有相同性质；未见RCP服务端默认输出确为2048的证据。

输入端cl100k_base×1.25也是跨模型估计，当前目标为Qwen。没有该分词器、chat template与Qwen服务计数的一致性或上界证明。结构性mock验证估计值可以低于服务端usage；这项测试没有声称已经测出真实Qwen的低估比例。

两者应明确为estimated reservation，或者由经验证的实际请求/服务上界支撑，避免把“账本预留了多少”写成“服务最多会生成多少”。不应为解决该表述问题，静默改变original请求。

## 对用户预算疑问的建议

### 免费池、用量记录和账单分别解释

2026-10-12已保存的门户接入记录显示，选择的是RCP ETHOS/Basic/Personal，Basic免费且受fair usage和每key并发1约束。免费取决于服务池；同一模型可在其他池有不同计费方式。密钥鉴权HTTP200只证明访问有效，没有独立验证pool字段。

代码中的reference_cost_chf按目录价折算，仅供比较资源用量；未知usage的保守占用是本地估计，实际usage是服务响应报告的token，实际账单由RCP所属池决定。将报告中的“保守计费”改称“保守用量记账/预留”更准确。

免费Basic的小试无需用参考CHF金额作为停止依据；保留用量和延迟记录即可。任何未知usage估计与实报usage应可分别查看。

### 区分三类限制

| 类别 | 对运行的作用 | 正式实验安排 |
|---|---|---|
| 服务并发/RPM/TPM配额 | 控制可同时发出的请求和服务负载，影响吞吐 | 必须遵守实际额度；需要更快时调整服务容量，而非绕过限制 |
| 单请求timeout、有限重试、连续故障中止 | 防止死等和故障循环 | 保留，但依据模型延迟、冷启动与服务水平配置 |
| 首次smoke整轮200次/30分钟及token阈值 | 限定首次调试的范围，便于及时检查结果 | 不继承到正式实验；按完整实验计划配置或仅告警 |
| 单次max_tokens、thinking、上下文截断 | 可直接改变回答长度、推理过程和行为 | 视为实验条件，固定、记录并检查截断；不因小额参考成本自动缩减 |

总体次数/token阈值主要决定何时停止，达到前通常不改变单次模型输入；单次输出长度和thinking会直接影响回答。中途达到限制的run应标为partial/stopped，保留checkpoint，不能混入完整人群结果或当作居民真实不行动。

### 建议的后续配置方向

- smoke配置保留小规模人数/时长、实际并发1、明确的请求次数和运行窗口，以防接线或重试异常。
- 免费池的总token项可作为用量估计和告警；若仍要求严格上限，则需要实际可验证的输出上界，不能用2048假定代替。
- 正式experiment配置由完整人数、模拟时长、重复次数和模型质量需求决定，保留统计、恢复、服务配额及异常中止。总token/费用限制可选；选择启用时按实验规模设定。
- original/llm-abm-smoke的API形态选择与运行护栏继续独立。不要为了少用token自动改写小传、关闭认知、降低反思频率或缩短计划；这些变化应单独作为行为实验。
- 当前已确认的小试授权文件未修改，本轮也没有更改运行阈值或发起真实推理。上述是配置建议，不代表已解除原上限。

这次剩余工作可以收敛为“准确表达并配置token估计/上限”，随后再复核阶段A。阶段A固定探针的显式max_tokens分支已验证预算接线；B/C存在缺省输出上限的调用，需要先明确采用估计告警还是可靠硬界。

## 证据与复现

主项目：0f8bccad746053ce39736bbb98745fe251573f55。
Vendor：e3479ee27e2d35195c55ad18a89bb275ad1249ba。

验收目录：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_0f8bcca`。
关键产物：verification.json、final-checks.json、pytest.xml、tests.log；budget_review的probe_budget.py/results.json/probe.log；profile_review的profile_and_probe_recheck.py/results.json/run.log。

执行器为Windows PowerShell，实际测试经WSL Ubuntu，解释器 `/home/zhang/llm_abm/.venv/bin/python`。真实API环境变量在子进程清空，未读取key。JAX使用CPU；未安装依赖或修改实现，原始数据保持只读。已有其他对话的交接/研究报告均保留。

本地WSL Bash：

```bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-12_0f8bcca/source
export PYTHONPATH="$PWD/src"
export URBAN_ENERGY_ROOT="$PWD"
export PYTHONDONTWRITEBYTECODE=1
export JAX_PLATFORMS=cpu
export RCP_API_KEY=""
export OPENAI_API_KEY=""
export DEEPSEEK_API_KEY=""
/home/zhang/llm_abm/.venv/bin/python -m pytest tests/ -q -ra -p no:cacheprovider
/home/zhang/llm_abm/.venv/bin/python ../budget_review/probe_budget.py
/home/zhang/llm_abm/.venv/bin/python ../profile_review/profile_and_probe_recheck.py
```

Probe退出0表示证据采集完成，判定以results中各机制的实际结果为准。
