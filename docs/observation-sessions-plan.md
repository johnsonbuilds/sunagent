# WebUI 观测页（/observation）：实施方案

> 状态：**已实施**（2026-12-01）。三个 Phase 全部落地，`uv run python -m pytest -q`
> 1014 passed / 62 subtests，`npm run typecheck` 与 `npm run build` 通过。
> 实施中相对本方案的三处调整：
> 1. 页面与接口统一改名为 **observation**（`/observation`、`/api/observation/*`、
>    `webui/observation.py`、`components/observation/*`、`obs-*` 类名与 i18n 键）。
> 2. 手机端（≤860px）详情面板改为**从右侧滑出的固定浮层**（遮罩 + Esc 关闭 + 安全区），
>    而不是上下堆叠——堆叠会把内容挤掉。
> 3. 详情里的 `summary.compactions/attempts/invalid` 用 run 级计数（权威），
>    `strategies` / `events` / `invalid_reasons` 是 trace 采样，另给
>    `runs_without_trace` 与 `trace_truncated` 标明完整性。
>
> 实测：会话列表 85 个会话 22 ms；最大会话（6 run / 61.5 MB trace）详情 163 ms，
> 只解析 1.23 MB；工具表与压缩计数与暴力扫描逐项一致。

> 范围（实现会改到的全部东西）：
> - **webui 观测**：`/observation` 页面、`webui/observation.py`、`webui/server.py` 的 observation 路由、
>   前端 `views/ObservationPage.tsx` / `components/observation/*` /
>   `lib/{useObservation.ts,types.ts,observation.ts,i18n.tsx}` / `app/styles/observation.css`。
> - **诊断整体删除（webui + runtime）**：`src/agent_runtime/diagnosis.py`、`harnesses/observation-v1.yaml`、
>   `storage.diagnosis_dir()`、`webui/turn_context.py` 的诊断工具分支、`webui/server.py` 的诊断路由、
>   `webui/sessions.py` 的诊断元数据、`harness/{schema,loader}.py` 的 `internal` 机制。
> - **测试与文档**：`tests/test_diagnosis.py`、`tests/webui/{test_observation,test_sessions}.py`、
>   `docs/{evaluation,harness-evaluation,webui,webui-frontend,storage}.md`、`README.md`。
> - **不改**：`webui/board.py` 与 board 事件流、trace 的记录内容（`llm.start.messages` 等保持现状）、
>   `runs.jsonl` 的记录契约。
> 前置结论：现有页面「数据很丰富但没有价值」——8 个 tab 里大半是看板治理指标
> （funnel / TSR / VCR / rework / queue / artifact），与 agent 跑得好不好无关；
> 真正想要的「每个会话的工具行为、耗时、失败率、上下文压缩行为、token 与缓存命中」
> 反而没有一处完整展示。

---

## 0. 结论摘要（已确认的决定）

| 事项 | 结论 |
|---|---|
| 看板向指标（funnel / TSR / first pass / rework / queue wait / VCR / hallucinated / artifact） | **全部删除** |
| `tasks` tab、task 详情抽屉、`top_offenders` | **删除** |
| `benchmarks` tab | **删除** |
| 诊断（`diagnose` / `diagnoses` 接口与 UI） | **从 webui 移除，不另建页面** |
| 聚合粒度 | **按会话**（一个 webui 会话 = 该 `session_id` 下的全部 run） |
| 按天趋势图 | **不做** |
| run 时间线（甘特） | **做** |
| 工具表指标 | 只留 **调用次数 / 失败数 / 失败率 / 总耗时 / 主要错误类型**；不做 p50 / p95 / max / 占总时间比（跨任务不可比，没有实际意义） |
| 空会话（没有任何 run） | **不显示** |
| 旧 trace 缺 `usage` 字段 | **不做兼容、不标注**，按 0 处理 |
| 工具表失败率口径 | 只数 `tool.end.status == "error"`，**不数 `tool.error`**（同一次失败的第二条事件） |
| trace 内容开关（`messages` / `content` / chunk 是否落盘） | **不做**：`llm.start.messages` 保留，`llm.chunk` 维持现有默认关 |

---

## 1. 现状盘点（代码事实）

### 1.1 现在的页面

`webui/frontend/views/ObservationPage.tsx`（748 行）分 8 个 tab：

