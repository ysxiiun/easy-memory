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
| 外部调用次数 | 12 | 300 |
| 输入 token | 18,000 | 450,000 |
| 输出 token | 2,304 | 57,600 |
| 金额（微元） | 0（禁用金额限额） | 0（禁用金额限额） |

单次还受证据、候选、`max_input_tokens`、`max_output_tokens`、响应字节和超时限制。调用前按输入保守估计和输出上限预占，日、月任一限额不足即使用本地规则。供应商能确认用量时按实际值结算；无法确认是否计费时保留占用，不自动补发。真实账单以供应商为准。

需要金额硬限制时，填写 `daily_cost_micro_cny` 或 `monthly_cost_micro_cny`，且必须配置正数 `input_micro_cny_per_million_tokens`、`output_micro_cny_per_million_tokens`。`1 CNY = 1,000,000 微元`；价格字段单位是每百万 token 的微元，计量会向上取整。价格不足时不会发请求。

同一供应商及模型连续失败触发持久熔断，默认三次、六小时。`emem budget` 可看已用、预占、未知计费与剩余量，`emem status` 显示熔断截止和降级原因；`emem doctor` 检查已选择的供应商，不发试探请求。安全降级并成功处理规则事实时 CLI 仍退出 `0`，应查看 `fallback` 和 `reasons`，不能把退出码当作外部蒸馏已成功。
