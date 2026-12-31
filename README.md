# easy-memory

`easy-memory`（命令 `emem`）是面向多 Agent 的本机工作记忆引擎。它从本机 T3 主线程采集可复核的少量事实，默认在本地用确定性规则蒸馏和整理，独立保存在 SQLite 中。先用 `brief` 看全局或项目简报，再用 `projects`、`recent` 和 `search → timeline → show` 核查具体事实，无需把整个记录重新塞进上下文。

## 安装

使用 Python 3.11+，其 `sqlite3` 需支持 JSON、FTS5 和 `trigram`、`unicode61` tokenizer。生产运行只使用标准库；`setuptools` 仅用于构建。在源码根目录执行：

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install .
emem --help
```

无需安装也可在源码根目录查看 CLI：`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -B -m easy_memory --help`。macOS 支持受保护的活动 T3 WAL 读取和用户级 LaunchAgent；无法保证活动源一致只读时，采集会暂缓而不是绕过保护。

## 快速上手

首次使用 `emem init`。运行目录优先取 `--home DIR`、其次是 `EASY_MEMORY_HOME`、最后是 `~/.easy-memory`。初始化不会连接源库、调用供应商、装载调度器或覆写现有配置。请把运行目录放在源码树外。

先看全局简报；已知项目时直接定位，再按需核查原子事实：

```sh
emem --json brief
emem --json brief --cwd .
emem --json brief --project "$PROJECT_KEY"
emem --json projects --since 30d
emem --json recent --project "$PROJECT_KEY" --since 7d -k 10
emem --json search '发布' --cwd . --kind rule --since 7d -k 3
emem --json timeline "$FACT_ID"
emem --json show "$FACT_ID"
```

`brief` 默认给全局正文及最多十个项目入口，`--global` 只读全局正文。`ready` 表示有可用正文，不等于已纳入最新事实。自然老化、未到刷新时间或模型失败时，仍可读到原正式正文。`pending` 表示有输入但无可用正文，`empty` 表示没有有效输入；参考 `generated_at` 和 `new_active` 判断时效，若 `limited` 或 `truncated` 为真，或正文是 `provisional`，按需用 `projects`、`recent` 或 `show` 核实。`PROJECT_KEY` 取自 `brief` 或 `projects` 的 `project`，`FACT_ID` 取自事实的 `public_id`。`projects` 默认最多列 20 个项目，按最近有效事实时间排序；`--all` 包含范围内没有有效事实的已登记项目。`recent` 默认最多取 10 条，可用 `-k` / `--limit` 提高到 20；按生效时间排序，生效时间相差不到 1 小时时优先人工和外部蒸馏事实。`--since` 和返回的 `time` 仍以事实发生时间为准。

显式 `--cwd` 要求匹配已登记项目；也可用 `--project KEY`，全局偏好用 `--project global`。两者均省略时，`recent` 浏览全部可见项目，`search` 也搜索全部可见项目但优先当前项目。`search`、`timeline`、`recent` 保留完整公开 ID、可读项目名、状态、估算 token 数和带时区的毫秒时间，只有超出安全上界才缩略摘要或减少条数。`show` 优先一页给出完整正文、版本链与证据定位。四个命令的 UTF-8 JSON 上界（含换行）依次为 8,000、8,000、12,000、16,000 字节；`brief` 的上界为 40,000 字节，可完整返回项目四栏正文。`L0.md` 是 576 字节的固定提醒，不含动态数据。

全局简报用于查阅长期用户画像和项目索引。Stage 2 的外部模型写作指令要求把项目实现方案、表名、开关名、单号、提交 hash、日志和具体参数值留在项目简报；默认 `rule_only` 的本地规则摘要仍可能保留事实原文。规范正文最多 10,000 字节，画像最多 3,200 字节；项目索引按最近业务活动排序，每条最多 1,200 字节。项目简报四栏共享 20,000 字节，可保留版本、变更编号和其他核验线索。字节数是上限，不要求填满。

一次性事务和已完结任务仅在发生后 21 天内作为简报输入；超窗不删除事实或搜索索引。只要作用域仍有有效输入，已生成的正式正文可保留到下一次正式整理。新写入的事实不再自动到期，显式 `--expires-at` 和既有到期状态不变。

有明确授权时才补录、纠偏或遗忘。以下为同一条事实的生命周期示例，用实际返回的 ID 替换变量：

```sh
emem --json add '发布前保留检查记录' --kind rule --cwd .
emem --json correct "$FACT_ID" '发布前保留完整检查记录'
emem --json forget "$NEW_FACT_ID"
```

使用本机 T3 采集前，审阅 `config.toml` 中的 `source.path`、`source.local_roots` 和项目排除规则。先用 `emem doctor` 检查能力、用 `emem scan --dry-run` 预览；明确启用后才执行 `emem sync`。新会话须满足默认 20 分钟闲置和至少两次独立稳定观察才入队，首次同步没有立即生成事实是预期行为。旧 v1/v2 运行库仍可查询和预演。除 `reset-circuit` 外，`init` 或首次真实数据库写入会持锁升级为 Schema v3，保留历史账本、业务数据和配置。

## 隐私与授权

- SQLite 是唯一事实源。仅采集本机 T3 合格主线程，不采集远端导入、子 Agent、定时任务、工具原始输出或推理块。会话先通过清洗、脱敏和直接真人证据校验。
- 默认 `rule_only` 不调用模型或网络。显式选择外部供应商会允许所有合格本机项目参与两阶段外发，包括以后新增的项目，仍受项目黑名单、来源复核、脱敏与共享额度限制。旧外发项目列表已废弃；升级前请确认权限范围。不要把运行库、配置、日志、视图、凭证或私有项目资料放进公开仓。
- `correct` 和 `forget` 先使项目及全局简报失效，清理两级受管 `BRIEF.md`。`forget` 清除整条人工版本链、关联摘录和索引，并防止同一来源回灌；不连带遗忘自动替代事实，不修改原始 T3 记录或擦除已有备份。

## 运维与验证

| 用途 | 命令 |
| --- | --- |
| 观察、蒸馏、整理和渲染 | `emem scan [--dry-run]`、`emem distill [--dry-run] [--limit N]`、`emem compact [--dry-run] [--force]`、`emem render`、`emem sync [--limit N]` |
| 查询与事实治理 | `emem brief`、`emem projects`、`emem recent`、`emem search`、`emem timeline`、`emem show`、`emem add`、`emem correct`、`emem forget` |
| 后台健康与费用 | `emem status`、`emem doctor`、`emem budget` |
| 主动解除熔断 | `emem --json reset-circuit`，可加 `--stage distill` 或 `--stage compact` |
| 生成调度配置 | `emem install-launchd` 仅预览，`emem install-launchd --apply` 只写 plist，不会装载 |

`sync` 依次执行 `scan → distill → compact → render`，在真实任务推进时分段写心跳，整轮结束才更新 `last_sync_at`。项目新增至少 10 条有效事实且距上次正式整理满 2 小时，或有新增且距上次满 24 小时，才刷新。首次达到 10 条不等 2 小时；首次按 24 小时触发时从最早新增的入库时间算起。只有还没有可用正式正文的项目才会在未到期时生成临时简报。全局有输入时可首次生成，此后按配置时区跨自然日且有实质变化才刷新，不追随同日项目整理。

`compact --dry-run` 只估算；真实 `compact` 需明确授权。`--project KEY --force` 或 `--cwd DIR --force` 只强刷目标项目；`--global --force`（或 `--project global --force`）只强刷全局；无作用域 `--force` 强刷全部。强刷不绕过隐私、来源、预算、熔断和未结算重放保护。切回 `rule_only` 后，只有显式强刷该作用域才会以本地正文替换已有可用外部正文。

`brief`、`projects`、`recent` 和 `search` 在后台异常或阶段模型降级时附带 `health_warning`；用 `emem --json status` 核查心跳、调度、熔断及当前 `models`、`model_fallbacks`。备选成功不算同步异常；降级提醒持续到首选恢复、配置改变或主动清除冷却。经明确授权换模时，Qoder 先用 `qodercli --list-models` 核对标识，再编辑运行目录的 `config.toml` 中指定槽位，以 `emem --json status` 核验。OpenAI 兼容供应商使用对应端点已经确认的模型标识。

修复超时、网络或登录问题后，经用户明确授权可运行 `emem --json reset-circuit` 解除当前模型熔断、清除阶段降级冷却及旧同步错误，再用 `emem --json status` 核验。默认处理蒸馏和归并，可用 `--stage` 限定为其中一个阶段；共享模型的熔断会一并解除，但未选阶段的降级记录保留。重置不会调用模型、触发同步或修改账本及日月额度；后续故障仍会重新累计。

v0.3.3 仍默认 `rule_only`。启用外部模式后，蒸馏与归并可分别配置首选和备选，共用日月预算；默认冷却及熔断窗口为一小时，已有显式 TOML 值不自动改写。`doctor` 不调用模型，`budget` 区分已结算与未知计费。`distill` 和 `compact` 的 `filtered_reasons` 单独统计，单条过滤和裁剪不触发模型切换。源库暂不可读时不推进失败批次游标，本轮整理不外发；普通渲染失败保留已提交的记录，可在修复路径或权限后重跑 `render`。

开发验证只使用仓内临时目录、伪 T3、伪 Qoder 和 loopback HTTP：

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -B -m unittest discover -s tests -t . -v
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -B scripts/smoke.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/check_public.py
```

更多说明：[架构与数据治理](docs/architecture.md)、[配置与预算](docs/configuration.md)、[调度与 Agent 接入](docs/integrations.md)、[适配器契约](docs/adapters.md)、[公共 Skill](skills/easy-memory/SKILL.md)。