| tab | 数据来源 | 内容 | 处置 |
|---|---|---|---|
| overview | `overview` + `board-overview` | funnel、TSR 趋势、TCR 趋势、rework 原因、**按 task** 的 top tokens/wall/rework、数据质量 | 整块删除 |
| validity | `board-overview` | 判分任务数、VCR、幻觉完成、切片 TCR | 删除 |
| process | `overview` | error_kinds、迭代直方图、错误 stage、schema/policy/retry | 删除（detail 里保留工具错误类型） |
| efficiency | `overview` + `board-overview` | token 构成、延迟构成、缓存命中、token 趋势、时长直方图、p50/p95/TTFT、queue wait、**按 task** top tokens | 保留 token 构成 / 延迟构成 / 缓存命中 / TTFT，其余删除，且**下放到会话** |
| reliability | `overview` | error/cancel/retry 率、摘要 attempts / invalid / compactions、错误分布、时长直方图 | 摘要与压缩事件下放到会话详情；其余删除 |
| tasks | `tasks` + `task_detail` + `runs/{id}` | 任务表 + 详情抽屉（含 trace digest） | 删除 |
| benchmarks | `benchmarks` | Harbor 评测记录 | 删除 |
| diagnosis | `diagnoses` + `diagnose` | 诊断会话列表与发起 | 删除 |

### 1.2 代码体积（`webui/observation.py` 2017 行，按块）

| 行区间 | 行数 | 内容 | 处置 |
|---|---|---|---|
| 66–179 | ~114 | 异常类、`_percentile_sorted` / `_percentile` / `_ratio` / `_mean` | `_percentile_sorted` 保留（会话 TTFT 中位数）；`_mean`、`_percentile` 删除（只服务 queue wait） |
| 182–284 | ~103 | `_DayNames`、`_RunBucket`、`_bucket_into`、`_trend_row`、`_slice_row`、`_bucket_of`、`_histogram` | 删除（不做趋势/直方图/切片） |
| 287–319 | ~33 | `_text` / `_first_text` / `_number` / `parse_range` | `_text`、`_number`、`parse_range` 保留；`_first_text` 删除（只服务 board 事件） |
| 323–421 | ~99 | `BoardEvent`、`TaskFacts`、`_expects_artifact` | 删除（诊断一并移除后无人使用） |
| 424–471 | ~48 | `_stat_of` / `_rotated` / `_read_appended`（增量读 jsonl） | 保留 |
| 474–671 | ~198 | `ObservationStore` 构造、`refresh`、`_refresh_runs`、`_parse_run`、`_refresh_events`、`_refresh_sessions` | 保留（`_refresh_events` 删） |
| 672–875 | ~204 | `overview` + `_overview_payload` | 重写为 `sessions()` |
| 877–1143 | ~267 | `board_overview`、`_board_payload`、`_board_trends`、`_fact_metrics`、`_top_offenders`、`_artifact_payload`、`_task_facts`、`_apply_events` | 删除 |
| 1145–1292 | ~148 | `tasks`、`_task_row`、`_task_metrics`、`task_detail` | 删除 |
| 1294–1356 | ~63 | `run_detail`、`_has_trace`、`_board_run`、`_trace_path`、`_digest` | 删除（并入会话详情） |
| 1358–1467 | ~110 | `_build_digest`（只做计数，不含时间线） | 重写为 trace span 解析 |
| 1469–1529 | ~61 | `benchmarks`、`_load_records` | 删除 |
| 1533–1924 | ~392 | `diagnose`、bundle、case card、`diagnoses`、`run_metrics` | 删除 |
| 1927–1998 | ~72 | `_normalize_target`、`_target_key`、`_diagnosis_title`、`_environment`、`_human_feedback` | 删除 |

### 1.3 真实数据（本机 `workspace/`，非推测）

- （快照：2026-12-01 本机 `workspace/`）214 条 `metrics/runs.jsonl`、84 个 `session_id`、704 份 trace；
  origin 只有 `webui`(212) 与 `diagnosis`(2)。
- 工具调用 5504 次、失败 210 次，总体失败率 3.8%。
- 缓存 `Σcached 166.45M / Σprompt 175.86M` ≈ 94.7%；其中 **7 个会话 cached=0 且 prompt>0**
  （provider 没上报缓存，不能用 0% 展示）。
- 一个 6-run 会话（sess-20261129-114040-ee0256）的工具分布（61.5 MB trace / 923 个目标事件，
  跳过 `llm.start` 后约 0.1 秒）：

  ```
  run_command   n=208 err=0
  edit_file     n= 44 err=1  (value_error)
  apply_patch   n= 10 err=3  (value_error)
  execute_code  n=  3 err=0
  read_file     n=  2 err=0
  write_file    n=  1 err=0
  ```

