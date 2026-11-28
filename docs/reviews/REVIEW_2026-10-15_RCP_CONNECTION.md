# RCP connection readiness for the alpha study

Date: 2026-10-15 (Asia/Shanghai).

Status: connection and storage preflight passed; workload acceptance pending implementation.

The user attached the dedicated visible WSL terminal and completed SSH authentication. Authentication output was excluded from agent reads. The same visible pane was then used for finite, read-only account/resource checks and creation of this task's private output directory.

## Observed environment

| Item | Observed result |
|---|---|
| SSH entry | jumphost.rcp.epfl.ch |
| Actual host | haas034.ds-a3-r02.cct.rcp.epfl.ch |
| User | yufzhang, UID268526, GID30309 |
| Kubernetes context | rcp-caas-prod |
| Run:ai CLI | 2.24.86; v1-compatible submit flags inspected |
| Project / namespace | ethos-yufzhang / runai-ethos-yufzhang |
| PVC | ethos-scratch, Bound, RWX |
| Project GPU allocation | 3 deserved, 3 allocated to existing flow-flex work; this task submitted no jobs |
| CPU/RAM quota query | Forbidden for resourcequota and limitrange; limits remain unknown |
| Shared storage | user directory mode700; NAS reported2.0T total,321G used,1.7T available at this check |
| Existing image observed | nvcr.io/nvidia/jax@sha256:f1c3a8804bb5e337b84dc52b2c17da5853511dbd9bb5e6bd63801ad0a98fc0c8 |

The existing image is an observation from another workload, not an accepted llm_abm runtime. Its environment must not replace this project's numerical pins without testing.

## Locations

- Local WSL runtime: `/home/zhang/llm_abm/outputs/parameterized_alpha_2026-10-15/rcp_runtime`.
- Short alias for SSH sockets: `/home/zhang/llm_abm/outputs/a15rcp` (same resolved directory).
- Dedicated tmux server: `epfl-rcp-104b10adfa9e`, session `control`, fixed pane `%0`.
- Thread owner: `01a1315c-dea8-73c1-a079-3398d0f562ad`.
- Jump-host task root, created and verified writable: `/mnt/ethos/scratch/ETHOS-students/yufzhang/llm_abm/parameterized_alpha_2026-10-15`.
- Expected container root with the PVC at `/scratch`: `/scratch/ETHOS-students/yufzhang/llm_abm/parameterized_alpha_2026-10-15`. Container mapping will be checked in this project's first finite smoke job.

The separate flow-flex controller and its running jobs were preserved. No old job was interrupted, resumed, resubmitted or modified.

## What remains before computation

1. Receive the SWE-2 implementation and independently accept the alpha CPU/JAX/configuration chain.
2. Freeze a minimal portable code/data payload and verify archive plus per-file hashes.
3. Resolve an appropriate CPU runtime image; keep the project's NumPy1.26.4/JAX0.4.30 reference until measured compatibility permits another choice.
4. Refresh resource usage and set a concrete CPU-only job envelope. The private profile currently contains conservative preparation limits; project-wide active-resource guards must account for existing authorized workloads before submission.
5. Execute a finite1–2 household smoke, verify numerical equivalence and saved results, then run the original21-household comparison and later batch studies.

No model payload has been uploaded. No compute job has been submitted. No true LLM inference was performed. This connection check establishes access, not model/runtime acceptance or a compute cost estimate.

## Resume

Use the generic skill at `/home/zhang/flow_flex/rcp_access/shared_skills/epfl-rcp/SKILL.md`. Keep the dedicated state directory and owner. Inspect pending state before new sends. When the terminal is in human mode, resume only following explicit user confirmation. Expired SSH/SSO authentication returns to a visible human login step.

All user-facing shell instructions use WSL Bash.
