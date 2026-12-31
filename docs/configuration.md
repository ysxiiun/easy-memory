# 配置与预算

`emem init` 在运行目录创建 `config.toml`，初始内容以包内 [defaults.toml](../src/easy_memory/defaults.toml) 为准。只在该运行目录修改个人设置，不提交实际配置。`--home` 优先于 `EASY_MEMORY_HOME`，也可使用默认 `~/.easy-memory`；公共参数 `--home`、`--json` 放在子命令前。

## 来源、作用域与时间

- `source.adapter = "t3_sqlite"` 是本期唯一内置来源。默认库路径 `~/.t3/userdata/statev2.sqlite`，默认本机根为 `~`。设置 `source.local_roots` 以只允许选定的本机目录；无法确认根目录、路径越界或远端导入的会话不会进入采集。
- `source.ignore_projects` 中，`id:` 精确匹配来源 ID，`path:` 匹配本机路径或路径 glob。`name:` 与裸值按名称匹配时，也会折叠多余空白、将换行转为空格，并按最多 256 个 UTF-8 字节的展示名规范化后比较；裸值还可精确匹配 ID。这是防止隐私漏拦的保守规则：若要区分只差空白数量或具有相同超长前缀的项目，请使用 `id:` 或 `path:`。保存配置后，无需重扫即可阻止项目查询及外发，引用它的旧全局简报也不再返回。受管文件在下次 `render` 或 `sync` 时清理；通过 `brief` 查询当前有效正文，不直接读取旧文件。
- 稳定观察默认至少两次；`idle_seconds=1200`、`overlap_seconds=7200`、`reconcile_seconds=86400`。`schedule.interval_seconds=300` 是 LaunchAgent 同步周期，也是超时计算的基准。调整后如需让已启用的 LaunchAgent 使用新周期，须重新生成并由用户手动重新装载。
- `general.timezone` 可设 `"local"` 或可用的 IANA 时区，例如 `"UTC"`；查询用 ISO 8601 带时区、当地 `YYYY-MM-DD` 或 `--since 7d`，预算按此时区的自然日及自然月计量；全局简报正常整理也按此时区跨日判断，而不是等待 24 小时。

## 蒸馏器与外发

默认 `distill.provider = "rule_only"`，无模型、无网络、无需 Qoder 或 API key。显式选择外部供应商后，外发范围是所有仍满足本机来源、黑名单、证据安全和预算检查的项目，包含以后新增的合格项目；并不是把整个运行库发给供应商。敏感会话留在本地。用 `source.ignore_projects` 排除项目，或切回 `rule_only` 停止全部外发。`doctor.provider.external_scope` 显示 `disabled` 或 `all_eligible_local`。启用外部模式前，请确认用户授权的供应商与数据范围。

`qoder_cli` 使用绑定的可执行文件和可选模型。后台 PATH 不同，启用时优先配置绝对可执行路径。默认 `setting_sources = []`；保持空工具、严格空 MCP、禁思考、禁会话持久化及禁自动重试。选择该模式前应确认 Qoder 身份、模型计费和其宿主隐私策略；无头选项不是第三方程序的系统隔离保证。

旧运行目录的 `distill.external_projects` 和 `render.radar_days`、`render.radar_projects` 已废弃，旧值不限制外发或改变 L0；`doctor.config.deprecated_keys` 只列键名，程序不会改写 TOML。升级前如不希望扩大已启用的外发范围，先改回 `rule_only`，或在明确授权范围后设置排除规则。

`openai_compatible` 示例（保留域名不可用于实际请求，只有在用户明确授权后才填写实际端点）：

```toml
[distill]
provider = "openai_compatible"

[distill.openai_compatible]
base_url = "https://example.invalid/v1"
model = "example-model"
distill_model = ""
distill_fallback_model = ""
compact_model = ""
compact_fallback_model = ""
api_key_env = "EMEM_API_KEY"
output_limit_field = "max_tokens"
```

配置只填环境变量**名**，由启动 `emem` 的受控环境提供对应值；不要写到 TOML、命令行参数、日志或 plist。远端地址必须为 HTTPS；无认证的 HTTP 仅支持明确的 loopback。URL 不得包含用户信息、查询或片段；从配置的 `base_url` 追加 `/chat/completions`，不会丢掉 `/v1`。不跟随重定向，也不使用环境代理。`extra_body` 不能覆盖模型、消息、工具、流式、输出限额或认证字段。

`[distill.qoder_cli]` 与 `[distill.openai_compatible]` 均支持同样的模型键。蒸馏首选用 `distill_model`，留空时用旧 `model`；归并首选用 `compact_model`，留空时继承蒸馏首选。`distill_fallback_model` 和 `compact_fallback_model` 各自独立，留空或与本阶段首选同名表示不切备选。空白值按空处理；模型标识区分大小写，保留全角括号和内部字符。Qoder 首选最终留空时用其默认模型；OpenAI 兼容调用必须有实际目标模型，旧 `model` 可以为空。

## 限额、金额和故障处理

| 指标 | 每自然日默认 | 每自然月默认 |
| --- | ---: | ---: |
| 外部调用次数 | 200 | 3,000 |
| 输入 token | 0 | 0 |
| 输出 token | 0 | 0 |
| 金额（微元） | 0 | 0 |

