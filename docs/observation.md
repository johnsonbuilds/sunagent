# 观测契约：run.config、run.metrics 与会话级口径

本文是观测链路的**契约文档**：埋点写什么、指标怎么算、页面读什么。
代码实现见 `src/agent_runtime/run_records.py`（记录结构）、
`src/agent_runtime/trace_stats.py`（实时计数）、`src/agent_runtime/trace.py`
（trace 写入）、`src/agent_runtime/metrics.py`（索引落盘）、
`webui/observation.py`（会话聚合与 API）、`webui/trace_spans.py`（trace 读取）。

页面本身见 `docs/webui.md` 的 “The observation page”。

## 1. 非目标

- 不做 workspace 快照，不做后验 verify，不做 SQLite，不做综合总分。
- 不做看板治理指标（TSR / 返工 / 队列等待 / 产物校验）：那是工作流，不是 agent 行为。
- 不做模型驱动的自动诊断：该功能已整体移除（`diagnosis.py`、`evaluation-v1` harness）。
- 不宣称安全边界：guard 拦截次数只是信号。

## 2. 存储与写入责任

```
$SUNAGENT_ROOT/state/             # SUNAGENT_ROOT，默认 ~/.sunagent（模型不可写）
├── traces/run-*.jsonl            # 权威：完整可回放，含 run.config / run.metrics
├── metrics/runs.jsonl            # 索引：一行一条 run.metrics
├── sessions/*.json               # 权威：会话（含完整对话与压缩快照）
├── board.json                    # 当前状态权威
└── board_events.jsonl            # board 生命周期事件
```

| 文件 | 写入者 | 说明 |
|---|---|---|
| `traces/run-*.jsonl` | `RunTrace`（`src/agent_runtime/trace.py`） | 每 run 一个文件，事件 append-only |
| `metrics/runs.jsonl` | **调用方**：`webui/server.py`、`run_agent.py`、`integrations/harbor.py` | 调 `metrics.finalize_run()`，它在 `finally` 里写 `run.metrics` trace 事件 + `append_run_metrics()`，两者不可能不一致 |
| `sessions/*.json` | `SessionStore.save()` | 会话元数据与完整对话 |
| `board.json` | `BoardStore` | 只存当前状态 |
| `board_events.jsonl` | `BoardStore` | 只记 board 生命周期，键为 `task_id` |

- `metrics/runs.jsonl` 里的一行可以**由 trace 重建**；删掉 `metrics/` 不丢信息（见 §2.2）。
- 追加用 `O_APPEND` 写一行（短写会补完/记录 warning），行内不会被其他进程插入；写入方保证一行不超过 1MB。
- 脏行（非法 JSON、合法 JSON 但不是对象、截断行）在读取时跳过并记 warning，不会变成幽灵 run。
- `RunTrace` 只管 trace，不决定 metrics 索引位置。

### 2.1 trace 保留与事件字段

| 项 | 契约 |
|---|---|
| `retain_events` | `all`（测试）/ `control`（WebUI、Harbor，只留控制事件）/ `none`；payload 事件不入内存但一定落盘 |
| `llm.start` | 每次真实 attempt 一条：`messages` / `request_chars` / `request_hash` / `prefix_hash` / `attempt` |
| `llm.end` | 同一 attempt 的组装响应：`content` / `reasoning_content` / `tool_calls` / `usage` / `ttft_ms` / `duration_ms` / `finish_reason` / `status` |
| `llm.chunk` | 默认关闭（`RunTrace(trace_chunks=True)` 或 CLI `--trace-chunks on`），也是唯一可被丢弃并计入 `dropped_events` 的事件 |
| `tool.start` | 每次已校验调用一条：`tool` / `tool_call_id` / `arguments`（`arguments` 只在这里写，`tool.end` 不重复） |
| `tool.end` | `result`（尾部预览）/ `result_chars` / `spill_path` / `status` / `error_kind` / `exit_code` / `edited_files` / `exec_ms`（调用本身）/ `duration_ms`（含 render 与 spill I/O）；先 render 后发事件，spill 路径与结果同一记录 |
| `tool.error` | 与 `tool.end(status="error")` **成对**发出（`agent/tool_runner.py:163` 与 `:143`）；读侧只数 `tool.end`，否则失败率翻倍 |
| `context.{strategy}` | 每次实际发生 compaction 一条：`duration_ms` / `original_chars` / `request_chars` / `request_count` / `budget`；`run.metrics` 的 `latency_ms.summarizer` 就是这些 `duration_ms` 之和 |
| `context.llm_summary.{yield,invalid,error}` | 摘要器每次被计费的调用一条：`yield` 成功、`invalid` 产出不合规、`error` 调用抛错；`invalid` 带 `reason` / `attempt` / `finish_reason` |
| `guard.block` / `policy.block` | 保留监听的通用拦截事件；当前实现不发这两个事件，拦截以 `tool.end` 的 `status="error"` + `error_kind="command_blocked"` 出现，`RunStats` 按此计 `policy_blocks` |
| `run.config` / `run.metrics` | 每个 run 各一条；`run.config` 在首个 LLM 请求前发出（git 信息缓存 + 2s 超时） |
| 丢弃与 flush | 队列满时只丢 `llm.chunk`；控制事件改写进 flush 待写区，不丢；`flush` 用 `await queue.put` 投停止位 |