- **摘要质量问题的真实样例**（sess-20261129-114040-ee0256）：压缩 145 次、摘要尝试 289 次、
  invalid 287 次，原因集中在 `summary missing required section '## 4. Open Questions'`（125 次）、
  `'## 3. Working Context & Anchors'`（91 次）、`'## 2. Next Move'`（71 次），且 `finish_reason=length`
  （摘要被 `summary_max_tokens` 截断）。这是整个页面里最有价值的一条信号，
  现在只体现为 reliability tab 的一个百分数。

### 1.4 会算错的四个口径（代码锚点，重写时必须避开）

| 坑 | 事实 | 正确做法 |
|---|---|---|
| 工具失败双计 | `tool.error` 与 `tool.end(status=error)` 对同一次失败各发一条（`agent/tool_runner.py:163` 与 `:143`；`agent/tool_dispatch.py:274` 与 `:278`） | 只数 `tool.end` |
| LLM 请求虚高 | `llm.end` **每个 attempt 一条**（`agent/llm_request.py:130`），retry 会多一条 | 成功请求数用 `status == "success"`；attempt 总数 = `llm.end` 条数；重试 = `llm.retry` 条数，三者分列 |
| 压缩 / 摘要混算 | `RunStats.compactions` 对任何带 `request_chars` 的 `context.*` 事件 +1（`agent/context/view.py:149` 发射 `context.<strategy>`），所以 `turn_fold` 也算"压缩"；`summary_attempts` 只数 `context.llm_summary.*`。实测同一批数据里出现 `attempts=0 / compactions=112` 与 `attempts=289 / compactions=145` 两种自相矛盾的行 | 三个数分开：压缩次数（按 strategy 分）、摘要尝试（`yield`+`invalid`+`error`）、摘要失败（`invalid`+`error`） |
| 旧 trace 无 usage | 最早的 60 份 trace 的 `llm.end` 100% 没有 `usage` 字段（新 trace 895/902 有） | 按决定：不兼容、不标注 |

---

## 2. 目标设计

### 2.1 页面形态

```
/observation
┌ 筛选：range(24h/7d/30d/all) · model · harness · origin · 搜索 ────────────┐
│ 会话表（默认按最近活跃倒序，一行一个会话）                                │
│ 最近活跃 标题 模型 harness runs 迭代 工具次数 失败率 时间构成 tokens 缓存命中 摘要(尝试/失败) │
│ 点击行 → 打开详情（右侧栏，宽度约 60%）                                   │
└──────────────────────────────────────────────────────────────────────────┘

详情
├ 会话汇总：tokens(prompt/completion/cached/summarizer/total) · 缓存命中率
│           时间构成条（LLM / tool / summarizer / overhead）· TTFT
├ run 时间线（甘特）：每个 run 一行，span = LLM 请求 / 工具调用 / 压缩摘要
├ 工具表：工具 调用次数 失败数 失败率 总耗时 主要错误类型
└ 上下文事件表：时间 run/迭代 类型(压缩|摘要产出|摘要无效) 耗时 原始字数→请求字数 原因

不做：按天趋势、直方图、切片图、按 task 的任何视图、任务表、基准表、诊断面板。
```

交互约定：
- 会话表可排序（最近活跃 / tokens / 工具次数 / 失败率 / 摘要失败数）、可翻页（默认 50 行）、
  搜索框按标题或 `session_id` 过滤，250ms 防抖。
- 详情用右侧栏（不是全屏弹框）；关闭后回到列表原位置。
- 加载中/空态/字段缺失一律显示 `—`，不显示 0。

### 2.2 接口契约

**新增**

| 接口 | 参数 | 说明 |
|---|---|---|
| `GET /api/observation/sessions` | `range`(默认 `7d`)、`model`、`harness`、`origin`、`q`、`sort`(默认 `updated_at`)、`order`(默认 `desc`)、`page`(默认 1)、`page_size`(默认 50，上限 200) | 会话列表 |
| `GET /api/observation/sessions/{session_id}` | — | 会话详情；未知会话 → 404 |

**保留**

| 接口 | 说明 |
|---|---|
| `POST /api/observation/refresh` | 强制重建 runs 索引 |

**删除**