`[budget]` 中各项日/月限额可独立设为 `0`，表示不设该项硬上限、仍记账；`emem --json budget` 中对应的 `remaining` 为 `null`。默认只启用调用次数上限防止外部蒸馏跑飞，`daily_calls` 和 `monthly_calls` 均可单独设为 `0`。已有 `config.toml` 的显式配置继续生效，不会被自动改写。

Stage 1 单次蒸馏默认最多 12 条证据、12 条候选；`max_candidates` 可配置为 1–20，单条清洗后事实正文最多 1,200 个 UTF-8 字节。外发摘录仍最多 1,024 字节，本地规则使用完整清洁摘录。Stage 2 按实际请求字节装入安全事实、长期画像和匿名项目投影，不受 Stage 1 的条数约束。项目四栏 20,000 字节、全局正文 10,000 字节是存储上限，不等于供应商的输出 token 限额。`compact --dry-run` 只按快照估算，不重读来源、不预占也不发请求。

外部调用默认 `max_input_tokens = 48000`、`max_output_tokens = 8192`、`max_response_bytes = 262144`。已有 TOML 如果明确设置了 `12000` / `2048`，升级后仍使用原值；只有新初始化或缺失的键才采用新默认值。调用前按实际序列化请求的 UTF-8 字节保守计算输入，按输出上限预占。日、月限额按已结算实际用量与在途或未知计费的预占计算余额；若本次预占超过任一剩余额度，则返回 `budget_exhausted`；Stage 2 有可用正式正文时跳过，否则使用本地规则。

两个阶段和全部模型共用日月额度；故障序列只在相同供应商、相同模型的调用之间共享。供应商能确认的用量按实际值结算，即使发现来源或授权变化，也保留账目、不提交过期正文。实际 token 高于预占时全量入账，`overrun_calls` 仅作观测。在途预占阻断所有模型对同一任务、重叠证据或同一整理输入的重发；中断后未知计费只阻断同一供应商和模型，仍全额消耗预算。备选或新模型重发须独立通过额度和安全复核，可能发生两笔费用。`--force` 不能绕过这些限制；真实账单以供应商为准。

需要金额硬限制时，填写 `daily_cost_micro_cny` 或 `monthly_cost_micro_cny`，且必须配置正数 `input_micro_cny_per_million_tokens`、`output_micro_cny_per_million_tokens`。`1 CNY = 1,000,000 微元`；价格字段单位是每百万 token 的微元，计量会向上取整。价格不足时不会发请求。

同一供应商及模型默认连续三次 `E_PROVIDER_*` 故障会触发熔断，`cooldown_seconds` 默认 `3600`，已有显式 `21600` 保留。配置了备选时，首选调用发生 `E_PROVIDER_*` 后当次最多切换一次，并立即开始本阶段冷却；首选已熔断且备选可用时，直接用备选并沿用首选原熔断截止时间。冷却到期后由下一次合格真实任务复探首选，不单独发试探请求。修改当前供应商、首选或备选会使不匹配的冷却状态立即失效。

修复超时、网络或登录问题后，经用户明确授权，可执行 `emem --json reset-circuit`，或用 `--stage distill`（蒸馏）/ `--stage compact`（归并）指定阶段。默认重置两个阶段。命令清除所选阶段的降级冷却，并在 `run/health.json` 为当前供应商下所选阶段的首选和非空备选写入重置水位；`qoder_cli` 的空首选也纳入。熔断按供应商和模型共享，两个阶段使用同一模型时，指定阶段也会解除该共享模型的熔断，但不会清另一阶段的降级记录。`rule_only` 不写入模型水位。

重置只让结束时间（无结束时间时为开始时间）不晚于水位的历史故障退出连续计数；新故障仍按 `failure_threshold` 重新累计。命令清除已有 `sync_error`，不更新上次采集、同步完成或进度时间，也不改账本、日月预算、重发限制、事实或简报，不迁移数据库，不调用模型。回执含 `provider`、`stages`、`reset_models`、`cleared_fallbacks` 和带展示时区的 `reset_at`。随后用 `emem --json status` 核验本地状态；其他阶段告警或陈旧心跳仍可能保留，重置不代表真实调用已恢复。

账本用 `FILTERED:键=数量` 记录逐条过滤或裁剪，用 `E_CANDIDATE_INVALID:子原因` 记录整份候选失败；两者都不计入供应商故障，也不触发切换。Stage 2 同一作用域、同一输入在 `cooldown_seconds` 窗口内连续两次整份候选无效时，从第二次失败结束起暂停重发，回执为 `candidate_cooldown`，不预占或发请求。窗口届满、输入改变、非候选失败或成功记录都会中断该限制；显式 `--force` 也可跳过本项冷却，但不能跳过供应商熔断或重放限制。`emem budget` 显示用量、预占、未知计费和余额；`emem --json status` 显示 `models`、`model_fallbacks` 和 `health_warning`，`brief` 也持续提示阶段降级。`emem doctor` 只做静态检查。安全降级成功时 CLI 仍退出 `0`；`reasons` 反映任务级原因，`filtered_reasons` 单独统计过滤和裁剪。
