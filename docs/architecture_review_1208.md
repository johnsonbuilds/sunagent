# SunAgent 架构 Review 结论与演进计划

> 评审日期：2026-12-08 
> 评审人：Gemini 4 Hydrogen 
> 评审范围：`src/agent_runtime/`（核心运行时）、`webui/`（Web 控制台与任务看板）、`harnesses/`（基因组配置）、`tests/`（结构与依赖约束测试）  
> 说明：本次评审基于源码与架构静态审查完成（当前评审环境未运行 `pytest`）。

## 1. 总体架构结论

SunAgent 的核心引擎（`src/agent_runtime/`，约 1.2 万行）工程纪律严明，对 LLM 运行时的边界问题理解深刻，最大单文件控制在 540 行以内，具备生产级 Agent Runtime 的骨架。但在**容器内控制面密钥隔离**、**WebUI 层模块膨胀**以及**未来多场景演进所需的并发/中断原语**方面仍有明确改进空间。

| 评估维度 | 当前状态 | 核心评价 |
| :--- | :--- | :--- |
| **核心循环与协议边界** | 优秀 | 入口校验与 Wire Copy 修复分离，畸形工具调用不污染 `Conversation` |
| **故障分类与推理恢复** | 优秀 | `REPLAY / REFRESH / NUDGE` 分级清晰，针对思考模型退化有专门拦截 |
| **上下文与观测归档** | 优秀 | Spill-at-birth 结构性不变量 + 基于 `usage` 锚点的 Token 校准 |
| **可观测性与依赖约束** | 优秀 | `RunTrace` / `EventEmitter` 双流解耦，且有 `test_import_graph.py` 守护依赖方向 |
| **安全与隔离边界** | 已加固 | 子进程环境变量已脱敏（P0-1）；外部读取策略按决策保持现状（P0-2 跳过） |
| **WebUI 工程结构** | 已重构 | `workspace.py` / `board.py` / `server.py` 已拆分，HTTP 与编排逻辑解耦（P1 完成） |

## 2. 核心架构亮点（建议长期保持）

1. **不可信输出隔离与 Wire Copy 修复**
   - `agent/tool_dispatch.py`（`classify_tool_calls`、`validate_tool_call`）在工具调用进入历史前完成 Schema 校验，区分可自愈的参数错误与不可修复的 `ToolCallContractError`。
   - `providers/llm.py`（`_project_messages_for_wire`、`_repair_tool_call_pairing`）在不篡改真实历史的前提下，仅在请求副本上修复 `tool_calls` 与 `role: tool` 配对、剥离 `metadata` 并按策略处理 `reasoning_content` 与透传字段（如 `thought_signature`）。
2. **面向推理模型的故障恢复机制**
   - `agent/llm_recovery.py` 与 `agent/llm_stream.py` 拦截 `ReasoningBudgetExceeded` 与 `ReasoningTruncated`（`finish_reason == "length"` 且无正文/工具调用），在计费入账后通过占位符与引导语重写对话，避免主循环误判为空白最终答案。
3. **Spill-at-birth 归档与带锚点的预算校准**
   - `agent/observations.py` 保证 `archive_min_chars = context.head_chars`，任何后续可能被压缩截断的输出在生成时即落盘至 `.outputs/`，模型可通过 `read_output` 按页召回。
   - `agent/turn_history.py` 与 `agent/context/budget.py` 通过 `_usage_anchor` 将 Provider 返回的真实 `prompt_tokens` 与视图字符数绑定校准，无需本地 tokenizer 即可随轮次收敛估算精度。
4. **Harness 基因组化与依赖图测试**
   - `harness/schema.py` 将行为配置抽离为带 `genes_hash` 的不可变 YAML，`tests/test_import_graph.py` 在独立子进程中强制校验模块依赖方向（如 `trace` 与 `metrics` 互不导入）。

## 3. 达成一致的现状判断与取舍

结合当前实际使用场景（非本地开发模式部署于 Docker 容器内、主力模型以单轮单工具调用为主、Harness 与 Skills 绑定），双方对以下设计达成共识：

1. **Docker 容器已解决宿主机隔离，但需补齐“容器内密钥隔离”**
   - 容器化部署已阻断模型对宿主机系统的影响，无需额外引入复杂的嵌套容器 Executor；但 `LocalShellExecutor` 目前默认继承主进程环境变量且允许外部读取，仍存在容器内控制面凭证（如 `LLM_API_KEY`、WebUI 鉴权密码）泄露给子进程的风险。
2. **`VerificationGenome` 保持关闭，继续以 Prompt 约束为主**
   - 实践证明硬编码的后置校验门控在通用/探索性任务中过于僵化，通过 Harness 系统提示词定义完成标准与停顿确认时机，效果和灵活性明显优于代码层硬门控。