`/api/observation/overview`、`/board-overview`、`/benchmarks`、`/tasks`、`/tasks/{id}`、
`/runs/{id}`、`/diagnose`、`/diagnoses`。

**会话列表响应**

```json
{
  "range": "7d", "since": 1795500000.0, "total": 82, "page": 1, "page_size": 50,
  "rows": [{
    "session_id": "sess-20261129-114040-ee0256",
    "title": "…", "origin": "webui", "model": "…", "harness": "coding-v1",
    "models": ["…"],
    "created_at": 1795900000.0, "updated_at": 1795910000.0,
    "runs": 6, "iterations": 214,
    "tool_calls": 268, "tool_errors": 4, "tool_error_rate": 0.0149,
    "tokens": {"prompt": 14548328, "completion": 112828,
               "cached": 13613312, "summarizer": 21609612, "total": 36270768},
    "cache_hit_rate": 0.9357,
    "latency_ms": {"llm": 717552, "tool": 24502, "summarizer": 4254148, "overhead": 30792},
    "duration_ms": 5026993.0, "ttft_ms": 2099.8,
    "compactions": 145, "compaction_strategies": {"llm_summary": 145},
    "summary_attempts": 289, "summary_invalid": 287,
    "status": {"completed": 5, "error": 0, "cancelled": 1}
  }]
}
```

**会话详情响应**

```json
{
  "session": { /* 与列表行同结构 */ },
  "runs": [{
    "run_id": "run-5101a7f39d24", "run_index": null, "status": "completed", "has_answer": true,
    "started_at": 1795949482.34, "duration_ms": 309003.86, "iterations": 39,
    "tool_calls": 57, "tool_errors": 3, "llm_requests": 39,
    "tokens": {"prompt": 1867818, "completion": 22778, "cached": 1704192,
               "summarizer": 608638, "total": 2499234},
    "latency_ms": {"llm": 172149.43, "tool": 8528.94, "summarizer": 128008.77, "overhead": 316.72},
    "ttft_ms": 2485.9,
    "compactions": 5, "summary_attempts": 9, "summary_invalid": 8,
    "trace": {"bytes": 7751633, "spans": 233, "truncated": false}
  }],
  "tools": [{
    "tool": "apply_patch", "calls": 10, "errors": 3, "error_rate": 0.3,
    "total_ms": 386.6,
    "error_kinds": [{"kind": "value_error", "count": 3}]
  }],
  "summary": {
    "compactions": 145, "attempts": 289, "invalid": 287, "errors": 0,
    "total_ms": 4254148.0, "summarizer_tokens": 21609612,
    "invalid_reasons": [{"reason": "summary missing required section '## 4. Open Questions'", "count": 125}],
    "events": [{
      "run_id": "run-5101a7f39d24", "iteration": 1, "kind": "compaction|summary|invalid",
      "at_ms": 30822.13, "duration_ms": 30759.91,
      "original_chars": 243977, "request_chars": 102201,
      "budget": 60000, "reason": null, "attempt": null,
      "finish_reason": null, "prompt_tokens": 0, "completion_tokens": 0
    }]
  },
  "timeline": {
    "truncated": false,
    "runs": [{
      "run_id": "run-5101a7f39d24", "start_ms": 0.0, "end_ms": 309003.86,
      "spans": [{"kind": "llm|tool|summary", "label": "run_command",
                 "start_ms": 1020.0, "end_ms": 1265.3,
                 "status": "success", "iteration": 3}]
    }]
  }
}
```

### 2.3 数据来源

| 字段 | 来源 | 备注 |
|---|---|---|
| 会话列表全部数值 | `metrics/runs.jsonl` 按 `session_id` 聚合 | 214 行全量扫描 + 聚合实测 ~6 ms，**不读 trace** |
| `title` / `created_at` / `updated_at` | `SessionStore`（`sessions/*.json`） | 会话文件缺失时标题回退成 `session_id`，`created_at` 回退首 run 的 `started_at` |
| `model` / `harness` / `origin` | 优先 run 记录，其次 `Session.model/harness/origin` | 一个会话内换过模型时取**最近一个 run** 的值，并另给 `models` 去重列表 |
| 工具表 / 摘要事件 / 时间线 | 只扫该会话的 trace | 子串预筛后只解析 `llm.end` / `tool.end` / `context.*`；`llm.start`（完整 `messages` 副本）与 `llm.chunk` 直接跳过 |

### 2.4 指标口径（写死在这里，实现与测试都照此）

