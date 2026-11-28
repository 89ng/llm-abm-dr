# RCP 小试执行补充：保留原版 API 调用约定

> 最新执行分工与预算范围：用户已同意免费池小试token监测/告警与正式实验独立配置，具体见 `/home/zhang/llm_abm/docs/handoff/12_M6_SHARED_DR_REPAIR_PROMPT.md` 和同目录授权JSON。含DR真实小试等待共享DR离线验收；接口/无DR小试按对应M6检查放行。下文保留原兼容性要求和交付前历史状态，当前profile已实现并完成0f8bcca的mock复核。

本补充供 SWE-2 实现者和 Codex 验收者使用。它延续真实小试准备任务，补充用户关于“保留原版API call形式、通过明确argument切回”的要求。原接入资料为 `/home/zhang/llm_abm/docs/live_smoke/RCP_CONNECTION_2026-10-12.md`；其“密钥未创建、预算与人物未确认”的状态由本补充更新。

## 已确认配置与授权

- 服务：EPFL RCP AIaaS；申报配置为ETHOS / Basic / Personal，首轮并发1。鉴权检查本身未返回单位/池属性，不将其当作池类型证明。
- endpoint：`https://inference.rcp.epfl.ch/v1`；model：`Qwen/Qwen3.6-35B-A3B-fp8`。
- 本机密钥文件：`/home/zhang/llm_abm/llm_abm_smoke_apikey.txt`，启动进程内加载为RCP_API_KEY；禁止打印值、写入配置或提交Git。
- 2026-10-12独立鉴权：一次GET /v1/models返回200，列表含目标model。没有进行模型推理。文件已设为0600，并通过.gitignore排除。
- 用户本轮已明确同意：总计200次请求尝试、100万输入token、10万输出token、模型小试执行窗口1800秒，任一先到即停止；所有阶段和重试共享额度，恢复不重置。
- 已完成的鉴权HTTP请求保守计入总请求数，后续剩余199次；模型推理调用0、输入/输出token均0。开发、离线测试和等待交付不启动模型小试窗口。
- 用户允许将源persona ID 1、2的original小传发送到RCP；阶段A继续使用虚构输入。源ID和运行person/household ID按已有映射处理。
- 本轮使用约定的Basic路径；不自动切Premium、其他收费平台或备用模型。RPM/TPM和精确服务revision未知，保持单并发并记录未知项。

机器可读交接记录：`/home/zhang/llm_abm/docs/live_smoke/SMOKE_RUN_AUTHORIZATION_2026-10-12.json`。该JSON为交接元数据，不是现有程序可直接加载的配置。

## 用户新增的实现约束

新增明确选择项：`api_call_profile=original|llm-abm-smoke`，默认original，并提供CLI覆盖 `--api-call-profile`。这个参数目前尚未实现；以下命令是应交付的接口示例。

```bash
# 本地 WSL Bash；待 SWE-2 实现后使用实际交付配置路径
.venv/bin/python -m urban_energy run --config <pilot.yaml> --mode live-smoke --api-call-profile llm-abm-smoke
.venv/bin/python -m urban_energy run --config <pilot.yaml> --mode live-smoke --api-call-profile original
```

明确分离三个维度：

1. 调用方契约：已有AS1/vendor的atext_request参数与返回语义，保持兼容。
2. api_call_profile：仅决定是否注入本次smoke明确列出的请求参数差异。
3. 服务与运行控制：endpoint、model、凭据、并发、预算、deadline、故障与恢复，独立配置。

切回original恢复调用参数约定；endpoint/model仍由对应配置控制，总预算和并发限制继续有效。

### original

以已验收基线c105cf2/e3479ee的实际调用方为对照，保留：

- messages、人物小传与prompt；自由文本/JSON/tools及tool_choice选择；
- 调用方传入的temperature、max_tokens、top_p、frequency_penalty、presence_penalty、thinking/provider_options，以及未给值的语义；
- NOT_GIVEN、None、显式值的区别；
- 无tools时返回字符串，显式tools路径返回完整ChatCompletion；对应错误行为保持明确。

AS1温控hook原本显式使用JSON response_format，应照常保留；其他调用是否使用JSON由原调用方决定。不要把所有请求强制转换成统一格式。

当前LLMClient还需要补齐某些vendor参数的透传。保留原atext_request接口，不通过改写调用方来绕过缺参问题。已验收的异步、随机流、重试与幂等修复继续保留。

### llm-abm-smoke

只启用明确allowlist中的smoke覆盖，当前RCP候选注入为：

```yaml
extra_body:
  chat_template_kwargs:
    enable_thinking: false
```

此参数在真实服务上是否实际生效仍待阶段A验证。各调用阶段的输出上限等若与original不同，也作为显式smoke覆盖逐项记录；不改messages、persona或调用类别。

不得根据文件名、model字符串或环境变量自动启用smoke。切回original后，即使配置还保留smoke_overrides，也不能继续应用这些覆盖。

两个profile都遵守独立的运行预算。original若缺少可供保守预算预留的条件，应明确指出并停止；不能悄悄注入smoke参数或绕过预算。

## 必须增加的验证

- HTTP mock捕获original请求，与vendor原调用对比：文本、JSON、tools/tool_choice、两种penalty及可选字段省略语义。
- original → llm-abm-smoke → original，第三次请求恢复第一次body，无残留配置污染。
- smoke与original之间仅有allowlist列出的差异；保持messages和persona相同。
- 两种profile返回类型和错误处理兼容；不自动fallback模型、profile或scripted答案。
- profile切换不修改endpoint/model/key来源，不重置预算或并发上限。
- manifest保存profile、基线版本和实际参数差异；展示不含密钥和完整prompt的有效配置摘要。
- profile和有效调用配置绑定checkpoint；恢复时变更profile应拒绝或明确另开run，不能混入同一实验。

## 推进方式

当前主项目仍为c105cf2，live-smoke正式入口、AS1真实endpoint适配器和全程预算控制尚待SWE-2交付。本轮只完成接入资料读取、凭据鉴权与新增约束固化，未改动原API实现或发送模型推理请求。

SWE-2继续完成此前真实小试准备任务，将本补充纳入实现与mock测试；通过后提供固定提交、正式配置和命令。Codex复核参数开关、预算与密钥生命周期后，按上述已确认范围执行阶段A，再推进B/C。无需再次确认本文件已记录的预算和ID1/2授权。

鉴权证据：`/home/zhang/llm_abm/outputs/live_smoke_preparation/2026-10-12/connection_check.json`。
