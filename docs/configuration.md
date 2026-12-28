# 配置与预算

`emem init` 在运行目录创建 `config.toml`，初始内容以包内 [defaults.toml](../src/easy_memory/defaults.toml) 为准。只在该运行目录修改个人设置，不提交实际配置。`--home` 优先于 `EASY_MEMORY_HOME`，也可使用默认 `~/.easy-memory`；公共参数 `--home`、`--json` 放在子命令前。

## 来源、作用域与时间

- `source.adapter = "t3_sqlite"` 是本期唯一内置来源。默认库路径 `~/.t3/userdata/statev2.sqlite`，默认本机根为 `~`。设置 `source.local_roots` 以只允许选定的本机目录；无法确认根目录、路径越界或远端导入的会话不会进入采集。
- `source.ignore_projects` 可用 `id:`、`name:` 精确匹配或 `path:` 匹配路径 glob。裸值用于匹配精确 ID 或名称。黑名单项目不外发，也不再参与默认查询；已有派生视图在下次 `render` 或 `sync` 时更新。
- 稳定观察默认至少两次；`idle_seconds=1200`、`overlap_seconds=7200`、`reconcile_seconds=86400`。`schedule.interval_seconds=300` 是 LaunchAgent 同步周期，也是超时计算的基准。调整后如需让已启用的 LaunchAgent 使用新周期，须重新生成并由用户手动重新装载。
- `general.timezone` 可设 `"local"` 或可用的 IANA 时区，例如 `"UTC"`；查询用 ISO 8601 带时区、当地 `YYYY-MM-DD` 或 `--since 7d`，预算按此时区的自然日及自然月计量。

## 蒸馏器与外发

默认 `distill.provider = "rule_only"` 且 `external_projects = []`；无模型、无网络、无需 Qoder 或 API key。外部蒸馏需要用户明确允许数据发给对应供应商，配置非空白名单（项目 key 或来源项目 ID），并仅在来源安全、事实证据已脱敏且额度充足时发送。敏感会话留在本地。把项目从白名单移除或切回 `rule_only` 可停止外发。

`qoder_cli` 使用绑定的可执行文件和可选模型。后台 PATH 不同，启用时优先配置绝对可执行路径。默认 `setting_sources = []`；保持空工具、严格空 MCP、禁思考、禁会话持久化及禁自动重试。选择该模式前应确认 Qoder 身份、模型计费和其宿主隐私策略；无头选项不是第三方程序的系统隔离保证。

`openai_compatible` 示例（保留域名不可用于实际请求，只有在用户明确授权后才填写实际端点和项目）：

```toml
[distill]
provider = "openai_compatible"
external_projects = ["fixture-project"]

[distill.openai_compatible]
base_url = "https://example.invalid/v1"
model = "example-model"
api_key_env = "EMEM_API_KEY"
output_limit_field = "max_tokens"
```

配置只填环境变量**名**，由启动 `emem` 的受控环境提供对应值；不要写到 TOML、命令行参数、日志或 plist。远端地址必须为 HTTPS；无认证的 HTTP 仅支持明确的 loopback。URL 不得包含用户信息、查询或片段；从配置的 `base_url` 追加 `/chat/completions`，不会丢掉 `/v1`。不跟随重定向，也不使用环境代理。`extra_body` 不能覆盖模型、消息、工具、流式、输出限额或认证字段。

## 限额、金额和故障处理

| 指标 | 每自然日默认 | 每自然月默认 |
| --- | ---: | ---: |
| 外部调用次数 | 200 | 3,000 |
| 输入 token | 0 | 0 |
| 输出 token | 0 | 0 |
| 金额（微元） | 0 | 0 |

`[budget]` 中各项日/月限额可独立设为 `0`，表示不设该项硬上限、仍记账；`emem --json budget` 中对应的 `remaining` 为 `null`。默认只启用调用次数上限防止外部蒸馏跑飞，`daily_calls` 和 `monthly_calls` 均可单独设为 `0`。已有 `config.toml` 的显式配置继续生效，不会被自动改写。

单次蒸馏默认最多 12 条证据、12 条候选；`max_candidates` 可配置为 1–20，每条事实正文最多 800 个 UTF-8 字节。候选数和正文长度是上界，不要求填满。外发前在本机剥离代码块、长日志与凭证等内容；提示词要求以自包含的中文写清模块、背景、结论和适用边界，保留证据中的代码标识及路径，输出严格 JSON 且只引用本包证据 ID。

外部调用默认 `max_input_tokens = 12000`、`max_output_tokens = 2048`，仍受响应字节和超时限制。调用前以清洗后完整请求的 UTF-8 字节作为保守输入估算，按输出上限预占。启用的日、月限额按已结算实际用量与在途或未知计费的预占计算余额；若本次预占超过任一剩余额度，则以 `budget_exhausted` 降级为本地规则。

供应商能确认的用量按实际值结算；实际 token 高于预占时仍全量入账，`overrun_calls` 仅作观测，不会单独阻断后续调用或触发熔断。无法确认是否计费时保留预占，不自动补发。真实账单以供应商为准。

需要金额硬限制时，填写 `daily_cost_micro_cny` 或 `monthly_cost_micro_cny`，且必须配置正数 `input_micro_cny_per_million_tokens`、`output_micro_cny_per_million_tokens`。`1 CNY = 1,000,000 微元`；价格字段单位是每百万 token 的微元，计量会向上取整。价格不足时不会发请求。

同一供应商及模型只有连续出现 `E_PROVIDER_*` 调用故障才触发持久熔断，默认三次、六小时。供应商正常回包但候选校验失败时，`E_CANDIDATE_INVALID` 仍记录在用量账本和 `status.fallback_reasons`，但不计入连续故障，也不触发熔断。`emem budget` 可看已用、预占、未知计费与剩余量，`emem status` 显示熔断截止和降级原因；`emem doctor` 检查已选择的供应商，不发试探请求。安全降级并成功处理规则事实时 CLI 仍退出 `0`，应查看 `fallback` 和 `reasons`，不能把退出码当作外部蒸馏已成功。