| 指标 | 定义 |
|---|---|
| `tool_calls` | `tool.end` 事件数 |
| `tool_errors` | `tool.end` 中 `status == "error"` 的数量；`tool.error` 不计数 |
| `tool_error_rate` | `tool_errors / tool_calls`；`tool_calls == 0` → `null` |
| 单工具 `total_ms` | `Σ(exec_ms ?? duration_ms)`（老 trace 没有 `exec_ms`，回退 `duration_ms`）；不做 p50/p95/max |
| 单工具 `error_kinds` | 该工具 `tool.end.status == "error"` 的 `error_kind` 计数（`null` → `"unknown"`） |
| `llm_requests` | `llm.end` 中 `status == "success"` 的条数（成功请求）；attempt 总数取 `llm.end` 全部条数，重试取 `llm.retry` 条数。`final=true` 只表示"该响应即最终答案"，不作为请求数口径 |
| `latency_ms` | 直接取 `runs.jsonl` 的 `latency_ms{llm,tool,summarizer,overhead}`；会话 = 逐 run 求和 |
| `duration_ms` | 会话 = 各 run `duration_ms` 之和（只作为"总墙钟时间"，不做 p50/p95） |
| `tokens` | `prompt` / `completion` 已排除 summarizer（`RunStats.agent.end` 拆分后的口径）；`summarizer` 单列 |
| `cache_hit_rate` | `Σcached / Σprompt`；`Σprompt == 0` → `null`；会话命中率为 0 且 prompt>0 时前端显示 `—` 并加"provider 未上报"的 title |
| `ttft_ms` | 会话 = 各 run `ttft_ms` 的**中位数**（非流式 run 无值，不参与） |
| 压缩次数 | `context.<strategy>` 事件数（排除 `.text` 后缀），`strategy ∈ {llm_summary, turn_fold, compact_observations}`，按 strategy 分列 |
| 摘要尝试 | `context.llm_summary.yield` + `.invalid` + `.error` 事件数（每次 = 一次被计费的 summarizer 调用，`agent/context/summary.py:481 / :450 / :427`） |
| 摘要失败 | `.invalid` + `.error` |
| summarizer tokens | `runs.jsonl` 的 `tokens.summarizer`（= agent.end 的 `summarizer_prompt_tokens + summarizer_completion_tokens`） |
| 时间窗口 | 按 run 的 `finished_at`（缺失用 `started_at`）过滤；会话参与比较的时间键 = `updated_at` |

### 2.5 时间线构造

span 来源与配对规则：

| 事件 | span | 取法 |
|---|---|---|
| `agent.start` / `agent.end`（`trace.span("agent")`，`agent/loop.py:79`） | run 外壳 = 时间线的行首尾 | `end = timestamp`、`start = timestamp - duration_ms` |
| `llm.end` | LLM 请求 | `end = timestamp`、`start = timestamp - duration_ms`；按 `iteration` 分组 |
| `tool.end` | 工具调用 | 同上；`label = tool`，`status` 取 `tool.end.status` |
| `context.<strategy>` | 压缩 / 摘要 | 同上 |
| `context.llm_summary.invalid` / `.error` | 失败标记（只进上下文事件表，不画 span） | — |

- **不需要配对**：每个 span 只用 `*.end` 事件的 `timestamp` 与 `duration_ms`，因此 `llm.start` / `tool.start`
  整行可以跳过——这一条是整个性能设计的关键（`llm.start` 携带完整请求 `messages` 副本，
  在实测会话里占 97.7% 字节，见 §6.1）。
- trace 有两种序列化（紧凑 `"event_type":"llm.end"` 与带空格 `"event_type": "llm.end"`），
  预筛只用 `"llm.end"` 这样的子串，不依赖冒号后的空格。

- 坐标：一律用**相对该 run 首事件的毫秒偏移**（`start_ms` / `end_ms` / `at_ms`），JSON 体积小、前端无需时区换算。
- 少于 1 ms 的 span 前端按 1 ms 渲染（最小可见宽度）。
- 上限（已确认）：每会话最多 **2000 个 span**、最多**解析** **50 MB** 字节；触顶即停止解析，
  `timeline.truncated = true`，前端在时间线标题旁显示"已截断"。
  注意 50 MB 算的是**解析字节**，被跳过的 `llm.start` / `llm.chunk` 不计入——否则一份 61.5 MB 的会话
  只因为请求副本大就被截断了（实际需解析的只有 ~1.3 MB）。

