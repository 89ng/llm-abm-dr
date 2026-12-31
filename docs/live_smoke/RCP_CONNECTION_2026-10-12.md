# RCP 并发一真实小试接入资料

> 本页记录 2026 年 10 月的小试准备情况。当前使用请先看[最新连接说明](../reviews/REVIEW_2026-12-30_RCP_ICP.md)，在 Portal 核对已有密钥、精确模型 ID、并发和费率。自托管 Qwen4 走 CaaS，以下 AIaaS 的配置只适用于托管推理。

首轮可使用ETHOS单位下的Basic personal key，调用RCP常驻的Qwen3.6 35B A3B FP8。Basic池免费且并发为1，适合本次有限的接口与闭环原型检查。完整批量实验另行安排资源。

## 可交给实施与验收智能体的配置

以下为2026年10月12日门户和文档核对结果；作为接入信息使用，由live-smoke实现映射到其正式配置schema。

| 项目 | 已确认值或状态 |
|---|---|
| 服务 | EPFL RCP AIaaS，OpenAI-compatible Chat Completions |
| 建议单位与密钥 | ETHOS / Basic / Personal，尚未创建 |
| API model ID | `Qwen/Qwen3.6-35B-A3B-fp8` |
| 官方权重名称 | `Qwen/Qwen3.6-35B-A3B-FP8` |
| 门户模型状态 | ready，24/7，basic，completion，tools，vision |
| 内网base_url | `https://inference.rcp.epfl.ch/v1` |
| 外网base_url | `https://inference-rcp.epfl.ch/v1`，只开放部分路径和HTTP方法 |
| 本次建议endpoint | 内网地址；当前WSL可达，校外使用需确保EPFL/VPN路由持续可用 |
| 密钥环境变量 | 建议 `RCP_API_KEY`；本次检查的新WSL进程及login shell均未导出 |
| 并发 | Basic每key允许1；本轮所有调用阶段共用一个许可 |
| RPM与TPM | 所读门户/文档没有给出数值；创建key后确认实际配置，不按无限理解 |
| Portal版本 | 1.9.0，仅指门户版本 |
| 模型revision、推理服务版本 | 门户未显示精确revision、vLLM版本及tool parser配置，暂记unknown |
| checkpoint/量化复现信息 | 官方checkpoint名、FP8与API model ID分别记录；文件名不能代替权重commit hash |

两个base_url中的点和连字符不同，应按上表精确使用。

## 账户与访问池

本次查看中，Personal表和当前EDCE上下文的Application表均无key。New Key表单提供EDCE和ETHOS：EDCE仅有Student；ETHOS可选Basic、Premium，Basic下可选Personal。

Qwen首选模型带basic标签，未带student标签。建议在创建表单明确选择ETHOS、Basic、Personal；当前网页顶部选中的EDCE不应被直接当作本试验的密钥单位。

Basic页面注明免费并受fair usage约束。消费页仍会按CHF展示参考用量，免费池的这些显示值用于信息统计。Premium personal为5并发，Premium application为20并发；本次无需申请Premium。

门户与wiki将AIaaS定位为交互及原型试验。请保持本轮小试的有限规模；高吞吐离线生成使用商定服务或CaaS。

## 网络和凭据检查

从本地WSL发出的无认证GET `/v1/models`结果：

- inference.rcp.epfl.ch：DNS解析成功，TLS连接成功，HTTP401。
- inference-rcp.epfl.ch：DNS解析成功，TLS连接成功，HTTP401。

这证明当前进程可到达认证入口。带key的鉴权、模型访问及Chat Completions能力仍在阶段A验证。

未读取任何密钥值。候选RCP_API_KEY、EPFL_RCP_API_KEY、EPFL_API_KEY、OPENAI_API_KEY、DEEPSEEK_API_KEY在此次fresh进程和login shell中均未导出；项目根未见.env/.env.local。此检查范围不包括其他已运行终端或进程的私有环境。

## 关闭thinking

Qwen官方vLLM/SGLang接口示例采用：

~~~python
extra_body={"chat_template_kwargs": {"enable_thinking": False}}
~~~

RCP的代理是LiteLLM，推理后端文档列vLLM等引擎。阶段A需验证参数确实被接收和生效，状态先记pending_live_probe。不得把只返回HTTP200当成非思考、JSON或tool calls均通过。