### 2.2 重建索引（`scripts/rebuild_metrics.py`）

`runs.jsonl` 是派生文件：每条 trace 末尾的 `run.metrics` 事件就是它的那一行。
所以索引被删、写坏或换机器时，从 `traces/` 重建即可，无需重算任何指标。

```
uv run python scripts/rebuild_metrics.py                  # dry run，只报告不写
uv run python scripts/rebuild_metrics.py --write           # 原子替换 runs.jsonl
uv run python scripts/rebuild_metrics.py --write --keep-existing
```

| 行为 | 契约 |
|---|---|
| 数据源 | 每条 trace 里**最后一条** `run.metrics` 事件；同一个 `run_id` 出现两次时以 `finished_at` 更晚的为准 |
| 没有 `run.metrics` 的 trace | 跳过并计数；不重放事件、不估数 |
| 写入 | 先写 `<name>.tmp` 再 `os.replace`，中断不会留下写了一半的索引；行格式与 `append_run_metrics` 完全一致 |
| `--keep-existing` | 合并现有行，**已有行优先**（那行是 run 结束时写的，trace 可能已被截断）；不加则只信 trace |
| 顺序 | 按 `(finished_at, run_id)` 排序，与追加顺序一致 |

## 3. Join keys 与 `origin`

每条 `run.config`、每条 `run.metrics`、每个 trace 头部都带同一组键：

| 键 | 含义 |
|---|---|
| `run_id` | 一次 run 的唯一 id；board `runs[].run_id` 必须与 trace 文件同名 |
| `origin` | `cli` / `webui` / `harbor` / `diagnosis` / `improvement`（后两个是历史值，不再产生） |
| `session_id` | 会话 id；CLI/Harbor 为 `null` |
| `task_id` | board 任务 id；普通聊天、CLI、Harbor 为 `null` |
| `run_index` | 该任务第几次执行，1-based；非 board run 为 `null` |
| `harness_id` / `genes_hash` | harness 身份与基因组指纹 |
| `model` | catalog id |

会话级视图按 `session_id` 聚合，`origin` 只作为筛选维度。

## 4. `run.config`

每次 run 一条事件（`event_type == "run.config"`，`iteration == 0`），记录
「这一跑是在什么条件下发生的」。没有它，trace 再全也复现不了。

| 字段 | 类型 | 含义 |
|---|---|---|
| `run_id` / `origin` / `session_id` / `task_id` / `run_index` | 见上表 | join keys |
| `harness_id` / `genes_hash` / `model` | str | harness 与模型身份 |
| `model_params` | object | `temperature` / `max_tokens` / `stream` 等实际请求参数 |
| `tools` | array | **完整 tool schemas**（名称、描述、参数 schema） |
| `runtime` | object | 白名单后的 runtime 配置（模型目录 id、预算、压缩阈值、`streaming`） |
| `env` | object | 白名单环境变量（`AGENT_RUNTIME_*`），**不含密钥** |
| `git` | object | `commit` / `dirty` / `status_count`；异步 + 超时 + 失败记 `null` |

## 5. `run.metrics`

计数由 `RunStats` 在**事件发出时**累加（`trace_stats.RunStats.observe`），不是 run 结束后回扫
`trace.events`；因此 `retain_events=control`（WebUI/Harbor）丢弃 payload 事件不影响任何数字。
`finalize_run()` 是唯一汇总入口：`agent.end` 给出 token 台账，`tool.end` 给出工具计数与产物证据，
`llm.end` 给出延迟/首字/缓存 token，`context.llm_summary.*` 给出摘要尝试与无效次数。
每次 run 一条事件（`event_type == "run.metrics"`），并原样 append 到 `metrics/runs.jsonl`。
结构由 `run_records.RunMetrics` 定义。