### 2.6 删除清单

| 类别 | 删除项 |
|---|---|
| 接口 | `overview`、`board-overview`、`benchmarks`、`tasks`、`tasks/{id}`、`runs/{id}`、`diagnose`、`diagnoses` |
| 后端代码 | `BoardEvent`、`TaskFacts`、`_expects_artifact`、`_refresh_events`、`board_overview`、`_board_payload`、`_board_trends`、`_fact_metrics`、`_top_offenders`、`_artifact_payload`、`_task_facts`、`_apply_events`、`tasks`、`_task_row`、`_task_metrics`、`task_detail`、`run_detail`、`_has_trace`、`_board_run`、`_trace_path`、`_digest`、`_build_digest`、`benchmarks`、`_load_records`、`DiagnosisPlan`、`diagnose`、`_existing_diagnosis`、`_diagnosis_bundle`、`_cohort_bundle`、`_case_card`、`_trace_evidence`、`_trace_event_ids`、`_run_evidence`、`_task_section`、`_aggregate_section`、`_fact`、`_fact_for_run`、`_decorate_diagnoses`、`_report_payload`、`diagnoses`、`run_metrics`、`_normalize_target`、`_target_key`、`_diagnosis_title`、`_environment`、`_human_feedback`、`_DayNames`、`_RunBucket`、`_bucket_into`、`_trend_row`、`_slice_row`、`_histogram`、`_bucket_of`、`_mean`、`_percentile`、`_first_text` |
| 前端组件 | `components/observation/` 下的 `BarList.tsx`、`StackedBars.tsx`、`Histogram.tsx`、`TrendChart.tsx`、`EvaluationFunnel.tsx`、`EvaluationKpis.tsx`、`TaskTable.tsx`、`TaskDetailDrawer.tsx`、`DiagnosisPanel.tsx`、`MarkdownAnswer.tsx`、`SuggestionList.tsx` |
| 前端类型 | `ObsOverview`、`ObsTrendRow`、`ObsSliceRow`、`ObsHistogramRow`、`BoardOverview`、`ObsTaskRow`、`ObsTaskPage`、`ObsTaskDetail`、`ObsTaskRun`、`ObsTimelineEvent`、`ObsEvidence`、`ObsDiagnosis*`（report / citation / verification / suggestion / target / start / row）、`ObsBenchmarks`、`ObsTab` |
| i18n | 现有 `eval*` 键 340 个，预计删除 ~290 个、新增 ~35 个（zh + en 两份同步） |
| 文档 | `docs/observation.md` 重写；`docs/webui.md`、`docs/webui-frontend.md`、`docs/harness-evaluation.md`、`docs/storage.md`、`README.md` 同步（见 §3.3） |

**诊断连带删除（runtime 侧，用户已确认）**：`diagnosis.py`、`evaluation-v1.yaml`、`internal` 机制、
会话诊断元数据、诊断路由与工具，全部清单与行数见 §3.1b；测试与文档见 §3.3。

**保留**：`run_records.ORIGINS` 中的 `"diagnosis"`（历史 `runs.jsonl` 有 2 条，删了会让过滤报 unknown origin）。

---

## 3. 文件级改动

### 3.1 后端

| 文件 | 动作 | 预计行数 |
|---|---|---|
| `webui/trace_spans.py` | **新增**：纯函数解析单份 trace → `spans / tools / summary_events / meta`；不依赖 store，可单测 | ~260 |
| `webui/observation.py` | **重写**：保留增量读 jsonl + 会话 join；新增 `sessions()` / `session_detail()`；删除 §2.6 列出的全部符号 | 2017 → ~620 |
| `webui/server.py` | 新增 2 个路由，删除 8 个（其中 `/diagnose`、`/diagnoses` 属于诊断，另见 §3.1b）；`DiagnoseRequest` 模型与其 import 一并删除 | 约 -80 |

### 3.1b 诊断连带删除（runtime 侧）

