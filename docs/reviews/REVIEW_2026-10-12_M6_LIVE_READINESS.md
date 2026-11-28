# M6 真实LLM小试准备：独立复核

日期：2026-10-12。主项目cea212b，vendor e3479ee。

**结论：needs_fixes（M6新增真实调用准备）。当前保留已验收离线基线结论，真实推理在下述预算、profile及探针判定修复后再开始。**

## 当前是否已经运行、运行在哪里

现有记录一致表明尚未进行真实模型推理。SWE-2试过live入口的缺密钥失败路径；该失败发生在客户端创建阶段。正式共享账本仍为attempts=1（此前Codex的GET /v1/models鉴权）、input_tokens=0、output_tokens=0、wall_started_at=null、stage_attempts={}。此前鉴权返回200并确认目标模型可见。

本轮Codex没有读取密钥或发送真实API请求。独立复核全部使用固定快照、清空真实凭据环境及HTTP MockTransport。真实共享账本未修改。

首轮部署安排：

| 部分 | 运行位置与算力 |
|---|---|
| AS1居民、协调器、仲裁、热模型、日志 | 本地WSL，CPU |
| Qwen语言模型推理 | 经HTTPS调用RCP AIaaS；推理算力由服务端管理 |
| JAX热物理批量后端 | 可选；当前runner直接创建CPU参考ThermalBackend |

因此首轮无需上传项目到RCP或申请自有GPU。本机无需GPU。`JAX_PLATFORMS=cpu`可以在CPU上运行JAX相关测试；出现JAX依赖不表示当前闭环使用GPU。后续自托管模型与热物理GPU批处理分别评估。

代码依据：`/home/zhang/llm_abm/src/urban_energy/simulation/runner.py:581`；`/home/zhang/llm_abm/src/urban_energy/thermal/backend.py:1`；可选模块为 `/home/zhang/llm_abm/src/urban_energy/thermal/jax_backend.py`。

## 已确认交付

- 固定版本全量回归：**501 passed，0 failed，0 skipped，3项依赖弃用警告，48.52秒**，JAX显式CPU。
- live-smoke/live-probe入口、三阶段配置、AS1 endpoint adapter、profile选择、账本与telemetry结构均已实现。
- endpoint在offline路径被拒绝；缺密钥会在发请求前失败。
- 正常请求次数上限有效：mock预算只允许1次时，后续逻辑调用被拒绝，实际HTTP仅1次。
- 工具调用返回ChatCompletion，无tools且content为空时明确报错；HTTP资源所有权方向正确。
- 原资料中Basic池、model、预算与ID1/2授权继续有效，无需重复询问。当前问题是实现尚未兑现这些控制条件。

## M6-01 [P1] token、失败预留与墙钟硬限尚不成立

关键位置：`/home/zhang/llm_abm/src/urban_energy/behavior/llm/live_budget.py:130`、`:197`、`:234`；`/home/zhang/llm_abm/src/urban_energy/behavior/llm/client.py:637`起。

| 独立反例 | 实际结果 | 后果 |
|---|---|---|
| 连续3次timeout，usage未知 | attempts=3，输入/输出token均0 | 失败预留被释放，未按声明保守记账 |
| timeout后重试成功 | 2次attempt仅记最终成功的11/7 tokens | 首次可能已经消费的token被漏记 |
| output总额16、预约16，请求max_tokens=32 | 返回24输出token仍success，stopped_reason=null | 单次请求即可越过总上限 |
| original省略max_tokens | 同样能出现24>16越界 | 固定预约不能约束服务端可能输出长度 |
| 已持久化1次在途预约、attempt cap=1，然后新实例重载 | reserved计数清零，再次允许请求 | 发送后结算前崩溃可重复获得额度 |
| wall_seconds=0.02，mock请求约0.067秒 | 请求成功且未停止 | 总墙钟限制未传递给正在执行的HTTP |

失败路径释放rin/rout后仅累计rec实际usage，未知usage通常为0。成功重试也只保留最终成功usage。共享加载忽略reserved字段；固定1024输出预约没有与实际max_tokens或剩余额度关联。输入chars//4是估计，不能直接视为可证明的token上界。

修复要求：

1. 以实际provider attempt为记账单位，区分完成、失败未知、在途；未知usage保留保守费用/token占用，成功重试只结算属于该次的预约。
2. 在发请求前根据实际发送的输出上限和剩余预算建立可靠预留。original的参数形式继续保留；缺少可靠上界时明确拒绝，或使用经声明的模型服务上界，不能静默改参数。
3. 崩溃恢复保留/保守结算在途请求，不自动归零；跨阶段和checkpoint恢复保证已消耗状态单调。
4. 将整轮剩余墙钟传给排队、HTTP、退避和取消机制；到期受控停止并保存一致状态。
5. 补上述反例及低余额、失败后成功、取消、重载账本的测试。