| 字段 | 类型 | 含义 |
|---|---|---|
| join keys | 见 §3 | 聚合与下钻 |
| `status` | `completed` / `error` / `cancelled` | run 结局 |
| `has_answer` | bool | 本轮是否产出非空 final answer；正文不重复存（WebUI 在 `session.segments`，CLI/Harbor 在 `agent.end`） |
| `started_at` / `finished_at` / `duration_ms` | float | 端到端时长 |
| `iterations` | int | LLM 迭代次数 |
| `tool_calls` / `tool_errors` | int | 工具调用总数与失败数（按 `tool.end.status` 判定） |
| `error_kinds` | object | `error_kind -> count`（`validation` / `not_found` / `exit_code` / `command_blocked` / …）；schema 校验拒绝统一记 `validation` |
| `edited_files` | array | 成功的 `write_file` / `edit_file` / `apply_patch` 产生的文件 |
| `tokens` | object | `prompt` / `completion` / `cached` / `summarizer` / `total` |
| `latency_ms` | object | `llm` / `tool` / `summarizer` / `overhead` |
| `ttft_ms` | float \| null | 首 token 延迟 |
| `retries` | int | LLM 重试次数 |
| `summary_invalid` | int | 摘要被判无效的次数 |
| `summary_attempts` | int | 摘要生成尝试次数（一次压缩可能重试，也可能走不调模型的分支） |
| `compactions` | int | 上下文压缩次数（含不调摘要模型的分支） |
| `policy_blocks` | int | guard 拦截次数（仅信号） |
| `error` | `{stage, code}` \| null | 失败阶段与错误类别 |
| `trace_bytes` | int | trace 文件大小，用于体积告警 |
| `dropped_events` | int | 写入队列满时丢弃的事件数（只会是 `llm.chunk`；控制事件永不丢） |

`tokens` 的两个不变量：

- `cached` 是 `prompt` 的子集（OpenAI / DeepSeek 口径），只是并列展示，**不计入** `total`；
  数值汇总自 `agent.end` 的台账，provider 适配层按 `cached_tokens` /
  `prompt_tokens_details.cached_tokens` / `prompt_cache_hit_tokens` 三种写法兼容解析，缺失记 `0`；
- `summarizer` 是独立计费的一次调用，`total = prompt + completion + summarizer`，即
  `prompt` / `completion` 里**不含**摘要消耗。

浮点字段（`started_at` / `finished_at` / `duration_ms` / `ttft_ms` / `latency_ms.*`）写入前
必须有限：`NaN` / `Infinity` 不是标准 JSON，写入方会归一为 `0`（`ttft_ms` 归一为 `null`），
`append_run_metrics()` 以 `allow_nan=False` 兜底。

兼容规则：新增字段必须带默认值；读取方忽略未知键、缺失键取默认值。所以历史行
不因加字段而失效，加字段也不算破坏性变更。

## 6. 会话级口径

一个**会话** = 同一 `session_id` 下的全部 run。列表与详情都按这个粒度聚合。

### 6.1 列表（只读 `runs.jsonl`）

| 指标 | 定义 |
|---|---|
| `runs` / `iterations` | 逐 run 求和 |
| `tool_calls` / `tool_errors` | 逐 run 求和；`tool_error_rate = tool_errors / tool_calls`，分母为 0 时 `null` |
| `tokens` | `prompt` / `completion` / `cached` / `summarizer` / `total` 逐 run 求和 |
| `cache_hit_rate` | `Σcached / Σprompt`；`Σprompt == 0` 时 `null`。命中率为 0 且 prompt>0 表示 provider 未上报，页面显示 `—` |
| `latency_ms` | `llm` / `tool` / `summarizer` / `overhead` 逐 run 求和 |
| `duration_ms` | 逐 run 求和（总墙钟时间，不做分位） |
| `ttft_ms` | 各 run `ttft_ms` 的**中位数**（非流式 run 无值，不参与） |
| `compactions` / `summary_attempts` / `summary_invalid` | 逐 run 求和（run 级计数是权威值） |
| `status` | `completed` / `error` / `cancelled` 的 run 数 |
| `model` / `harness` | 取**最近一个 run** 的值；`models` 给出会话内出现过的全部模型 |
| `title` / `created_at` / `updated_at` | `SessionStore`；会话文件缺失时标题为 `null`、时间回退到首/末 run |

