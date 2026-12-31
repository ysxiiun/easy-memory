---
name: easy-memory
description: 按需查看本机工作记忆的全局与项目简报、最近进展、历史决策、约束和交接；先用 emem brief，再渐进下钻并核查后台健康。用户明确要求解除记忆模型熔断或清理降级冷却时也使用；写入仅限明确授权。
---

# easy-memory

当任务需要项目近况、旧决策、之前约束或持续项目的交接，或用户明确要求查记忆、解除熔断或清除降级冷却时使用。不因普通问答、每轮会话或发现本机有运行数据而自动查询。保持相同的 `--home` 或 `EASY_MEMORY_HOME`；找不到 CLI 或运行目录时说明缺失，不自行初始化、改环境或读取原始日志。

## 每次使用记忆必须核查健康

检查 `brief`、`projects`、`recent` 或 `search` 的 `health_warning`。没有该字段表示轻量诊断未发现异常，不等于已确认调度装载。未运行这些查询，或需核实调度、告警原因或状态时，用同一目录的 `emem --json status`。进一步排障用 `emem --json doctor`；费用、余量与熔断期限用 `emem --json budget`。这些命令不调用模型。

- 如返回 `never_synced`，**主动告诉用户尚无同步记录**，并用 `status` 确认调度。若 `status.scheduler` 明确显示未装载且没有其他已知调度，**主动告诉用户后台尚未运行**。
- 如返回 `stale`，**主动告诉用户心跳超时，近期记录可能缺失**；距最近真实进度或整轮完成严格超过两个同步周期才判定超时。`sync.last_progress_at` 不等于最近整轮完成时间 `last_sync_at`。
- 如返回 `circuit_open`、告警附带熔断标志，或 `status.circuit.open` 为真，**主动告诉用户有阶段因熔断只能留在本地**，必要时附恢复时间。`degraded` 或未知状态说明已知原因或核查受阻，不当作正常。
- 如返回 `model_fallback` 或 `model_fallbacks` 非空，即使同时有其他告警，也要**持续提醒用户受影响的阶段、失效首选和当前备选，建议更换首选模型**。按告警区分已切换、备选未接替及到期待复探，不把降级当作同步失败或已经恢复。

异常与历史结论一起告知用户，不能只在工具输出中保留。不要为消除告警自行解除熔断、改配置、同步、启动服务、切换供应商或重发请求。

## 先看简报，再按需下钻

1. 遇到“你记得什么”“最近在做什么”等开放式问题，先用 `emem --json brief`；已知项目时用 `emem --json brief --project KEY` 或 `emem --json brief --cwd .`。只要全局正文时加 `--global`。`ready` 只表示正文可用，普通新增、自然老化、待刷新或模型失败时可能继续返回上次正式正文；看 `generated_at` 和 `new_active`，有时效要求就下钻核实。`pending` 代表有有效输入但无可用正文，`empty` 代表当前无有效输入，不等于没有历史；`limited` 表示正文只覆盖部分输入，`truncated` 表示项目入口已缩减。
2. `provisional` 是未达正式阈值的临时正文；`local` 是本地正式整理，`external` 是外部正式整理，`fallback` 是外部不可用后的本地正式整理。需要更多细节时用 `emem --json projects` 和 `emem --json recent [--project KEY] [-k 10]`；不要自行运行真实 `compact` 补齐空简报。
3. 有明确术语时，`emem --json search QUERY --cwd . -k 3`：按项目、`--kind` 或 `--since` 收窄；可用 `--project KEY` 替代 `--cwd`。显式项目未匹配不自动扩大范围。
4. 需要前因后果时，用 `emem --json timeline "$FACT_ID"` 读同项目同日邻域；需核验时用 `emem --json show "$FACT_ID"` 读完整正文、版本链和证据定位。只有需要更多信息且 `more_versions` 或 `more_evidence` 为真时才用 `--evidence-page N` 翻页。

全局简报先展示长期画像和跨项目规范，再按最近业务活动给出项目索引，只辅助识别应该下钻的项目。全局正文最多 10,000 字节，项目四栏正文最多 20,000 字节，`brief` 的最终 JSON 含换行不超过 40,000 字节。一次性事务和已完成任务超过 21 天不再作为简报输入，底表仍可检索，已有正式正文也可能暂时保留它们。需要核验精确 commit、单号或当前事实时，用项目简报、`recent`、`search` 或 `show`。

向用户汇报时用 `project_name`，不把 `p_xxx`、`f_xxx` 当作正文；仅排查或治理时附 ID。`search` / `timeline`、`recent`、`show` 的 JSON（含换行）上界分别为 8,000、12,000、16,000 字节。摘要查询保留完整 ID、项目名、状态、估算 token 数和带时区的毫秒时间；遇 `truncated` 且信息不足时优先收窄条件，或按 ID 用 `show` 查原文。空列表不证明没有历史；以当前用户要求、最新源码和现行权威规则为准，不把失效条目当现行规则。

## 写操作、预算与宿主边界

- 只在用户明确授权对应操作后，才用 `add` 补录、`correct` 纠偏或 `forget` 遗忘。先明确具体正文、作用域或目标 ID；纠偏生成新版本，遗忘作用于整条版本链，不能当作对来源或备份的物理删除。不要因用户纠正了当前对话就默认允许持久写入。
- 默认不执行 `init`、真实 `scan/distill/compact`、`render`、`sync`、`add/correct/forget` 或 `install-launchd --apply`，也不改调度、配置或视图。真实 `compact` 持久写入，外部模式还可能调用模型，须经用户明确授权；`--project KEY --force` 或 `--cwd DIR --force` 只强刷目标项目，全局仍按自然日判断；只有全局或无作用域的 `--force` 才强刷全局。强刷不绕过隐私、来源、预算、熔断及未结算请求的重放保护。默认 `rule_only` 不外发；显式选择外部供应商后，所有合格本机项目都可能参与两阶段处理。读取记忆或预算有余额不构成外发授权。
- 用户修复超时、网络或登录问题，并明确要求解除熔断或清除降级冷却后，用同一运行目录执行 `emem --json reset-circuit`，默认重置蒸馏和归并；指定阶段时加 `--stage distill` 或 `--stage compact`。执行后用 `emem --json status` 核验熔断和降级状态；未选阶段的降级记录保留，共享模型的熔断同时解除。重置不调用模型，也不清空账本或预算；未经用户明确要求，不得自行重置或为核验触发同步。
- 用户明确授权换模后，Qoder 先运行 `qodercli --list-models` 逐字核对模型名的大小写和全角括号；OpenAI 兼容供应商使用对应端点已确认的模型标识。直接编辑当前运行目录的 `config.toml`（默认 `~/.easy-memory/config.toml`），仅修改用户指定供应商的槽位：`distill_model`、`distill_fallback_model`、`compact_model` 或 `compact_fallback_model`。运行 `emem --json status` 核对 `models`、`model_fallbacks` 与 `health_warning`；新模型实际可用性由下一次获授权的真实任务确认，不为核验自行触发同步。
- L0 只允许由用户授权后接入主控 AGY。Codex/Qoder 子 Agent 保持洁净室，不挂载 L0，只在需要时按本 Skill 被动查询。不要主动注入 L0、遍历 `views/`、写入全局规则或每轮强制检索。