证据：验收目录budget_review/probe_budget.py、results.json、probe.log。仅HTTPmock，无真实费用。

## M6-02 [P1/P2] original请求形态被统一修改，smoke覆盖边界过宽

位置：`/home/zhang/llm_abm/src/urban_energy/behavior/llm/client.py:665`至`:684`；`/home/zhang/llm_abm/src/urban_energy/behavior/llm/as1_live.py:57`、`:177`至`:186`。

原vendor请求对max_tokens、top_p、frequency_penalty、presence_penalty发送null；新adapter的original请求均省略这四项。HTTPmock与原调用对照证实差异。D35将两者称作语义无差，当前没有真实端点证据，且用户已明确要求保留缺省形式。original应忠实保留原请求；如smoke需要省略null，限定在显式smoke profile并列入差异。

smoke只限制外层键extra_body，内层任意字段可进入SDK并覆盖核心请求。独立传入extra_body.model/messages后，实际wire变成替换模型和替换消息，客户端配置仍显示原模型。

修复要求：精确限制允许覆盖的字段路径，例如chat_template_kwargs.enable_thinking；禁止通过extra_body覆盖model、messages、tools、tool_choice、输出上限等独立控制项。验证original→smoke→original无配置残留，preview与实际wire一致，非法字段在发请求前失败。

次要归因问题：as1_live.py:230把tick=0转成空字符串，且运行时current_tick目前接收elapsed_s。应明确区分tick_id与elapsed_s，保持首tick可追踪。

证据：profile_review/profile_httpmock.py、results.json。测试中未读取或使用真实凭据。

## M6-03 [P1/P2] 阶段A会把无效JSON和缺失tool call误判为通过

位置：`/home/zhang/llm_abm/src/urban_energy/simulation/cli.py:445`之后的结果收集，以及`:495`之后的ok判断。

独立mock让：
- plain_text返回NOT_READY；
- JSON请求返回this is not JSON；
- forced tool请求仅返回普通文本、tool_calls=[]；
- 错误测试返回400。

live_probe仍返回0。当前判定只比较是否发生异常与expect是否为error，没有验证各类响应的实际内容。

修复要求：为每种probe明确断言。JSON实际解析并验证字段/类型；forced tool检查tool_calls非空、指定函数、参数JSON及预期数值；错误probe限定预期HTTP错误，超时/连接故障不算能力通过。thinking验证分别记录参数是否发送、服务是否接受、响应是否能证明生效；无法判断时标unknown，避免只凭HTTP200判通过。检查finish_reason和截断。

证据：验收目录probe_validation.py、probe_validation/results.json；5次mock请求，真实网络请求0，最终错误地rc=0。

## 建议下一步

SWE-2先修M6-01至03，保留现有AS1、物理、时间及随机状态设计。重新提交固定版本、501项回归和上述独立反例通过证据。Codex再按已确认的RCP Basic并发1与预算执行阶段A；A的能力与参数检查通过后推进1人3tick和2人12tick。

运行继续留在本地WSL CPU；本轮不需要RCP容器部署或本机GPU。密钥在正式启动进程中加载，现有缺密钥失败日志不表示密钥文件无效。

## 环境与证据

主项目：cea212b113e528ccf654ee46cd4b2ea1d187e48f。
Vendor：e3479ee27e2d35195c55ad18a89bb275ad1249ba。

开始时源码无未提交修改；live_smoke交接目录及此前Codex报告为既有未跟踪文件，已保留。新增本报告及隔离输出，不修改正式实现。

解释器：`/home/zhang/llm_abm/.venv/bin/python`，WSL Linux/Python3.12.3。全量复跑显式JAX_PLATFORMS=cpu，真实API-key环境变量清空。未读取密钥文件。

验收目录：`/home/zhang/llm_abm/outputs/codex_review/2026-10-12_cea212b`。
含verification.json、final-checks.json、pytest.xml/tests.log及budget_review、profile_review、probe_validation证据。

本地WSL Bash复现：

```bash
cd /home/zhang/llm_abm/outputs/codex_review/2026-10-12_cea212b/source
export PYTHONPATH="$PWD/src"
export URBAN_ENERGY_ROOT="$PWD"
export PYTHONDONTWRITEBYTECODE=1
export JAX_PLATFORMS=cpu
export RCP_API_KEY=""
export OPENAI_API_KEY=""
export DEEPSEEK_API_KEY=""
/home/zhang/llm_abm/.venv/bin/python -m pytest tests/ -q -ra -p no:cacheprovider
/home/zhang/llm_abm/.venv/bin/python ../budget_review/probe_budget.py
/home/zhang/llm_abm/.venv/bin/python ../profile_review/profile_httpmock.py
/home/zhang/llm_abm/.venv/bin/python ../probe_validation.py
```

独立probe退出0表示证据采集完成；其results中的失败机制决定验收结论。