3. **工具并发与审批门控暂不作为近期阻塞项**
   - 当前主力模型单轮多只读工具并发较少、串行延迟感知不明显，且提示词已能较好引导模型在关键节点主动停下确认；待未来高频使用多工具并发模型或转向无人值守高危后台任务时，再下沉至 Runtime 实现。
4. **Skills 保持与 Harness 静态绑定**
   - 当前规模下通过 `harness.skills` 静态注入简洁可控，暂不引入动态发现机制。

## 4. 改进计划（按执行优先级排序）

> 执行状态（2026-12-08）：P0-1 已完成（`f95e99b`）；P1 已全部完成（`df8c865` / `3f55ccd` / `bcb7552`）；P0-2 按产品决策跳过。实施后全量测试通过（1101 passed, 2 skipped）。

### P0：容器内控制面与数据面低成本隔离（P0-1 ✅ 已完成；P0-2 ⏭️ 已跳过）

- **目标**：在不改变现有 `LocalShellExecutor` 架构的前提下，防止工具子进程读取运行时的控制面密钥与只读审计状态。
- **涉及模块**：`src/agent_runtime/execution/local.py`、容器部署配置（`.env` / Dockerfile）。
- **改造动作**：
  1. ✅ **已完成**（`f95e99b`）：在 `LocalShellExecutor._execute` 调用 `subprocess.run` 时显式构造清洗后的 `env` 字典，剔除敏感控制面环境变量（`LLM_API_KEY`、`AGENT_RUNTIME_WEBUI_AUTH_USER`、`AGENT_RUNTIME_WEBUI_AUTH_PASSWORD` 等），同时保留 `PATH` / `HOME` / `VIRTUAL_ENV` 等基础工具链。
  2. ⏭️ **已跳过**（产品决策）：在 Docker 生产部署配置中默认设置 `AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0`。当前保持读取范围现状，后续如需要再单独评估。

### P1：WebUI 层领域解耦与模块瘦身（✅ 已完成）

- **目标**：消除 `webui/workspace.py`（1,167 行）、`webui/board.py`（1,134 行）、`webui/server.py`（1,047 行）的巨石模块问题，使会话与看板编排能力可脱离 HTTP 层独立复用与测试。
- **涉及模块**：`webui/server.py`、`webui/board.py`、`webui/workspace.py`、`webui/executor.py`。
- **改造动作**：
  1. ✅ **已完成**（`bcb7552`）：**抽离编排服务层**：将 Session 生命周期控制、`_execute_turn`、SSE 事件总线封装及 `BoardExecutor` 调度协调逻辑从 `webui/server.py` 中抽离为独立服务模块 `webui/orchestrator.py`，`server.py` 仅保留 FastAPI 路由注册、参数校验（DTO）与鉴权中间件。`server.py` 1046 → 740 行，`orchestrator.py` 421 行。
  2. ✅ **已完成**（`df8c865`）：**拆分 `webui/workspace.py`**：将目录树浏览、文件内容读取与 Git 仓库/变更/Diff 解析拆分为独立模块 `file_browser.py`（362 行）与 `git_inspector.py`（850 行），`workspace.py` 收缩为 100 行门面。
  3. ✅ **已完成**（`3f55ccd`）：**拆解 `webui/board.py`**：分离看板任务数据模型/状态机流转规则（`board_model.py`，433 行）与 JSON 文件持久化存储逻辑（`board.py` 758 行）。
  4. ✅ **已完成**（收尾清理）：移除跨模块私有符号导入——`server.py` 仅依赖 `orchestrator` 公开接口（`AgentRunner`、`OrchestrationError`、`WebUIService`）；`board.py` / `board_model.py` 之间的复用符号改为公开命名并纳入 `__all__`。
- **兼容性验证**：路由集合（30 条）与 Pydantic DTO 逐字未变，`board.json` 数据版本与字段结构未变，前端未改动；WebUI 263 项测试与全量测试均通过。

### P2：按需演进的运行时增强（远期储备，触发条件驱动）

以下改进在当前阶段**暂不实施**，待对应业务信号出现时按需启动：

| 演进项 | 触发信号 | 落地方式 |
| :--- | :--- | :--- |
| **工具并发分级调度** | 切换至频繁单轮返回多个只读工具调用的模型，且 I/O 等待成为明显延迟瓶颈 | 在 `ToolSpec` 增加 `read_only: bool = False`，`ToolRunner.dispatch` 对连续只读调用使用 `asyncio.gather` 并发执行并按原序回填结果 |
| **HITL 原生审批门控** | 需要支持无人值守后台执行高危命令或多用户共享审批 | 在 `ToolRunner` 与 `TurnGuard` 间引入 `ApprovalPolicy` 钩子，挂起当前 Turn 并通过 `EventEmitter` 推送确认请求 |
| **Skills 按需动态加载** | 单个 Harness 挂载大量 Skills 导致系统提示词膨胀、挤压上下文或破坏前缀缓存 | System Prompt 仅注入轻量索引，新增内置 `load_skill` 只读工具按需加载正文 |