| 文件 | 动作 | 预计行数 |
|---|---|---|
| `src/agent_runtime/diagnosis.py` | **删除整文件** | -814 |
| `harnesses/observation-v1.yaml` | **删除整文件** | -30 |
| `src/agent_runtime/storage.py` | 删 `diagnosis_dir()` | 小 |
| `src/agent_runtime/harness/schema.py`、`harness/loader.py` | 删 `internal` 字段与 `list_harnesses(include_internal=)` 过滤 | 小 |
| `webui/turn_context.py` | 删 `EVALUATION_HARNESS_ID` / `diagnosis_tool_specs()` 分支与 import | 小 |
| `webui/server.py` | 删 `delete_bundle` import、`_diagnosis_model`、`_mark_diagnosis_report`、`DIAGNOSIS_ORIGINS` | 小 |
| `webui/sessions.py` | 删 `target` / `report_segment_id` / `bundle_hash` / `diagnosis_id` / `mark_report_segment` / `create(..., diagnosis_id=, bundle_hash=)` | 小 |

### 3.2 前端

| 文件 | 动作 | 预计行数 |
|---|---|---|
| `views/ObservationPage.tsx` | **重写**：筛选栏 + 会话表 + 右侧详情 | 748 → ~360 |
| `components/observation/SessionTable.tsx` | **新增**：排序/翻页/搜索 | ~200 |
| `components/observation/SessionDetail.tsx` | **新增**：汇总卡 + 三张表 + 时间线容器 | ~220 |
| `components/observation/RunTimeline.tsx` | **重写**：看板时间线 → 甘特条（纯 CSS 定位，不引第三方图表库） | 40 → ~160 |
| `components/observation/ToolTable.tsx` | **新增** | ~90 |
| `components/observation/SummaryTable.tsx` | **新增** | ~110 |
| `components/observation/Section.tsx` | 保留（通用卡片壳） | 不变 |
| `lib/useObservation.ts` | **重写**：两个 fetch + 筛选/分页/防抖状态 | 402 → ~200 |
| `lib/types.ts` | 删 eval 旧类型，加 `ObsSessionRow` / `ObsSessionDetail` / `ObsToolRow` / `ObsSummaryEvent` / `ObsSpan` | 758 → ~560 |
| `lib/observation.ts` | 删 `EVAL_TABS` 与切片/趋势格式化，保留数字/时间格式化 | 73 → ~50 |
| `lib/i18n.tsx` | 删 ~290 键、加 ~35 键 | 913 → ~660 |
| `app/styles/observation.css` | **重写** | 845 → ~320 |

### 3.3 测试与文档

| 文件 | 动作 |
|---|---|
| `tests/webui/test_observation.py`（775 行） | **重写**：会话聚合、排序/分页、筛选、命中率、空值、未知会话 404 |
| `tests/webui/test_trace_spans.py` | **新增**：span 配对、summary 事件分类、工具失败不双计、截断 |
| `tests/webui/test_board.py` | 不动（看板功能本身保留） |
| `tests/test_diagnosis.py` | **删除整文件** |
| `tests/webui/test_sessions.py` | 删 6 个诊断用例（见 §2.6） |
| `docs/observation.md`（418 行） | **重写**：只描述会话级口径与接口 |
| `docs/harness-evaluation.md`（784 行） | 删诊断章节；已废弃的页面/指标设计改为指向本文档 |
| `docs/storage.md` | 删 `diagnosis/` 目录说明与写入方 |
| `docs/webui.md` | 改接口表、"The observation page" 章节 |
| `docs/webui-frontend.md` | 改目录树 |
| `README.md` | 删诊断相关描述（`read_diagnosis` / `read_trace` / bundles） |

---

## 4. 实施步骤

每个 Phase 完成后停下等 review，确认后再进下一个。

**Phase 1 — 后端**
1. 删诊断（§3.1b + `tests/test_diagnosis.py` + `test_sessions.py` 的诊断用例）：
   `evaluation.py` 目前依赖 `diagnosis_mod`，先删掉才能在重写时不再背这个依赖。
2. 新增 `webui/trace_spans.py` + 单测（纯函数最好验证）。
3. 重写 `webui/observation.py`：删 §2.6 的后端符号，实现 `sessions()` / `session_detail()`。
4. `webui/server.py` 换路由。
5. 重写 `tests/webui/test_observation.py`。
6. 验收：
   - `uv run python -m pytest -q tests/webui tests/harness tests/test_storage.py tests/test_trace.py tests/test_import_graph.py`
   - 真实数据冒烟：对 `workspace/` 调 `sessions()` 与几个 `session_detail()`，打印行数、汇总值、耗时，
     并逐项核对 §1.3 的数字（84 会话 / 5504 工具调用 / 210 失败 / 94.7% 命中）。

