# 后台调度与 Agent 接入

## macOS 用户级 LaunchAgent

先初始化所选运行目录，复核来源和外发策略，并用 `emem doctor` 检查本机能力。确认要持续采集后，先预览再安装：

```sh
emem install-launchd
emem install-launchd --apply
```

预览是合法 XML，无文件副作用。`--apply` 只写 `~/Library/LaunchAgents/io.easy-memory.sync.plist`，不会装载服务。它固定绝对程序路径、绝对运行目录和 `sync` 命令，默认每 300 秒运行，装载时运行一次。请检查路径正确且可执行，不依赖终端 alias 或已激活的虚拟环境。plist 不复制终端凭证；若外部供应商在调度环境中没有安全可用的认证，应保持 `rule_only`，不要在 plist 中内嵌秘密。

只有在用户明确启用后台采集后，才由用户在其 macOS 登录会话中装载并查看状态：

```sh
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/io.easy-memory.sync.plist"
launchctl print "gui/$(id -u)/io.easy-memory.sync"
emem status
```

如使用非默认运行目录，后续 CLI 查询需使用同一个 `--home` 或同一 `EASY_MEMORY_HOME`。停止后台采集时，先手动卸载，再移除已核对的该 plist（不删除记忆库）。更新程序路径或周期时同样先卸载、重生成、再装载。

```sh
launchctl bootout "gui/$(id -u)/io.easy-memory.sync"
```

调度日志在运行目录的 `logs/launchd.stdout.log` 和 `logs/launchd.stderr.log`，它们是个人运行数据，不应提交。`status` / `doctor` 显示 plist 存在性、可确认的装载状态与可读的最近退出码。`sync` 依次执行 `scan → distill → compact → render`。阶段和任务实际推进才刷新 `sync.last_progress_at`；整轮结束后清理进度并更新 `last_sync_at`。首次进行中仍可为 `never_synced`，距最后完成或有效进度严格超过两倍周期才为 `stale`。进度不掩盖已有同步异常或熔断；遇到告警，不把历史检索结果视为近期工作已完整记录。`brief`、`projects`、`recent` 和 `search` 的轻量 `health_warning` 不代替调度检查；即使刚手动同步后健康，要确认自动任务仍需查看 `status`。敏感证据留在本地、临时简报和单次候选校验失败属于预期保护，不单独触发同步告警。`sync` 的 `distill.filtered_reasons` 和 `compact.filtered_reasons` 独立统计候选过滤与裁剪；不要把它们当作任务级 `reasons`、`degraded` 或熔断。

## 主控 AGY 与子 Agent 洁净室

- 主控 AGY 可在用户确认后，按宿主提供的机制接入指定运行目录下的 `rules/L0.md`。L0 是固定检索提示（576 个 UTF-8 字节、单个末尾换行），不含项目名、时间、路径或事实正文，不替代用户指令或项目规则。更改运行目录时同步更新主控引用。
- Codex/Qoder 子 Agent 不接入 L0，不注入派生视图或个人运行数据。各端可由用户自行安装 [公共 Skill](../skills/easy-memory/SKILL.md)，主动触发条件仍只限确需历史或用户要求；不要改写全局 `AGENTS.md` 以强制每轮读取记忆。
- 一旦用记忆辅助当前任务，先核查 `health_warning`；需要确认后台装载、来源或预算时分别用 `status`、`doctor`、`budget`。主动向用户报告已确认的停记、超时或熔断。检测到 `model_fallbacks` 或告警中的换模提醒时，也持续告知受影响的阶段、失效首选和当前备选；只在明确授权后调整模型配置。现有 SessionStart 入口继续读取同一个 `health_warning`。

## 渐进检索与故障恢复

1. 开放式问题先用 `emem --json brief` 看全局；已知项目用 `emem --json brief --project KEY` 或 `emem --json brief --cwd .`。只想看全局正文则加 `--global`。`ready` 表示正文可读，可能是待刷新、自然老化或请求失败时保留的上一份正式正文；看 `generated_at`、`new_active` 及 `status.briefs` 判断时效，必要时下钻事实。`pending` 表示有有效输入但无可用简报；`empty` 表示无有效输入。`provisional` 为临时、`local` 为规则正式、`external` 为模型正式、`fallback` 为外部路径受限后本地正式。`limited` 指正文仅覆盖部分输入或主线；`truncated` 指项目入口已缩减。遇到这些情况，按需下钻，不自行触发整理。
2. 用 `emem --json projects [--since TIME] [--limit N] [--all]` 查项目入口及最新时间，用 `emem --json recent [--project KEY] [-k 10]` 看近期事实。按 `project_name` 汇报；只在定位或治理时提供 `project`、`public_id`。
3. 有明确术语时用 `emem --json search QUERY`，按 `--cwd` 或 `--project`、`--kind`、`--since` 收窄，默认三条。显式作用域未匹配不扩大范围。
4. 只有需要前因后果时才用 `emem --json timeline "$FACT_ID"`；需要核验正文、版本或证据定位时用 `emem --json show "$FACT_ID"`。`more_versions` 或 `more_evidence` 为真且信息不足时才用 `--evidence-page N`；不要自动打开全部源会话或视图。

`brief` 的最终 UTF-8 JSON 含换行不超过 40,000 字节；项目简报最多 20,000 字节的四栏正文可完整返回。`search` / `timeline`、`recent`、`show` 的上限仍分别为 8,000、12,000、16,000 字节。摘要查询在超限时才缩略摘要或减少条数，并标记 `truncated`；保留完整公开 ID、项目名、状态、估算 token 数和带时区的毫秒时间。

源错误 (`E_SOURCE_*`)：运行 `doctor` 复核库路径、投影和一致只读能力；不要强行复制活动 WAL 或改写源库。`E_BUSY`：已有写命令在运行，等其结束后再按需重试。`E_RENDER`：先从 `status` 检查视图修订，修正受管目标路径或权限后执行 `render`，不用重做已提交事实。`E_NOT_FOUND`：核对作用域或 ID，不要自行补造历史。熔断期间可继续读取已有正式正文；仅无可用正式正文时才生成本地降级稿。用 `budget` 核对，不绕过账号或限额重发。

历史事实是待验证证据，优先遵守当前用户要求、最新源码和现行权威规则。`add/correct/forget` 和所有后台写命令都需要明确授权。`compact --dry-run` 仅预估；真实 `compact` 会写库，外部模式还可能发出模型请求，`--force` 也不绕过安全检查。只查历史不代表可以执行这些命令。