时间窗口按 run 的 `finished_at`（缺失回落到 `started_at`）过滤；排序键为
`updated_at` / `runs` / `tokens` / `tool_calls` / `tool_error_rate` / `duration_ms` /
`summary_invalid`，缺失的率在升序与降序里都排在最后。

### 6.2 详情（读该会话的 trace）

| 指标 | 定义 |
|---|---|
| 工具表 `calls` | `tool.end` 事件数 |
| 工具表 `errors` | `tool.end` 中 `status == "error"` 的数量；**`tool.error` 不计数** |
| 工具表 `total_ms` | `Σ(exec_ms ?? duration_ms)`；不做 p50/p95/max（跨任务不可比） |
| 工具表 `error_kinds` | 该工具失败时的 `error_kind` 计数（`null` → `unknown`） |
| `llm_requests` | `llm.end` 中 `status == "success"` 的条数；`llm.end` 每个 attempt 一条，重试会多 |
| 压缩次数 | `context.<strategy>` 事件数（排除 `.text` 后缀），按 strategy 分列 |
| 摘要尝试 | `context.llm_summary.yield` + `.invalid` + `.error` 事件数（每次 = 一次被计费的摘要调用） |
| 摘要失败 | `.invalid` + `.error` |
| 摘要耗时 | 各 `context.*` 事件的 `duration_ms` 之和（含不调模型的 `turn_fold`） |
| 摘要器 tokens | `runs.jsonl` 的 `tokens.summarizer`（摘要器调用不写 `llm.start/end`，没有逐次明细） |

**两套数字的分工**：`summary.compactions/attempts/invalid` 用 run 级计数（永远存在、权威）；
`strategies` / `events` / `invalid_reasons` 是 trace 采样，另给 `runs_without_trace` 与
`trace_truncated` 标明是否完整。

### 6.3 时间线

每个 span 只用一个事件：`end = timestamp`、`start = timestamp - duration_ms`，**不做配对**。

| 事件 | span |
|---|---|
| `llm.end` | LLM 请求（`kind=llm`） |
| `tool.end` | 工具调用（`kind=tool`，`label=tool`） |
| `context.<strategy>` | 压缩（`kind=summary`，`label=strategy`） |

坐标是相对该 run 起点的毫秒偏移。读取端只解析 `llm.end` / `tool.end` / `context.*` /
`memory.llm_summary*`：`llm.start` 携带完整请求 `messages`（实测占单会话 trace 字节的 97%），
`llm.chunk` 是流式增量，两者都不需要。

上限：每会话最多 **2000 个 span**、最多**解析** **50 MB** 字节（被跳过的行不计）、
事件表最多 500 条；触顶即停并置 `truncated`。

### 6.4 边界

- 分母为空的率一律 `null`，不返回 `0`：`0%` 和“没有可判定的样本”是两件事。
- 旧 trace 缺 `usage` / `exec_ms` 不做兼容：缺字段按 0 处理，不标注“数据不可用”。
- 会话在 `sessions/*.json` 里但没有任何 run 时：列表不显示，直接访问详情返回空结构。

## 7. API

实现在 `webui/observation.py`（`ObservationStore`），路由挂在 `webui/server.py`。

| 端点 | 参数 | 说明 |
|---|---|---|
| `GET /api/observation/sessions` | `range`(默认 `7d`)、`origin`、`harness`、`model`、`q`、`sort`(默认 `updated_at`)、`order`(默认 `desc`)、`page`(默认 1)、`page_size`(默认 50，上限 200) | 会话列表 |
| `GET /api/observation/sessions/{session_id}` | — | 会话详情；未知会话 404 |
| `POST /api/observation/refresh` | — | 强制重建 runs 索引 |

- 索引在首次查询时按文件大小增量刷新（只解析新追加的整行）；文件变小，或 inode 变了
  （原子替换式轮转，新文件可能更大），都整体重建。半行不会被解析，补齐后再读。
- 行按 `run_id` 去重（`dict` 保序，后行覆盖前行）：重复的一行不会把指标算两次。
- 失败的行（非法 JSON、非对象、缺 `run_id` 或 `session_id`）计进 `skipped_lines`，
  不进任何指标；`refresh`（`force=True`）重建时该计数归零重数。
- 参数非法（未知 `range` / `sort` / `order` / `origin`，`page < 1`，`page_size` 越界）→ 400。
- 详情只读该会话的 trace，按 `webui/trace_spans.py` 的预算封顶（§6.3）。