**Phase 2 — 前端**
1. 重写页面与 5 个组件；删除 §2.6 的组件。
2. `lib/*` 与 i18n 清理，CSS 重写。
3. 验收：`cd webui/frontend && npm run typecheck && npm run build`；`grep` 确认无残留引用
   （`board-overview`、`ObsOverview`、`EVAL_TABS`、`DiagnosisPanel`）。

**Phase 3 — 收尾**
1. 文档六处更新（§3.3 列的 `docs/webui.md` / `webui-frontend.md` / `evaluation.md` / `harness-evaluation.md` / `storage.md` / `README.md`）。
2. 全量 `uv run python -m pytest -q`。
3. 死代码检查：`eval*` 键、`_digest`、`DiagnoseRequest` 等无残留；`npm run build` 后 `out/` 正常。

---

## 5. 测试计划

| 用例 | 断言 |
|---|---|
| 会话聚合 | 同一 `session_id` 的多个 run 合并成一行；tokens / 工具数 / 压缩数逐项求和 |
| 缓存命中 | `Σcached/Σprompt`；`prompt=0` → `null`；cached=0 且 prompt>0 → `0.0`（前端显示 `—`） |
| 工具表 | 只按 `tool.end` 计数；构造"同一次失败同时有 `tool.error`"的 trace，失败数仍为 1 |
| 工具耗时 | `exec_ms` 缺失时回退 `duration_ms`；`total_ms` 为该工具各次之和 |
| 摘要分类 | `context.llm_summary.yield` 计为一次成功尝试；`.invalid` 计失败；`context.turn_fold` 只计压缩不计摘要 |
| LLM 请求 | retry 场景下 `llm_requests` 只数 `status=success`，attempt 总数含失败/重试 |
| 时间线 | `llm.end` 的 `start = timestamp - duration_ms`；工具按 `tool_call_id` 配对；偏移相对 run 首事件 |
| 截断 | span > 2000 或解析字节 > 50 MB → `truncated=true`，其余字段仍完整 |
| 列表 | 空会话不出现；`range` 过滤用 `finished_at`；排序与分页稳定 |
| 接口 | 未知 `session_id` → 404；`page_size` 上限 200；非法 `sort` → 400 |

---

## 6. 风险与边界

1. **详情解析成本**：实测 sess-20261129-114040-ee0256（6 run / 61.5 MB / 923 个目标事件），
   跳过 `llm.start` 与 `llm.chunk` 后整段解析 **232 ms**；若对每一行都 `json.loads`（早期写法）则要 0.56 s。
   字节构成：`llm.start` 97.7%、`llm.end` 0.8%、`tool.end` 0.5%、`context.*` 0.1%；
   在流式 trace 上则是 `llm.start` / `llm.end` 各 ~25–44%、`llm.chunk` 11–33%。
   所以读取端必须"跳过 `llm.start`"（只是不解析它，仍会从磁盘刷过），2000 span / 50 MB 只是防呆上限。
2. **按会话聚合会掩盖单 run 的异常**：列表里看不出来，需要点进详情看 run 行与时间线。
   这是"按会话"这个决定的固有代价，不额外加列。
3. **`summarizer` token 与时间来自 run 级汇总**，没有逐次明细（摘要器的调用不写 `llm.start/end`，
   `agent/context/summary.py:210` 直接调 `model.chat`）。逐次可得的信息只有
   `context.llm_summary.{yield,invalid,error}` 里的 `attempt_*_tokens`，上下文事件表按此展示。
4. **诊断整体删除**（webui + runtime 两侧，清单见 §2.6）。
   `read_trace` / `search_trace` / `read_diagnosis` 工具一并消失 —— 它们正是现有唯一会读 trace
   原文 payload 的生产代码，删掉后 trace 里保留的内容只剩“给人看”。
5. **`webui/board.py`、`board_events.jsonl` 不动**：看板页面与它的事件流是独立功能，
   只是 evaluation 不再读它。
6. **旧 trace 缺 `usage` / `exec_ms`**：按决定不兼容；缺字段按 0 处理，不做"数据不可用"标注。

---

## 7. 明确不做

- 不做按天/按小时的趋势图，不做直方图、切片图。
- 不做按 task / 按看板状态的任何视图。
- 不做 Harbor 基准记录视图。
- 不做诊断入口（webui 侧）。
- 不做 trace 内容开关（保留 `llm.start.messages` / `llm.end.content`，`llm.chunk` 维持现有默认关）。
- 不做跨会话对比视图（模型/harness 对比只通过筛选 + 列表排序实现）。
- 不做历史数据迁移或回填。
