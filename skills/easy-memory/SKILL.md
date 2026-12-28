---
name: easy-memory
description: 按需查看本机工作记忆的项目总览、最近进展、历史决策、此前约束与交接；用 emem 渐进检索并核查后台健康，仅经用户授权补录、纠偏或遗忘。
---

# easy-memory

当任务需要项目近况、旧决策、之前约束、持续项目的交接，或用户明确要求查记忆时使用。不因普通问答、每轮会话或发现本机有运行数据而自动查询。保持相同的 `--home` 或 `EASY_MEMORY_HOME`；找不到 CLI 或运行目录时说明缺失，不自行初始化、改环境或读取原始日志。

## 每次使用记忆必须核查健康

检查 `projects`、`recent` 或 `search` 的 `health_warning`。没有该字段表示轻量诊断未发现异常，不等于已确认调度装载。未运行这三项查询，或需核实调度、告警原因或状态时，用同一目录的 `emem --json status`。进一步排障用 `emem --json doctor`；费用、余量与熔断期限用 `emem --json budget`。这些命令不调用模型。

- 如返回 `never_synced`，**主动告诉用户尚无同步记录**，并用 `status` 确认调度。若 `status.scheduler` 明确显示未装载且没有其他已知调度，**主动告诉用户后台尚未运行**。
- 如返回 `stale`，**主动告诉用户心跳超时，近期记录可能缺失**；阈值为严格超过两个同步周期。
- 如返回 `circuit_open`、告警附带熔断标志，或 `status.circuit.open` 为真，**主动告诉用户外部蒸馏已熔断、本地规则仍可用**，必要时附恢复时间。`degraded` 或未知状态说明已知原因或核查受阻，不当作正常。

异常与历史结论一起告知用户，不能只在工具输出中保留。不要为消除告警自行同步、启动服务、切换供应商或重发请求。

## 先看总览或窄搜，再下钻

1. 遇到“你记得什么”“最近在做什么”“某专项进展”等开放式问题，先用 `emem --json projects` 找项目，再用 `emem --json recent [--project KEY] [-k 10]` 读近况。不要用 `search` 猜单字；可用 `--since` 缩小时间范围，借 `origin` 区分本地规则摘录与人工或外部蒸馏。
2. 有明确术语时，`emem --json search QUERY --cwd . -k 3`：按项目、`--kind` 或 `--since` 缩小范围；可用 `--project KEY` 替代 `--cwd`。显式项目未命中不自动扩大范围。
3. 需要前因后果时，用 `emem --json timeline "$FACT_ID"` 读同项目同日邻域；需核验时用 `emem --json show "$FACT_ID"` 读完整正文、版本链和证据定位。只有需要更多信息且 `more_versions` 或 `more_evidence` 为真时，才用 `--evidence-page N` 翻页。

向用户汇报时用 `project_name`，不把 `p_xxx`、`f_xxx` 当作正文；仅排查或治理时附 ID。`search` / `timeline`、`recent`、`show` 的 JSON（含换行）上界分别为 8,000、12,000、16,000 字节。摘要查询保留完整 ID、项目名、状态、估算 token 数和带时区的毫秒时间；遇 `truncated` 且信息不足时优先收窄条件，或按 ID 用 `show` 查原文。空列表不证明没有历史；以当前用户要求、最新源码和现行权威规则为准，不把失效条目当现行规则。

## 写操作、预算与宿主边界

- 只在用户明确授权对应操作后，才用 `add` 补录、`correct` 纠偏或 `forget` 遗忘。先明确具体正文、作用域或目标 ID；纠偏生成新版本，遗忘作用于整条版本链，不能当作对来源或备份的物理删除。不要因用户纠正了当前对话就默认允许持久写入。
- 默认不执行 `init`、`scan`、`distill`、`render`、`sync`、`add`、`correct`、`forget` 或 `install-launchd --apply`，也不修改任务调度、运行配置或笔记视图。外部蒸馏需要明确供应商及项目白名单授权；不要因为读取记忆或预算足够而把证据发给模型。
- L0 只允许由用户授权后接入主控 AGY。Codex/Qoder 子 Agent 保持洁净室，不挂载 L0，只在需要时按本 Skill 被动查询。不要主动注入 L0、遍历 `views/`、写入全局规则或每轮强制检索。
