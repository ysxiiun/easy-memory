# 适配器扩展契约

适配器由代码中的固定注册表创建，不从 TOML 加载任意模块或 shell 命令。实现新适配器需要显式注册、扩展配置校验并加隔离测试；仅修改一个未注册的配置名不会启用它。

## `SourceAdapter`

[协议](../src/easy_memory/sources/base.py) 定义 `discover`、`scan_incremental`、`read_thread`、`check`。来源仅提供受控的 `ProjectRef`、`SessionSnapshot`、`SourceBatch` 和 `SourceCapabilities`，不负责写事实、处理预算或调用模型。

- `discover` 给出可复核的来源项目及排除原因；即使是本机路径，也要先验证根范围、文件系统和来源身份。
- `scan_incremental` 接收复合游标、时钟、待观察线程和需要对账的元数据，按短快照分页。只标记确认完整的批次，失败用稳定的来源错误；不能返回部分事件并悄悄推进游标。
- `read_thread` 用来复核当前可用事件和直接证据，区分来源已删除与来源暂不可读。`check` 只报告一致读取能力与 schema，不做模型试用。

唯一内置来源 `t3_sqlite` 在受保护的 SQLite 只读连接中读取固定投影。macOS 使用禁写、禁网的读取子进程并验证来源边界。不具备安全条件时返回 `E_SOURCE_DEFERRED`；不得仅为绕过失败而启用忽略活动 WAL 的读法，或修改源 SQLite。外部增量来源仍须保证快照、游标、删除和真人证据的等价语义。

## `Distiller`

[协议](../src/easy_memory/distillers/base.py) 的 `generate(packet, limits)` 接收 Stage 1 的 `EvidencePacket` 或 Stage 2 的 `CompactPacket`，以及有界 `Limits`，返回不可信的 `ProviderResponse` 及可确认用量。失败由 `ProviderError` 给出稳定错误码、`sent` 标记和仍可确认的用量，不得暴露原始响应或认证信息。适配器不获得原始会话数据库、来源定位、项目根路径或写库权限。

供应商只生成候选，不控制外发授权、预算、判定证据真伪或提交事实。若适配器实现 `request_units` 以计量完整请求，需对最终序列化字节给出保守上界。核心会复核项目和会话、预占额度、拒绝结构或引用不合法的候选，并按失败类别结算或走规则降级。候选示例（`e1` 须确实出现在本轮证据里）：

```json
{"facts":[{"kind":"rule","text":"发布前保留检查记录","evidence_ids":["e1"]}]}
```

Stage 2 只发送匿名作用域、`a1` 等临时事实编号和必要的安全投影。可见项目的展示名如果只是普通用词，不拦截正文；明确披露项目名、受保护名称、登记 ID、根路径和真实来源定位仍会被拦截。全局包的 `facts` 包含合格的长期画像和跨项目规则，`projects` 包含匿名 key 和安全投影；直接证据始终按事实原项目复核，不外发来源定位。适配器不改变排序、掩盖超限或重发。Stage 2 只接受严格的 `{"retirements":[],"brief":{...}}`，无围栏；项目只提出本轮包内同类型、由旧到新的替代关系，全局不得淘汰事实。全局正文按 `latest_at` 降序、同毫秒按匿名 key 升序保留连续前缀，每条 `summary` 最多 800 字节。Qoder 官方成功信封和 JSON Lines 最终信封不放宽候选要求。

`rule_only`、`qoder_cli`、`openai_compatible` 是内置实现；前者必须能在无外部可执行文件、无密钥、无网络时独立工作。若将来实现 `custom_cmd`，最小扩展方式是 `stdin` 接收同一脱敏证据包、`stdout` 返回受约束 JSON，独立限制目录、进程组、时间、输出字节及外发权限。本期不注册该能力，不支持通过配置执行任意命令。

扩展回归使用仓内独立 `TemporaryDirectory`，分别构造源投影、伪进程、受控 loopback 和可预期时钟；禁止把真实运行库或供应商输出做成公开 fixture。非 T3 的原生对话文件采集、向量检索、MCP Server、常驻 UI 和多设备数据同步不在当前实现范围内。
