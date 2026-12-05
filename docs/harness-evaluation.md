# 观测与评测：设计取舍

> 状态：**部分废弃**（2026-12-01）。本文保留仍然成立的观测设计（trace 保留策略、
> 内存与写入、join keys、存储布局）；指标体系、页面信息架构与诊断三章已随
> `/observation` 页面重做而废弃，现行契约见 [`observation.md`](observation.md)。

## 0. 已锁定的决策

| 决策 | 结论 |
|---|---|
| workspace 快照 | 不做 |
| 后验 verify | 不做 |
| SQLite | 不做；纯文件 + 内存索引 |
| 安全边界 | 不做独立安全评测，只保留 guard 拦截计数作为信号 |
| Satisfaction | 不做 |
| 综合总分 | 不做 |
| 看板治理指标（TSR / 返工 / 队列等待 / 产物校验） | 不做：那是工作流，不是 agent 行为 |
| 诊断（模型驱动、证据包、只读工具） | **已整体移除**（`diagnosis.py`、`evaluation-v1` harness、`/diagnose`） |
| 页面粒度 | 按**会话**聚合，详情下钻到 run 时间线 |

---

## 1. 总体架构

```
运行现场 ──▶ 观测：trace / runs.jsonl / sessions
                 │
                 ▼
            会话级视图：工具行为、耗时构成、tokens 与缓存、压缩与摘要
```

观测是唯一入口：页面只回答“每个会话做了什么、花了多少”，不做判定、不做诊断。

---

## 2. 观测设计

### 2.1 Trace 保留策略

| 事件 | 保留内容 | 频率 |
|---|---|---|
| `run.config` | 模型参数、完整 tool schemas、runtime 配置、env 白名单、git commit/status | 每 run 一条 |
| `llm.start` | **完整 `messages`** + `request_chars` / `request_hash` / `prefix_hash` | 每 LLM 请求一条 |
| `llm.end` | **拼装后的 response**：`content` / `reasoning_content` / `tool_calls` / `usage` / `ttft_ms` / `duration_ms` / `finish_reason` | 每 LLM 请求一条 |
| `llm.chunk` | **默认关闭** | 需要时 `--trace-chunks on` |
| `tool.end` | 参数、结果（超限落 spill）、`status`、`error_kind`、`exit_code`、`edited_files`、`exec_ms` | 每工具调用一条 |
| `context.*` | 触发原因、压缩前后大小、summary invalid、成本 | 每次压缩 |
| `run.metrics` | 运行级指标汇总，不含 final answer | 每 run 一条 |

关键点：

- `messages` **只写一次**，放在 `llm.start`；`llm.end` 不再重复。
- final answer 不重复存：WebUI 在 `session.segments`；CLI/Harbor 在 `agent.end` 带一份。
- 全量 messages 保留后，`run.config` 才是“可复现”的另一半；没有它，模型参数、tool schema、
  runtime 条件仍然对不上。
- `llm.start` / `llm.end` 下沉到单次真实 attempt（`_chat_response`），重试另发 `llm.retry`。
- 页面读取端**不解析** `llm.start` / `llm.chunk`：时间线只需要 `*.end` 的
  `timestamp` 与 `duration_ms`（见 `observation.md` §6.3）。

### 2.2 内存与写入

- `RunTrace.events` 的 `retain_events = all | control | none`：
  - 测试：`all`
  - WebUI / Harbor：`control`（只留控制事件；payload 事件不常驻）
- Harbor 不依赖 `trace.events` 全量，改用 `trace.agent_error()` / `trace.event_count`。
- `EventEmitter` 不常驻每个 `assistant.delta`；实时消费靠订阅，历史靠 session segment。
- 写入走异步 writer；只有 `llm.chunk` 可丢并计 `trace.dropped`，关键事件
  （`run.config` / `run.metrics` / `agent.end`）永不丢；`flush()` 用 `await queue.put(_STOP)`。
- 序列化用 `ensure_ascii=False, separators=(",", ":")`，减少体积和 CPU。
- 不做 gzip、不做快照；只记录 `trace_bytes`，超过阈值告警。

### 2.3 Join keys

Trace 头部和 `run.config` 带同一组键：

```
origin: cli | webui | harbor | diagnosis | improvement   # 后两个是历史值
run_id
session_id
task_id
run_index
harness_id
genes_hash
model
```

`origin` 是**筛选维度**，不是排除：历史 `diagnosis` / `improvement` run 仍留在
`runs.jsonl` 里，只是不再产生。

Board 的 append-only 事件流 `state/board_events.jsonl` 仍然存在（`task_created`、
`task_deleted`、`status_changed`、`comment_added`、`run_claimed`、`run_requeued`、
`run_finished`），但**观测页不再读它**：看板生命周期是工作流指标。

### 2.4 存储：纯文件 + 内存索引

```
$SUNAGENT_ROOT/state/  (默认 ~/.sunagent/state/)
├── traces/run-*.jsonl                # 权威，完整可回放
├── sessions/*.json                   # 权威
├── board.json                        # 当前状态权威
├── board_events.jsonl                # board 生命周期
└── metrics/
    └── runs.jsonl                    # 一行一个 run.metrics，观测主数据源
```

- 观测服务启动时只读 `runs.jsonl`，按 `session_id` 聚合；详情页才按 `run_id` 读 trace。
- 不做 SQLite；数据量到“几十万 run、查询 >10 秒”再考虑。
- `runs.jsonl` 按月轮转即可，当前不需要。

---

## 3. 已废弃的章节

以下内容随 `/observation` 重做而失效，保留标题只为让旧链接有落点：

| 原章节 | 现状 |
|---|---|
| 三、评测指标体系（TSR / VCR / 幻觉完成 / 返工 / 队列等待） | 删除；现行口径见 `observation.md` §6 |
| 四、WebUI 评测页（八个 Tab、`/evaluation` 路由） | 删除；现行页面见 `docs/webui.md` |
| 五、诊断与改进建议（bundle、只读工具、`/diagnose`） | 删除；代码与 harness 一并移除 |
| 六、实施计划（Phase 0–5） | 已完成，历史记录见 git |
