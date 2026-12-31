# EPFL 计算平台整合后，llm_abm 如何连接

**继续沿用现有 SSH、Run:ai 和推理 API。** 跨年后首次使用，先核对官方入口和当前账号能看到的项目与存储，再决定是否需要迁移。本文依据 2026 年 12 月 30 日的官方文档和项目记录。

[EPFL 合并公告](https://actu.epfl.ch/news/a-new-integrated-computing-platform-icp-at-epfl/)将 RCP 与 SCITAS 整合为 Integrated Computing Platform（ICP）的日期定为 **2027 年 1 月 1 日**。校方承诺过渡期现有服务持续运行。查到的操作指南尚未要求在元旦更换域名、重领密钥、搬迁数据或将容器作业改用 Slurm。[集群变更日志](https://wiki.rcp.epfl.ch/home/CaaS/cluster-changelog)最近一项是 12 月 8 日驱动、内核与容器组件升级。

## 按任务选择入口

| 目的 | 当前操作 | 跨年后首次检查 |
|---|---|---|
| 自托管 Qwen4、CPU 仿真或 GPU 训练（CaaS 容器服务） | 校网或 VPN → 本地 WSL 可见终端 → [SSH 跳板机](https://wiki.rcp.epfl.ch/home/CaaS/Jumphost) → [Run:ai](https://wiki.rcp.epfl.ch/home/CaaS/FAQ/how-to-use-runai) → Kubernetes 作业容器 | 核实登录身份、集群、项目、存储、已有任务及配额。仅在认证过期时由本人完成 `runai login` 和单点登录。 |
| 调用校方托管模型（AIaaS 推理服务） | [内网或 VPN](https://wiki.rcp.epfl.ch/home/AIaaS/Technical) 用 `https://inference.rcp.epfl.ch/v1`，校外受限入口为 `https://inference-rcp.epfl.ch/v1` | 在[模型目录](https://portal.rcp.epfl.ch/aiaas/models)核对精确模型 ID、访问池和状态。保留 `RCP_API_KEY`。Basic 并发仍为 1。[批量任务](https://wiki.rcp.epfl.ch/home/AIaaS/FAQ)继续用 CaaS。 |

12 月 30 日 Qwen4 自托管试验使用 Run:ai CLI 2.24.86 的 v1 命令，vLLM 仅在作业容器内监听 `127.0.0.1:8000`。控制器和智能体留在本地 WSL。跳板机只做传输、轻量检查及任务管理，禁止在其上运行智能体或推理服务、设置端口转发。SSH 密钥登录后，若需访问受 Kerberos 保护的共享盘，可由本人按[跳板机指南](https://wiki.rcp.epfl.ch/home/CaaS/Jumphost)运行 `kinit`。

## 第一次重新连接

1. 在[校方操作指南](https://wiki.rcp.epfl.ch/home/CaaS/Quick_Start)及 [Portal](https://portal.rcp.epfl.ch/) 查有无针对 ETHOS 的新通知。现有项目由可见终端接管时，先查原会话的所有者、未完成命令和作业回执。认证期间保留人工模式。若 SSH 主机指纹变化，先由校方确认。
2. 登录后对照下表。以当前账号实测为准。任一关键项不一致时先暂停上传和提交，核实入口、权限或命令版本。已存在的任务先按原作业名查询。
3. 共享盘状态为 `Bound` 时，再核实目录权限。若更换集群或存储，首次获准的短作业需在容器内复核同一份输入清单。重要结果及时转存，[scratch 没有副本](https://www.epfl.ch/research/facilities/rcp/rcp-cluster-status/)。

| 检查对象 | 本项目已使用的基线 |
|---|---|
| SSH 入口与 Kubernetes 上下文 | `jumphost.rcp.epfl.ch` 与 `rcp-caas-prod`。登录后显示的实际主机名可能不同。 |
| Run:ai 项目与 Kubernetes 命名空间 | `ethos-yufzhang` → `runai-ethos-yufzhang` |
| 远端 SSH 共享盘路径 | `/mnt/ethos/scratch/ETHOS-students/yufzhang/llm_abm` |
| 容器内路径 | 持久卷声明（PVC）`ethos-scratch` 挂到 `/scratch` 后，对应 `/scratch/ETHOS-students/yufzhang/llm_abm`。本地 WSL 源码在 `/home/zhang/llm_abm`。 |

<details>
<summary>本人手动登录和只读核对命令（不提交任务）</summary>

Windows PowerShell 调用本地 Ubuntu 的 SSH。已有可见连接可直接使用，智能体协作仍走原来的人工认证流程。

```powershell
wsl.exe -d Ubuntu --exec ssh yufzhang@jumphost.rcp.epfl.ch
```

远端 SSH 的 Bash 中整段执行。输出的 Run:ai 身份需本人核对。脚本按 12 月 30 日的 ETHOS 基线检查，若命令或表格格式变化，应核对当期帮助。配额不可读时仍要按已批预算和实时资源情况判断。

```bash
(
  set -euo pipefail
  stop() { printf 'STOP %s\n' "$*" >&2; exit 1; }
  project=ethos-yufzhang
  ns=runai-ethos-yufzhang
  root=/mnt/ethos/scratch/ETHOS-students/yufzhang/llm_abm
  hostname -f
  id
  [[ $(id -un) == yufzhang && $(id -u) == 268526 && $(id -g) == 30309 ]] || stop "SSH identity"
  [[ $(kubectl config current-context) == rcp-caas-prod ]] || stop "Kubernetes context"
  api=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
  case "$api" in
    https://caas-prod.rcp.epfl.ch|https://caas-prod.rcp.epfl.ch:443) ;;
    *) stop "Verify API server against the current EPFL guide" ;;
  esac
  timeout 20 runai version
  timeout 20 runai whoami
  projects=$(timeout 20 runai list project)
  awk -v p="$project" -v n="$ns" '
    $1==p {for(i=2;i<=NF;i++) if($i==n) {print; found=1}}
    END {exit !found}' <<<"$projects" || stop "Project and namespace pairing"
  k=(timeout 20 kubectl --context rcp-caas-prod -n "$ns")
  phase=$("${k[@]}" get pvc ethos-scratch -o jsonpath='{.status.phase}')
  [[ $phase == Bound ]] || stop "PVC status: $phase"
  [[ -d $root && -r $root && -x $root ]] || stop "Scratch access"
  "${k[@]}" get pods --field-selector=status.phase!=Succeeded,status.phase!=Failed -o name
  if quota=$("${k[@]}" get resourcequota,limitrange 2>&1); then
    printf '%s\n' "$quota"
  elif [[ $quota == *Forbidden* ]]; then
    echo 'Quota unknown (Forbidden). Verify resources separately.'
  else
    stop "Quota query failed"
  fi
  flags=$(timeout 20 runai submit --help)
  for flag in --project --node-pools --existing-pvc --run-as-uid --run-as-gid --large-shm --backoff-limit; do
    grep -Eq -- "(^|[[:space:],])$flag([[:space:],=]|$)" <<<"$flags" || stop "Check CLI flag $flag"
  done
  echo 'Read-only checks complete. Confirm Run:ai identity, quota and pending work before any new job.'
)
```

</details>

## 已修复的问题与使用方式

| 环节 | 原来的风险 | 现在的行为 |
|---|---|---|
| 通用预检 | 最后一条帮助命令成功会掩盖前面的错误。 | 逐项核对 SSH 账号、已配置的 UID/GID、Kubernetes 上下文与 API 地址、Run:ai 项目和命名空间、PVC 及命令选项。关键项失败即停止，配额查询被拒绝标为未知。 |
| 上传与提交 | 预检通过后可能切换上下文。 | 每次重新核对目标，按明确的上下文查询。提交前复核资源和命令参数，发现状态不明的作业或无法核实的资源占用时暂停。 |
| 共享终端 | 长命令可能超出 tmux 单次发送上限。 | 在同一把锁和同一窗格内分段写入，只回车一次。保留单一输入所有者、人工认证和完成标记。 |
| Qwen4 控制脚本 | 项目筛选可能仅匹配表头，旧登录命令可能被复用。 | `outputs/q4ctl/make_controls.py` 按配置精确匹配项目与命名空间。生成文件与目标冲突时停止，原文件留存。 |
| Qwen4 复跑 | 远端旧试验包内的命令不会自动更新。 | 按 `outputs/qwen4_rcp_trial/README.md` 第 6 节从本地 WSL 传入新版脚本。默认只读，显式 `--submit` 才申请 GPU。远端历史版本保持原样。 |
| 用量与费用 | 默认集群切换可能导致取错记录，失败的采集可能留下快照。 | 采集锁定上下文，保存 API 地址。SSH 成功且数据有效才保存。按集群、命名空间与任务记录 ID 去重，旧记录归属有歧义时停止。 |

**本项目的入口。** 通用技能 `epfl-rcp` 0.2.0 位于本地 WSL `/home/zhang/flow_flex/rcp_access/shared_skills/epfl-rcp/`，先读 `SKILL.md` 和 `references/operations.md`。原 v1 配置兼容，新字段 `expected_context` 默认 `rcp-caas-prod`，`expected_api_server` 默认 `https://caas-prod.rcp.epfl.ch:443`。无需改写旧 profile。Flow Flex 项目单独使用 `flow-flex-rcp` 和 `flow-flex-project`，现行指南为 `/home/zhang/flow_flex/rcp_access/RCP_START_HERE.md`。

**新会话。** 旧命令文件已经包含旧版逻辑。新操作使用当前生成器和未使用的文件名。若更换跳板机、账号或集群，为新会话单独建立权限为 700 的目录和 profile，保留原回执和连接。Qwen4 用 `Q4_CONTROL_DIR` 指向新目录，profile 的 `state_dir` 应与之相同。通过通用 `shared_terminal.py` 以新目录和新所有者管理终端，`sso.sh` 仅用 `send --interactive`。旧 `outputs/q4ctl/helper.py` 绑定历史会话。

**费用。** [12 月 30 日价目表](https://wiki.rcp.epfl.ch/home/CaaS/Pricing)列出 B300 **1.4683 CHF/卡时**。新预算示例使用 `assets/rates_2026-12-30.json`，两卡时为 2.9366 CHF。10 月 2 日快照保留 1.4571 CHF/卡时。A100、H100 与本次 Qwen4 预算单价一致。新年度费用以届时费率为准。

托管推理的 `configs/live_stage_a_probe.yaml`、`live_stage_b_as1.yaml` 和 `live_stage_c_as1.yaml` 继续使用内网地址。再次实验前核对 `Qwen/Qwen3.6-35B-A3B-fp8` 的可用性。[模型别名](https://wiki.rcp.epfl.ch/home/AIaaS/Model-Lifecycle)的目标随平台更新，复现实验应保留精确模型 ID。

<details>
<summary>证据与核验范围</summary>

- 本地 WSL 项目根目录为 `/home/zhang/llm_abm`。入口依据包括 `docs/reviews/REVIEW_2026-10-15_RCP_CONNECTION.md`、`outputs/q4ctl/verified-flags.txt`、`outputs/qwen4_rcp_trial/README.md` 和 `outputs/q4ctl/costs.py`。通用技能按 `docs/reviews/REVIEW_2026-10-15_ALPHA_PREIMPLEMENTATION.md` 的约定作为只读依赖。
- 12 月 30 日本机对校内 Wiki 的请求返回 200，Portal 返回 302。内外网的 `/v1/models` 在未带密钥时均返回 401。账号授权、模型权限和元旦后的可用性仍待相应时间的实际登录核对。
- 旧版 0.1.1 在模拟 SSH 中的上下文、项目或 PVC 查询各自返回 42 时，后续帮助命令成功，整组均返回 0。新版已将这三种失败纳入回归测试。
- 上方只读检查段已通过 12 种离线模拟，覆盖正常返回、认证过期、错误集群或命名空间、存储异常、配额不可读和命令选项缺失等情形。实际连接时仍需本人核对 Run:ai 身份和预算。
- 通用包 39 项离线测试通过，含模拟集群、独立 tmux 终端和费用复算。Qwen4 另用虚构配置检查四种作业方案和三个手动复跑模式。旧版备份位于本地 WSL `/home/zhang/llm_abm/outputs/rcp_skill_maintenance_20261230/original-0.1.1`。
- 此次更新没有登录 SSH、读取个人密钥、调用模型或提交作业。元旦后再通过本人登录验证账号、项目、存储和当期命令兼容性。

</details>
