# easy-memory

`easy-memory`（命令 `emem`）是面向多 Agent 的本机工作记忆引擎。它从本机 T3 主线程采集可复核的少量事实，默认在本地用确定性规则处理，独立保存在 SQLite 中。用 `projects` 和 `recent` 浏览项目与近期进展，再用 `search → timeline → show` 按需核查具体事实，无需把整个记录重新塞进上下文。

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

先看项目和近期事实，再按需验证：

```sh
emem --json projects --since 30d
emem --json recent --project "$PROJECT_KEY" --since 7d -k 10
emem --json search '发布' --cwd . --kind rule --since 7d -k 3
emem --json timeline "$FACT_ID"
emem --json show "$FACT_ID"
```

`PROJECT_KEY` 取自 `projects` 的 `project`，`FACT_ID` 取自事实的 `public_id`。`projects` 默认最多列 20 个项目，按最近有效事实时间排序；`--all` 包含范围内没有有效事实的已登记项目。`recent` 默认最多取 10 条，可用 `-k` / `--limit` 提高到 20；按生效时间排序，生效时间相差不到 1 小时时优先人工和外部蒸馏事实。`--since` 和返回的 `time` 仍以事实发生时间为准。

显式 `--cwd` 要求匹配已登记项目；也可用 `--project KEY`，全局偏好用 `--project global`。两者均省略时，`recent` 浏览全部可见项目，`search` 也搜索全部可见项目但优先当前项目。`search`、`timeline`、`recent` 保留完整公开 ID、可读项目名、状态、估算 token 数和带时区的毫秒时间，只有超出安全上界才缩略摘要或减少条数。`show` 优先一页给出完整正文、版本链与证据定位。四个命令的 UTF-8 JSON 上界（含换行）依次为 8,000、8,000、12,000、16,000 字节；常驻 `L0.md` 仍不超过 256 个保守单位。

有明确授权时才补录、纠偏或遗忘。以下为同一条事实的生命周期示例，用实际返回的 ID 替换变量：

```sh
emem --json add '发布前保留检查记录' --kind rule --cwd .
emem --json correct "$FACT_ID" '发布前保留完整检查记录'
emem --json forget "$NEW_FACT_ID"
```

使用本机 T3 采集前，审阅运行目录中的 `config.toml`，确保 `source.path`、`source.local_roots` 和项目排除规则符合预期。用 `emem doctor` 检查能力，`emem scan --dry-run` 预览；明确启用后才执行 `emem sync`。新会话须满足默认 20 分钟闲置和至少两次独立稳定观察才会入队，第一次同步没有立即生成事实是预期行为。待蒸馏任务按证据时间从新到旧处理。

## 隐私与授权

- SQLite 是唯一事实源。仅采集本机 T3 合格主线程，不采集远端导入、子 Agent、定时任务、工具原始输出或推理块。会话先通过清洗、脱敏和直接真人证据校验。
- 默认 `rule_only` 不调用模型或网络。外部蒸馏必须显式选择供应商、列出允许外发的项目并通过限额检查；敏感会话不会外发。不要把运行库、配置、日志、视图、凭证或私有项目资料放进公开仓。
- `forget` 清理整条版本链、摘录、索引和受管视图，并防止同一来源重建；它不修改原始 T3 记录，也不擦除已有备份或存储介质上的历史副本。

## 运维与验证

| 用途 | 命令 |
| --- | --- |
| 观察、蒸馏、渲染 | `emem scan [--dry-run]`、`emem distill [--dry-run] [--limit N]`、`emem render`、`emem sync [--limit N]` |
| 查询与事实治理 | `emem projects`、`emem recent`、`emem search`、`emem timeline`、`emem show`、`emem add`、`emem correct`、`emem forget` |
| 后台健康与费用 | `emem status`、`emem doctor`、`emem budget` |
| 生成调度配置 | `emem install-launchd` 仅预览，`emem install-launchd --apply` 只写 plist，不会装载 |

`projects`、`recent` 和 `search` 仅在后台异常时附带 `health_warning`；可结合 `emem status` 核查心跳、调度和熔断。敏感证据、未授权项目和偶发候选校验失败走本地规则，不单独触发告警；具体原因仍可在 `status.fallback_reasons` 查到。`doctor` 不调用模型，`budget` 区分已结算与未知计费。源库暂不可读时不推进失败批次的游标；渲染失败时数据库事实保留，可修复文件路径或权限后重跑 `render`。

开发验证只使用仓内临时目录、伪 T3、伪 Qoder 和 loopback HTTP：

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -B -m unittest discover -s tests -t . -v
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -B scripts/smoke.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/check_public.py
```

更多说明：[架构与数据治理](docs/architecture.md)、[配置与预算](docs/configuration.md)、[调度与 Agent 接入](docs/integrations.md)、[适配器契约](docs/adapters.md)、[公共 Skill](skills/easy-memory/SKILL.md)。