`extra_body={"enable_thinking": False}`属于阿里云Model Studio格式；文本中的/nothink也不是Qwen3.6的受支持切换方式。不要把其他平台开关直接套入RCP。

保留逐调用的文本/JSON/tools语义，测试真实message.tool_calls及指定函数名称和参数。单次输出上限按规划、反思、认知和温控分别配置。官方长输出示例不作为本项目预算值。

## 计价与整轮上限

Qwen门户U1参考价，单位CHF/百万token：未缓存输入0.0322，缓存输入0.0032，输出0.0965。按100万未缓存输入加10万输出，参考用量为CHF0.04185。选用Basic key时按免费池政策处理实际收费；预算日志应分别记录参考token成本和收费方式。

备用RCP模型 `deepseek-ai/DeepSeek-V4.1-Flash-fp8` 同样ready/24/7/basic/tools，U1参考价输入0.1671、缓存0.0167、输出0.5014。首轮固定Qwen，备用需要明确另一次配置，不自动跨模型fallback。

以下来自验收方的小试提议，仍待项目负责人确认，尚未授权真实运行：

- 实际并发1；
- provider尝试总计200，含所有重试与所有调用阶段；
- 总输入100万、输出10万token；
- 全程1800秒墙钟上限；
- 若保留CHF2费用防护，需要注明采用实际收费还是目录参考成本计算；
- 任一上限先到即受控停止，resume延续已消耗额度。

## 数据范围建议

阶段A全部使用虚构输入。阶段B可选原始source persona ID `1`，阶段C使用`1`和`2`，源文件为 `/home/zhang/llm_abm/data/local/raw/personas/agentsV3.json`。两个记录均存在且background_story非空。

以上只是接口小试候选，尚待负责人确认可以把这两份原版小传发送至RCP。选择不涉及群体代表性。运行时通过已验收的映射找到对应runtime/person ID，不把source ID与household ID直接混用。未确认前，可继续用虚构persona完成全部离线测试和入口开发。

## 用户需要做的操作

1. 在 https://portal.rcp.epfl.ch/aiaas/keys 打开New API key。名称可用llm-abm-smoke，Unit选ETHOS，Pool选Basic，Usage选Personal，核对后提交Request。当前检查只读取了表单，没有提交申请。
2. 在实际启动小试的WSL进程中提供RCP_API_KEY。无需把key发进聊天。
3. 确认上述整轮上限和原版小传ID1、2的RCP使用范围。

本地WSL Bash可用隐藏输入临时配置当前终端：

~~~bash
read -r -s -p 'RCP API key: ' RCP_API_KEY
printf '\n'
export RCP_API_KEY
python3 -c 'import os; print("RCP_API_KEY is set:", bool(os.environ.get("RCP_API_KEY")))'
~~~

该export对当前shell及其后续子进程有效。另一个已启动的Codex/Devin进程不会自动继承。正式launcher应在同一终端启动，或从用户配置的受控secret入口读取并导出给运行进程；验收者只检查变量可读状态。

## 供 SWE 2 使用的无密钥参数摘要

~~~yaml
service: rcp_aiaas
unit: ETHOS
pool: basic
key_usage: personal
base_url: https://inference.rcp.epfl.ch/v1
model: Qwen/Qwen3.6-35B-A3B-fp8
api_key_env: RCP_API_KEY
concurrency: 1
extra_body:
  chat_template_kwargs:
    enable_thinking: false
thinking_verification: pending_live_probe
rpm_limit: null
tpm_limit: null
credential_ready: false
live_run_authorized: false
persona_data_authorized: false
~~~

摘要字段是交接信息，不要求现有程序直接接受该YAML。入口准备好后由验收Codex复核正式schema、环境变量、预算授权和数据范围，再执行阶段A。

## 来源

- 当前模型目录 https://portal.rcp.epfl.ch/aiaas/models
- 当前密钥页面 https://portal.rcp.epfl.ch/aiaas/keys
- RCP接口文档 https://wiki.rcp.epfl.ch/home/AIaaS/Technical
- 免费池、批量用途与计费 https://wiki.rcp.epfl.ch/home/AIaaS/General
- 并发与缓存计费FAQ https://wiki.rcp.epfl.ch/home/AIaaS/FAQ
- Qwen官方FP8模型卡 https://huggingface.co/Qwen/Qwen3.6-35B-A3B-FP8

服务状态和访问池在执行前再次核对。当前完成的是接入资料与无凭据连通性检查，没有生成新key或进行模型推理。
