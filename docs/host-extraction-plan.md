# SunAgent Host 拆分实现方案

> 状态：已完成（2026-12-10）；Phase 0 / 1 / 2 / 3 / 5 已实施并发布，Phase 4（quoting）按计划暂不执行。
> 范围：`sunagent` 仓库的 `webui/` 拆分；`sunagent-browser` 与未来领域 agent 的接入方式。
> 本文描述目标结构、迁移步骤与实施状态。

## 需求背景

SunAgent 的定位是**通用 agent runtime**，而不是一个通用 agent 产品。不同专业领域的 agent 有不同的业务形态和 UI 需求。当前正在做的两个领域 agent 是：

- **browser agent**：专注于网页操作、渠道推广和寻客；需要电脑原生桌面 UI，甚至悬浮常驻在桌面，而不是浏览器里的聊天页。
- **quoting agent（PCB 企业报价）**：报价要按企业自己的报价规则定制，典型流程是「客户邮件询价 → agent 结合客户需求和企业业务规则生成报价 → 人工审批 → 自动回复」。企业有大量文档需要维护进向量数据库，agent 通过 RAG 检索这些文档，并拥有自己的 tool / harness / skill。因此它需要的是报价工作台（文档维护 + 询价/报价/审批/回复），而不是通用的会话/看板界面。

未来还会有更多领域 agent，每个都有自己的页面、面板和工作流。

但当前 `webui/` 是一个**具体的 Web 控制台产品**（聊天 + 看板 + 文件 + 观测 + 设置），和 runtime 一起打包、一起发布。这带来三个问题：

1. **领域 agent 无法拥有自己的 UI**：它们要么复用这个 Web 控制台，要么 fork 整个 `webui/`。
2. **runtime 仓库混入了产品代码**：看板、文件页、Next.js 前端不是引擎的一部分，却和引擎一起维护、一起发版。
3. **UI 技术被锁死**：`webui/` 假设 UI 是浏览器 + HTTP/SSE，原生桌面 UI 无法复用它的后端。

因此需要把 `webui/` 拆成「通用 host + 领域 App」两层：

- **host 留在 `sunagent` 仓库**，作为通用后端，随 runtime 一起被领域 agent 共享；
- **前端跟领域 agent 走**，每个领域 agent 自己决定 UI 技术；
- **`sunagent-plugin-template`** 作为新领域 agent 的脚手架，`sunagent-browser` 是第一个实现。

约束：

- 不改变 `agent_runtime` 引擎行为。
- 领域 agent 只依赖 `sunagent[host]`，不维护第二个后端项目。
- 迁移过程行为不变，每一步可独立验证、独立发布。

## 0. 结论摘要

把 `webui/` 拆成两层，**host 留在 `sunagent` 仓库，前端跟领域 agent 走**：

```
领域 App（可变）        console(web) · browser desktop(native) · quoting(web)
        │  Host API（稳定契约：命令 + 事件 + 会话记录）
通用 Agent Host（新）   src/sunagent_host/  sessions · turns · event bus · observation · inspect
        │  Python API（run_turn / AgentEvent / HarnessSpec / storage …）
Agent Runtime（不变）   src/agent_runtime/  loop · context · tools · execution · harness · trace
```

- **runtime 固定**：引擎、事件、harness、tools、trace、metrics、storage、plugins 不动。
- **host 通用**：会话、回合、事件总线、鉴权、观测、工作区检查；与 UI 技术无关。
- **领域 App 可变**：UI 技术（web / native）、页面、面板、领域工作流（看板、报价工作台）。
- **host 不属于 `agent_runtime`**：它是 runtime 之上的组合层，放在 `src/sunagent_host/`，与 `src/agent_runtime/` 平级。
- **一个 wheel + 可选 extra**：`pip install sunagent` 只有引擎；`pip install sunagent[host]` 才装 FastAPI/uvicorn。
- **前端不进 runtime**：`webui/frontend/` 迁到领域 agent；`sunagent-plugin-template` 作为新领域 agent 的脚手架，`sunagent-browser` 是第一个实现。

## 实施状态

| 阶段 | 内容 | 状态 | 落地位置 |
|---|---|---|---|
| Phase 0 | 冻结契约、`docs/host-contract.md`、契约与依赖方向测试 | ✅ 已完成 | `sunagent` `addbc03` |
| Phase 1 | 抽出 `src/sunagent_host/`，拆分 `runner` / `turns` / `http` | ✅ 已完成 | `sunagent` `addbc03` |
| Phase 2 | board/executor/frontend 迁出，删除 `webui/`，更新打包 | ✅ 已完成 | `sunagent` `addbc03` |
| Phase 3 | 新建 `sunagent-plugin-template`，重构 `sunagent-browser` | ✅ 已完成 | `sunagent-plugin-template` `978d1ed`、`0837290`；`sunagent-browser` `547194b` |
| Phase 4 | 第二个领域 App（quoting / PCB 报价） | ⏸ 暂不执行 | — |
| Phase 5 | 文档与下游收尾 | ✅ 已完成 | `sunagent` `addbc03`；`sunagent-browser` `547194b` |

当前结果：

- `sunagent` 只包含 `agent_runtime` + `sunagent_host`，`webui/` 已删除，wheel 不再打包产品 UI。
- `sunagent-browser` 组合 host + board + 领域路由 + Next.js console，`sunagent-browser-console` 与 `./run.sh start` 可用。
- `sunagent-plugin-template` 已是可直接运行的领域 App 样例：`./run.sh start` 会构建并托管当前完整 console UI，复制后只需替换 tool / harness / skill、领域路由和前端页面。

## 1. 目标与非目标

### 1.1 目标

1. `sunagent` 仓库不再包含具体产品 UI（看板、文件页、Next.js 前端）。
2. 领域 agent 只依赖 `sunagent[host]`，就能拿到引擎 + 通用 host。
3. 领域 agent 自己决定 UI 技术：Web、原生桌面、悬浮常驻、报价工作台。
4. host 的 API、事件、会话记录成为**版本化契约**，领域 agent 可以独立演进。
5. 迁移过程行为不变，每一步都可独立验证、独立发布。

### 1.2 非目标

- 不改 `agent_runtime` 引擎行为。
- 不做多租户、权限模型、插件市场。
- 不把 Node/Next.js 运行时塞进 host。
- 不把 host 绑死在 HTTP/SSE 上（HTTP 只是第一种 transport binding）。
- 不在只有一个 Web UI 时强行拆前端组件库。

## 2. 现状诊断（代码事实）

| 观察 | 证据 | 含义 |
|---|---|---|
| runtime 不依赖 webui | `grep -rn "import webui\|from webui" src/` 无结果 | 单向依赖已干净，拆分不动引擎 |
| webui 对 runtime 的依赖明确 | `webui/*.py` 只 import `run_turn`、`Conversation`、`HarnessSpec`、`ModelCatalog`、`RuntimeConfig`、`storage`、`WebUIChannel`、`EventEmitter`、`afinalize_run`、`RunMetrics` 等约 20 个符号 | 缝已存在，只是没被显式定义 |
| host 与产品耦合 | `webui/orchestrator.py` 的 `WebUIService` 同时持有 `sessions`、`board`，并创建 `BoardExecutor` | 看板不是 host 职责，却被塞进 host |
| 路由没有 feature 边界 | `webui/server.py` 一个 `create_app` 注册 30 条路由（sessions/board/observation/workspace/system/frontend） | 领域 App 无法只取自己需要的路由 |
| 前端已有扩展点 | `lib/routes.ts` + `lib/views.tsx` 是纯数据路由表 + view 注册表 | 拆前端时不用重写路由机制 |
| runtime 发行物包含具体 UI | `pyproject.toml` 的 `packages = ["src/agent_runtime", "webui"]`，并暴露 `webui` console script | 这正是要剥离的 |
| 下游已耦合 | `sunagent-browser` 依赖 `sunagent`，README 用 runtime 的 `uv run webui` 启动 | 拆分要同步改它的依赖和 `run.sh` |
| 打包测试会红 | `tests/test_packaging.py::test_the_webui_package_is_packaged` 断言 `webui/server.py` 在 wheel 里 | 拆分后要改成「runtime wheel 不含 webui」 |

`webui/` 当前 15 个 Python 文件、约 5,700 行，混合了四类东西：

| 类别 | 文件 | 归属 |
|---|---|---|
| 通用 host 核心 | `sessions.py`、`orchestrator.py`、`turn_context.py`、`auth.py`、`observation.py`、`trace_spans.py` | `sunagent_host` |
| 通用但可选的检查器 | `workspace.py`、`file_browser.py`、`git_inspector.py` | `sunagent_host/inspect/` |
| 产品工作流 | `board.py`、`board_model.py`、`executor.py` | 领域 agent / 参考 console |
| 参考产品 UI | `frontend/`、`run.sh`、`model.json.example` | 领域 agent |

## 3. 目标架构

### 3.1 分层

| 层 | 职责 | 可变性 |
|---|---|---|
| `agent_runtime` | 引擎、事件、harness、tools、execution、trace、metrics、storage、plugins | 固定 |
| `sunagent_host` | 会话、回合、事件总线、鉴权、观测、工作区检查、HTTP binding | 通用 |
| 领域 App | UI 技术、页面、面板、领域工作流、组合根 | 可变 |

### 3.2 目录布局

```
sunagent/
  src/
    agent_runtime/              # 引擎（不变）
      agent/ context/ tools/ execution/ harness/ providers/
      channels/ events.py trace.py metrics.py storage.py plugins.py ...
    sunagent_host/              # 通用 host（新）
      __init__.py
      contract.py               # frame 词汇 + session 记录 + CONTRACT_VERSION
      sessions.py               # Session, SessionStore, FrameBus
      runner.py                 # AgentRunner, OrchestrationError
      turns.py                  # TurnService, TurnOutcome
      turn_context.py           # TurnSnapshot, resolve_turn
      observation.py            # ObservationStore
      trace_spans.py            # trace 读取
      inspect/                  # 可选：工作区检查
        workspace.py
        file_browser.py
        git_inspector.py
      http/                     # FastAPI binding（需要 [host] extra）
        app.py                  # create_app(turns, routers=..., lifespan=..., auth=..., cors_origins=...)
        auth.py                 # BasicAuth / BearerToken / None
        api/
          sessions.py
          observation.py
          workspace.py
          system.py             # health, config, version
      __main__.py               # sunagent-host launcher
  tests/
    agent/ channels/ tools/ ... # 引擎测试
    host/                       # host 测试（原 tests/webui 的通用部分）
  pyproject.toml
```

### 3.3 依赖方向

```
sunagent_host  ──imports──▶  agent_runtime
agent_runtime  ──✗ 不 import──▶  sunagent_host
```

用 `tests/test_import_graph.py` 守住：

- `import agent_runtime` 后，`sys.modules` 里没有 `sunagent_host`。
- `agent_runtime` 源码里不出现 `sunagent_host`。
- `sunagent_host` 可以 import `agent_runtime`。

## 4. 契约

拆分前先冻结契约，这是所有搬迁的安全网。

### 4.1 命令（Host API）

| Method | Path | 归属 | 说明 |
|---|---|---|---|
| `GET` | `/api/version` | host | `{contract: 1, runtime: "3.6.1"}`（示例；实际以 `pyproject.toml` 为准） |
| `GET` | `/api/health` | host | `{ok, sessions}`；看板状态走 `/api/board`，不在此返回 `tasks`/`executor` |
| `GET` | `/api/config` | host | 默认 model/harness、catalog、enabled tools |
| `GET` | `/api/sessions` | host | 会话列表 |
| `POST` | `/api/sessions` | host | 创建会话 |
| `GET` | `/api/sessions/{id}` | host | 会话详情 |
| `PATCH` | `/api/sessions/{id}` | host | 改名 / 换 model / pin |
| `DELETE` | `/api/sessions/{id}` | host | 删除会话；触发 `on_session_deleting` / `on_session_deleted` 钩子 |
| `POST` | `/api/sessions/{id}/messages` | host | 发消息，启动 turn |
| `POST` | `/api/sessions/{id}/cancel` | host | 取消 turn |
| `POST` | `/api/sessions/{id}/branch` | host | 从某条回答分叉 |
| `GET` | `/api/sessions/{id}/events` | host | SSE frame 流（`Last-Event-ID` 可续传） |
| `GET` | `/api/observation/sessions` | host（可选） | run 记录查询 |
| `GET` | `/api/observation/sessions/{id}` | host（可选） | 单会话详情 |
| `POST` | `/api/observation/refresh` | host（可选） | 重建索引 |
| `GET` | `/api/workspace/tree` | host（可选） | 目录树 |
| `GET` | `/api/workspace/file` | host（可选） | 文件预览 |
| `GET` | `/api/workspace/repos` | host（可选） | 仓库发现 |
| `GET` | `/api/workspace/changes` | host（可选） | git status |
| `GET` | `/api/workspace/diff` | host（可选） | 单文件 diff |
| `GET` | `/api/board` | 领域 App | 看板快照 |
| `PATCH` | `/api/board/executor` | 领域 App | 暂停/恢复执行 |
| `POST` | `/api/board/tasks` | 领域 App | 创建任务 |
| `GET/PATCH/DELETE` | `/api/board/tasks/{id}` | 领域 App | 任务详情/编辑/删除 |
| `POST` | `/api/board/tasks/{id}/comments` | 领域 App | 评论并重新排队 |
| `POST` | `/api/board/tasks/{id}/session` | 领域 App | 创建/复用任务会话 |
| `POST` | `/api/system/restart` | 领域 App | 重启部署（`./run.sh restart`） |
| `GET` | `/` 与静态资源 | 领域 App | 前端托管 |

### 4.2 事件（frame 词汇）

| Frame | Payload | 含义 |
|---|---|---|
| `run.started` | `run_id`, `message` | 回合开始 |
| `delta` | `id`, `channel`, `text` | 流式文本；`channel` 为 `assistant` / `reasoning` |
| `tool.started` | `id`, `call_id`, `tool`, `summary`, `arguments` | 工具调用开始 |
| `tool.completed` | `id`, `call_id`, `tool`, `status`, `duration`, `output`, `exit_code` | 工具返回 |
| `tool.failed` | `id`, `call_id`, `tool`, `status`, `error` | 工具异常 |
| `segment` | `segment` | 已完成的 transcript block（可持久化形态） |
| `run.completed` | `answer`, `iterations` | 回合完成 |
| `run.error` | `stage`, `error` | 回合失败 |

每个 block 带 `id`，客户端按 `id` upsert；`segment` 是权威形态。frame 词汇由 `agent_runtime.channels.webui.WebUIChannel` 产生，**留在 runtime**（它是 channel，不是 host）。

### 4.3 会话记录

```json
{
  "id": "s-...",
  "title": "...",
  "created_at": 0.0,
  "updated_at": 0.0,
  "segments": [],
  "messages": [],
  "model": "main",
  "harness": "general-v3",
  "origin": "webui",
  "pinned": false,
  "summary": null,
  "summary_boundary": null
}
```

这是 host 的持久化契约。领域 App 不需要理解 `Conversation` 内部结构。

`origin` 表示「启动该会话回合的 surface / 领域 App」，不是 transport。当前 `agent_runtime.run_records.ORIGINS` 只有 `("cli", "webui", "diagnosis", "improvement")`，且 `webui/observation.py:255` 用 `wanted - set(ORIGINS)` 做闭集校验、前端 `webui/frontend/lib/observation.ts:53` 也写死了 `OBS_ORIGINS = ["webui", "cli"]`。

**不要把领域 App 的 origin 写进 `agent_runtime`**：那会让每新增一个领域 App 都要回头改引擎仓库，违背「领域 App 独立演进」。正确做法是：

- `agent_runtime.run_records.ORIGINS` 保持不动（只作为内置/历史枚举）。
- `sunagent_host/observation.py` 放开 origin 过滤：接受任意合法的非空字符串标识，或由领域 App 在初始化 `ObservationStore` 时传入 `allowed_origins`。
- 领域 App 通过 `SessionStore(default_origin=...)` 设置自己的 origin（如 `browser`、`quoting`），观测页按它筛选，不需要改 `agent_runtime`。
- 前端 `OBS_ORIGINS` 改为从 `/api/observation/sessions` 的响应里派生（或由 host 返回 `origins` 列表），不再写死。

### 4.4 版本

- `sunagent_host/contract.py` 定义 `CONTRACT_VERSION = 1`。
- `GET /api/version` 返回 `{contract, runtime}`。
- 破坏性改动必须 bump `CONTRACT_VERSION`，并让领域 App 能检测到。
- `tests/host/test_contract.py` 断言 frame 词汇、session 记录字段、`/api/version` 的 `contract` 值。

## 5. 文件级拆分清单

> 状态：本节的 host 迁入（§5.1）、领域 App 迁出（§5.2）、runtime 保留项（§5.3）和测试迁移（§5.5）均已完成。

### 5.1 迁入 `src/sunagent_host/`

| 当前文件 | 去向 | 说明 |
|---|---|---|
| `webui/sessions.py` | `sunagent_host/sessions.py` | 通用会话存储 + FrameBus |
| `webui/turn_context.py` | `sunagent_host/turn_context.py` | 通用回合快照 |
| `webui/auth.py` | `sunagent_host/http/auth.py` | 可选 transport binding |
| `webui/observation.py` | `sunagent_host/observation.py` | 通用可观测性 |
| `webui/trace_spans.py` | `sunagent_host/trace_spans.py` | 通用 trace 读取 |
| `webui/workspace.py` | `sunagent_host/inspect/workspace.py` | 通用但可选 |
| `webui/file_browser.py` | `sunagent_host/inspect/file_browser.py` | 同上 |
| `webui/git_inspector.py` | `sunagent_host/inspect/git_inspector.py` | 同上 |
| `webui/orchestrator.py` | 拆成 `sunagent_host/runner.py`（`AgentRunner`、`OrchestrationError`）+ `sunagent_host/turns.py`（`TurnService`、`TurnOutcome`）+ 领域 App 的 `board_service.py` | 见 §6.1 |
| `webui/server.py` | 拆成 `sunagent_host/http/app.py` + `sunagent_host/http/api/*` | 见 §6.2 |
| `webui/__main__.py` | `sunagent_host/__main__.py` | 通用 launcher |
| `webui/__init__.py` | `sunagent_host/__init__.py` | 包初始化 |

### 5.2 迁出到领域 App

| 当前文件 | 去向 | 说明 |
|---|---|---|
| `webui/board.py` | 领域 App（`sunagent-browser`） | 看板存储 |
| `webui/board_model.py` | 领域 App | 看板模型 |
| `webui/executor.py` | 领域 App | 串行任务执行器 |
| `webui/frontend/` | 领域 App | Next.js 前端 |
| `run.sh` | 领域 App | 启动脚本 |
| `model.json.example` | 领域 App | 模型目录模板（`model.json` 是本地运行时配置，不提交） |
| `webui/server.py` 的静态托管 | 领域 App | 前端托管 |

### 5.3 留在 runtime

| 文件 | 理由 |
|---|---|
| `src/agent_runtime/channels/webui.py` | 它是 channel（事件→frame），通用，host 依赖它 |
| `src/agent_runtime/channels/cli.py` | CLI channel |
| 其余 `agent_runtime/*` | 引擎 |

### 5.4 路由归属

| 路由组 | 归属 |
|---|---|
| `/api/version`、`/api/health`、`/api/config` | host |
| `/api/sessions*` | host |
| `/api/observation*` | host（可选 router） |
| `/api/workspace*` | host（可选 router） |
| `/api/board*` | 领域 App |
| `/api/system/restart` | 领域 App |
| `/`、`/_next`、静态 catch-all | 领域 App |

### 5.5 测试迁移

| 当前测试 | 去向 |
|---|---|
| `tests/webui/test_auth.py` | `tests/host/test_auth.py` |
| `tests/webui/test_branch.py` | `tests/host/test_branch.py` |
| `tests/webui/test_env_isolation.py` | `tests/host/test_env_isolation.py` |
| `tests/webui/test_main_harness.py` | `tests/host/test_main_harness.py` |
| `tests/webui/test_observation.py` | `tests/host/test_observation.py` |
| `tests/webui/test_plugin_harness.py` | `tests/host/test_plugin_harness.py` |
| `tests/webui/test_sessions.py` | `tests/host/test_sessions.py` |
| `tests/webui/test_trace_spans.py` | `tests/host/test_trace_spans.py` |
| `tests/webui/test_turn_context.py` | `tests/host/test_turn_context.py` |
| `tests/webui/test_workspace.py` | `tests/host/test_workspace.py` |
| `tests/webui/test_board.py` | 领域 App |
| `tests/webui/test_executor.py` | 领域 App |
| `tests/channels/test_webui.py` | 留在 runtime |

其中 `test_branch.py`、`test_env_isolation.py`、`test_observation.py`、`test_plugin_harness.py`、`test_sessions.py`、`test_workspace.py` 目前都 import `webui.board.BoardStore` 来构造 `server.create_app(store, board)`。Phase 1 迁移时不只是改 import 路径，还要把这些夹具改成 `host_create_app(turns, ...)`（不带 board），并在领域 App 侧补一条带 `BoardService` 的端到端测试。

## 6. 关键重构

### 6.1 `WebUIService` → `TurnService` + `BoardService`

当前 `WebUIService` 同时持有 `sessions`、`board`、`executor`，是 host 与产品耦合的根源。拆成两个类：

**`sunagent_host/runner.py`**

```python
class AgentRunner:
    """默认 model/harness/catalog/plugins；/api/config 与校验都读它。"""
    ...

class OrchestrationError(Exception):
    """回合无法启动；status 是预期的 HTTP 码。"""
    ...
```

**`sunagent_host/turns.py`**

```python
class TurnService:
    """会话 + 回合 + 事件 + metrics；不知道 board 的存在。"""

    def __init__(self, sessions, *, runner=None, plugins=None,
                 run_turn_fn=None, record_metrics_fn=None): ...

    def start_chat_turn(self, session, message) -> str: ...
    async def run_turn(self, session, message, *, run_id=None,
                       task_id=None, run_index=None) -> TurnOutcome: ...
    async def cancel_session_turn(self, session) -> None: ...
    def on_turn_finished(self, callback) -> None: ...      # 领域 App 注册 executor.wake
    def on_session_deleting(self, callback) -> None: ...   # 领域 App 注册 executor.cancel_session
    def on_session_deleted(self, callback) -> None: ...    # 领域 App 注册 board.unlink_session
    def shutdown(self) -> None: ...
```

- `AgentRunner`、`OrchestrationError` 从 `webui/orchestrator.py` 移到 `sunagent_host/runner.py`；`TurnService` 持有 `self.runner`，`/api/config` 和 model/harness 校验都通过它。
- `TurnOutcome` 从 `webui/executor.py` 移到 `sunagent_host/turns.py`。
- `RunRequest` 留在领域 App（它是看板概念）。
- `start_chat_turn` 不再直接调用 `self.executor.wake()`；改为在 turn 结束时触发 `on_turn_finished` 回调。
- `DELETE /api/sessions/{id}` 不再直接调用 `executor.cancel_session` / `board.unlink_session`；改为在删除前触发 `on_session_deleting`、删除后触发 `on_session_deleted`。
- `SessionStore` 增加 `default_origin` 参数（默认 `"webui"`），领域 App 用它设置自己的 `origin`；`ObservationStore` 增加 `allowed_origins`（默认 `None` = 接受任意非空字符串），不依赖 `agent_runtime.run_records.ORIGINS` 的闭集。

**领域 App 的 `board_service.py`**

```python
class BoardService:
    """看板 + 串行执行器；通过 TurnService 跑回合。"""

    def __init__(self, board, sessions, turns, *, enable_executor=True): ...
    def start(self) -> None: ...
    async def stop(self) -> None: ...
    def snapshot(self) -> dict: ...
    def ensure_session(self, task_id) -> tuple[str, bool]: ...
    async def run_board_task(self, session, message, run: RunRequest) -> TurnOutcome: ...
```

- `run_board_task` 调用 `turns.run_turn(session, message, run_id=..., task_id=..., run_index=...)`。
- `_recover`（`board.reconcile` / `board.recover_interrupted`）移到 `BoardService`。
- `start_executor` / `stop_executor` 移到 `BoardService`。
- `BoardService` 提供 `cancel_session(session_id)` / `unlink_session(session_id)`，由领域 App 注册到 `TurnService` 的删除钩子。

### 6.2 `server.py` → `http/app.py` + `api/*`

当前 `create_app` 注册全部 30 条路由。拆成：

```
sunagent_host/http/app.py          create_app(turns, *, routers=(), lifespan=None,
                                              auth=None, cors_origins=(),
                                              health_contributor=None)
sunagent_host/http/api/sessions.py APIRouter：/api/sessions*
sunagent_host/http/api/observation.py APIRouter：/api/observation*
sunagent_host/http/api/workspace.py   APIRouter：/api/workspace*
sunagent_host/http/api/system.py      APIRouter：/api/version, /api/health, /api/config
```

- `auth` 是策略对象，不是布尔：`None`（无鉴权）、`BasicAuth(...)`、`BearerToken(...)`。Basic 适合浏览器；Bearer 适合 native sidecar / 非浏览器壳。`BasicAuth.from_env()` 是现有 `credentials_from_env()` 的薄包装。
- `cors_origins` 预留给 Tauri/Electron（`tauri://localhost`、本地开发端口）等独立 origin。
- `health_contributor` 让领域 App 往 `/api/health` 追加字段；host 自身只返回 `{ok, sessions}`，不返回 `tasks`/`executor`。前端 `useRestart.ts` 只看 HTTP 200，字段变化不影响它。
- `/api/config` 与 model/harness 校验读 `turns.runner`，不额外传 `runner`。

领域 App 的 `app.py`：

```python
def create_app(...):
    sessions = SessionStore(default_origin="browser"); sessions.load()
    turns = TurnService(sessions, ...)
    board = BoardStore(); board.load()
    board_service = BoardService(board, sessions, turns, ...)
    turns.on_turn_finished(board_service.executor.wake)
    turns.on_session_deleting(board_service.cancel_session)
    turns.on_session_deleted(board_service.unlink_session)

    app = host_create_app(
        turns,
        routers=[board_router, restart_router],
        lifespan=console_lifespan(board_service, turns),
        auth=BasicAuth.from_env(),
        health_contributor=lambda: {"tasks": len(board.list_all()),
                                    "executor": board_service.executor.status()},
    )
    mount_frontend(app, FRONTEND_ROOT)
    return app
```

`create_app` 的 `routers` 参数是唯一的扩展点；不引入 feature registry 之类的抽象。

### 6.3 生命周期与退出处理

当前 `server.py` 的 `_install_exit_handlers` / `shutdown_active_sessions` 直接调用 `app.state.executor.request_stop()`。拆分后：

- host 的 `create_app` 安装信号处理，调用 `turns.shutdown()` 和注册的 `shutdown_callbacks`。
- 领域 App 在 lifespan 里注册 `board_service.executor.request_stop`。
- 顺序：先停 board executor（取消当前任务、把 `doing` 放回 `todo`），再 `turns.shutdown()`（取消运行中的 turn、关闭 session bus）。
- 会话删除：`DELETE /api/sessions/{id}` 先触发 `on_session_deleting`（领域 App 取消关联任务），再删除会话，最后触发 `on_session_deleted`（领域 App 解绑 `session_id`）。host 不直接 import `BoardExecutor` / `BoardStore`。

### 6.4 静态前端托管

- `FRONTEND_ROOT`、`_BUILD_HINT`、`/_next` mount、catch-all 从 `server.py` 移到领域 App。
- host 不假设自己托管前端；原生桌面 App 不需要静态托管。
- 领域 App 的 `app.py` 在 `host_create_app(...)` 之后调用 `mount_frontend(app, root)`；`create_app` 不再接收 `frontend_root`。

## 7. 打包与依赖

### 7.1 `pyproject.toml` 改动

```toml
[project.optional-dependencies]
host = ["fastapi>=0.115", "uvicorn>=0.30"]

[project.scripts]
agent = "agent_runtime.cli:main"
sunagent-host = "sunagent_host.__main__:main"

[tool.hatch.build.targets.wheel]
packages = ["src/agent_runtime", "src/sunagent_host"]
```

删除（Phase 2 已完成）：

- [x] `packages` 里的 `webui`
- [x] `[project.scripts]` 里的 `webui`
- [x] `[tool.hatch.build]` 里 `webui/frontend` 的 exclude（前端已不在本仓库）

保留：

- `harnesses` 的 `force-include`（引擎需要）

### 7.2 可选 extra

- `pip install sunagent`：只有引擎，轻量。
- `pip install sunagent[host]`：引擎 + host 的 HTTP binding。
- `sunagent_host` 的纯 Python 核心（sessions/turns/event bus/observation/inspect）不依赖 FastAPI；只有 `sunagent_host/http/` 需要 extra。
- 原生桌面 App 可以在进程内直接用纯 Python host，不装 FastAPI。

### 7.3 入口脚本

- `agent`：不变。
- `sunagent-host`：通用 launcher，支持 `--port 0`（打印实际端口）、`--token <token>`（Bearer 鉴权）、`--cors-origin <origin>`（可重复）。host 不托管前端，因此没有 `--no-frontend`。
- `--token` 对应 `sunagent_host/http/auth.py` 的 `BearerToken` 中间件：校验 `Authorization: Bearer <token>`，失败返回 401；token 只从 CLI/环境读取，不落盘。
- 领域 App 提供自己的 `run.sh` / 入口，调用自己的 `app.py`。

## 8. 领域 agent 模板

### 8.1 `sunagent-plugin-template` 结构

> 状态：✅ 已完成。模板已包含完整 console UI 与 sample board，`./run.sh start` 可直接使用。

```
sunagent-plugin-template/
  pyproject.toml            # 依赖 sunagent[host] + 插件 entry point
  src/sunagent_plugin_template/
    plugin.py               # tools / harness_dirs / skills_dirs（通用示例）
    app.py                  # composition root：host + domain router + board + frontend
    harnesses/              # template-v1 示例 harness
    skills/                 # example 示例 skill
    board.py                # sample：看板存储
    board_model.py          # sample：看板模型
    board_service.py        # sample：看板工作流
    executor.py             # sample：串行任务执行器
    console/
      frontend.py           # 托管 frontend/out
      routers.py            # sample：/api/board*、/api/system/restart
  frontend/                 # 当前完整 console UI（Next.js 静态导出）
  run.sh                    # uv sync + 构建前端 + 启动自己的 app
  tests/
  README.md                 # 复制后要改哪些地方
```

关键点：

- **host 是依赖，不是复制品**。模板里不出现 `sessions.py` / `turns.py`。
- **前端是模板的一部分**，领域 agent 可以整个替换。
- **`app.py` 是唯一的组合根**：决定挂哪些 host 路由、加哪些领域路由、用哪个前端。
- 模板是 copy-paste 脚手架，不是可升级的库；共享部分必须走依赖。

### 8.2 `sunagent-browser` 重构

> 状态：✅ 已完成（`sunagent-browser` `547194b`）。

- 领域：网页操作、渠道推广、寻客；领域路由按需（浏览器会话、线索/推广记录）。
- 依赖从 `sunagent` 改为 `sunagent[host]`。
- 新增 `app.py`：组合 host + browser 领域路由 + 自己的前端。
- `run.sh` 改为启动自己的 app，不再调用 runtime 的 `uv run webui`。
- 前端二选一：
  - 保留现有 Next.js console（作为参考实现）；
  - 换成原生桌面 UI（Tauri/Electron + host sidecar）。
- 作为第一个实现，验证「复制模板 → 改领域代码 → 跑起来」这条路径。

### 8.3 quoting agent 预留（PCB 企业报价）

> 状态：⏸ 未执行，Phase 4 暂不启动。

- 依赖 `sunagent[host]`。
- 领域插件：报价规则、文档入库（向量库）、RAG 检索、邮件收发等工具 + 存储（`state/plugins/quoting/` 或 `workspace/`）。
- 领域路由：`/api/kb/*`（文档维护/入库）、`/api/quote/*`（询价 → 报价 → 审批 → 回复）。
- 前端：报价工作台（文档维护 + 询价/报价/审批/回复），复用 host 的会话/回合 API。
- 作为第二个实现，验证 host 契约和模板是否够用。

## 9. 迁移阶段

每一步都可独立发布、独立验证。Phase 0 / 1 / 2 / 3 / 5 已完成；Phase 4（quoting）按计划暂不执行。

### Phase 0：冻结契约（不改行为）

- [x] 新增 `src/sunagent_host/contract.py`（`CONTRACT_VERSION`、frame 常量、session 记录说明）。
- [x] 新增 `docs/host-contract.md`（API + frame + session 记录）。
- [x] 新增 `tests/host/test_contract.py`。
- [x] 在 `tests/test_import_graph.py` 加 host/runtime 依赖方向测试。
- [x] **不改 `agent_runtime.run_records.ORIGINS`**；origin 的开放过滤放到 Phase 1 的 `sunagent_host/observation.py`（见 §4.3）。
- [x] 验证：现有测试全绿。

### Phase 1：抽出 `src/sunagent_host/`（host 核心）

- [x] 新建 `src/sunagent_host/`，迁入 `sessions.py`、`runner.py`、`turns.py`、`turn_context.py`、`observation.py`、`trace_spans.py`、`inspect/*`、`http/auth.py`。
- [x] 拆 `orchestrator.py` 为 `runner.py` + `turns.py`（host）+ `board_service.py`（领域 App）。
- [x] 拆 `server.py` 为 `http/app.py` + `http/api/*`。
- [x] 立即把 `webui/` 改为薄包装（Phase 2 已直接删除）。
- [x] 更新 `tests/webui` 的 import 路径，按 §5.5 迁移；把依赖 `webui.board.BoardStore` 的夹具改成 `host_create_app(turns, ...)`，并在领域 App 侧补带 `BoardService` 的端到端测试。
- [x] 验证：`tests/host` 全绿；board/executor 测试随领域 App 迁移。

### Phase 2：移出 board/executor/frontend，并删除 `webui/`

- [x] 直接迁入 `sunagent-browser`。
- [x] 迁入 `board.py`、`board_model.py`、`executor.py`、`frontend/`、`run.sh`、`model.json.example`。
- [x] 领域 App 的 `app.py` 组合 host + board + 前端；下游 `run.sh` 切到自己的 `app.py`。
- [x] 直接删除 `webui/`。
- [x] 同步更新 `pyproject.toml`（§7.1）：`packages` 去掉 `webui`，`[project.scripts]` 去掉 `webui`；更新 `tests/test_packaging.py`。
- [x] 验证：`sunagent-browser` 能启动；`uv run sunagent-host` 能启动；全量测试通过；`uv run webui` 不再存在。

### Phase 3：模板仓库 + browser 重构

- [x] 新建 `sunagent-plugin-template`。
- [x] 把 `sunagent-browser` 按模板形状重构。
- [x] 验证：browser agent 用自己的 `run.sh` 启动，host 作为依赖。
- [x] 模板补齐完整 console UI 与 sample board，`./run.sh start` 可直接启动 webui。

### Phase 4：第二个领域 App（quoting）—— 暂不执行

- [ ] 本阶段不在当前迁移范围内；等真正开始做 quoting agent 时再启动。
- [ ] 届时用 PCB 报价 agent 验证 host 契约和模板。
- [ ] 验证：报价工作台独立工作（文档入库、RAG 检索、询价 → 报价 → 审批 → 回复），不改 runtime/host。

### Phase 5：文档与下游收尾

- [x] `webui/` 已在 Phase 2 删除；本阶段只做文档与下游收尾。
- [x] 更新 `README.md`、`docs/webui.md`、`docs/webui-frontend.md`、`run.sh`、`sunagent-browser` 依赖。
- [x] 验证：全量测试 + 打包测试。

## 10. 验证清单

```bash
# 引擎 + host 单测
uv run pytest -q
uv run pytest tests/host -q
uv run pytest tests/agent -q

# 依赖方向
uv run pytest tests/test_import_graph.py -q

# 打包
uv run pytest tests/test_packaging.py -q

# host 启动
uv run sunagent-host --port 0          # 可选 --token <token>

# 领域 App（以 browser 为例）
cd ../sunagent-browser && ./run.sh start
```

手工回归（沿用 `docs/webui-frontend.md` §10）：

- 聊天：发消息、流式、reasoning、工具块、停止、错误、SSE 重连、刷新回放。
- 会话：新建、重命名、删除、pin、branch、模型/harness 切换。
- 看板（领域 App）：加载、筛选、拖拽、新建/编辑/删除、评论、暂停/恢复。
- 文件（host 后端 `/api/workspace/*` + 领域 App 页面）：树、预览、仓库、变更、diff。
- 观测：筛选、排序、分页、详情、时间线。
- 路由：直接访问、刷新、前进/后退、404、深链。
- 鉴权：Basic Auth（浏览器）/ Bearer（native）下页面/API/SSE 都要求认证。
- 重启：`/api/system/restart` 仍工作（领域 App）。

最近一次验证（2026-12-10）：

- `sunagent`：1040 passed / 2 skipped。
- `sunagent-browser`：196 passed / 6 skipped；前端 `typecheck` + `build` 通过。
- `sunagent-plugin-template`：92 passed / 8 subtests；前端 `typecheck` + `build` 通过；`./run.sh start` 后 `/`、`/api/board`、`/api/health` 均正常。

## 11. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 破坏 `uv run webui` | 现有用户/`sunagent-browser` 启动失败 | Phase 1 保留 shim；Phase 2 删除 `webui/` 时同步把下游 `run.sh` 切到自己的 `app.py` |
| host 与 UI 契约漂移 | 领域 App 静默不兼容 | `CONTRACT_VERSION` + 契约测试 + monorepo/锁版本 |
| 过度拆分 | 只有一个 UI 时 host 包是额外开销 | Phase 1 由「2+ 领域」证明合理；前端拆分延后到第二个 Web UI |
| board 与 turn 耦合 | host 抽不干净 | 先抽 `TurnService`，board 只依赖它 |
| native 构建复杂 | Tauri/Electron/Qt 选型拖慢 | 先做 host API + 薄壳，UI 技术后定 |
| auth/transport 假设 | native 不需要 Basic Auth | auth 做成策略（None/Basic/Bearer）；支持 localhost/token |
| native 跨域 | Tauri/Electron 的 origin 与 host 不同，fetch/SSE 被 CORS 拦 | `create_app(cors_origins=...)`；native 用 Bearer token 而非 Basic |
| 多领域 origin 冲突 | 观测页无法按领域 App 区分 | `sunagent_host/observation.py` 放开 origin 过滤；领域 App 设置 `default_origin`，不改 `agent_runtime` |
| 静态托管假设 | native 不需要 FastAPI 托管前端 | 静态托管做成领域 App 的 feature，host 不假设 |
| 模板分叉 | 复制后各自漂移 | 模板只放脚手架；共享逻辑走 `sunagent[host]` 依赖 |

**明确不做的事：**

- 不动 `agent_runtime` 引擎。
- 不让 host 依赖任何 UI 框架。
- 不把 board/报价工作台放进 host。
- 不在只有一个 Web UI 时强行拆前端组件库。
- 不把 host 绑死在 HTTP 上。

## 12. 决策记录

| # | 决策 | 结论 | 理由 |
|---|---|---|---|
| 1 | host 放哪 | 留在 `sunagent` 仓库 | 一个依赖、一个项目，领域 agent 直接复用 |
| 2 | host 目录 | `src/sunagent_host/`，与 `src/agent_runtime/` 平级 | host 不属于 runtime；`src/` layout 标准 |
| 3 | 包名 | `sunagent_host`，不是裸 `host` | 避免顶层模块名冲突，归属清晰 |
| 4 | 打包 | 一个 wheel + `[host]` extra | 基础 runtime 轻量；领域 agent 显式声明 |
| 5 | 前端 | 跟领域 agent 走 | 不同领域 UI 技术不同 |
| 6 | 看板/执行器 | 移出 runtime | 产品工作流，不是通用 host 能力 |
| 7 | 模板 | `sunagent-plugin-template` 脚手架 | 新领域 agent 复制起步；host 走依赖 |
| 8 | 第一个实现 | `sunagent-browser` | 已有插件，验证成本低 |
| 9 | 契约 | `CONTRACT_VERSION` + 契约测试 | 领域 App 可独立演进、可检测不兼容 |
| 10 | 会话删除 | `on_session_deleting` / `on_session_deleted` 钩子 | host 不 import board，删除时由领域 App 解绑 |
| 11 | `/api/health` | host 只返回 `{ok, sessions}`；领域 App 用 `health_contributor` 追加 | 避免 host 感知看板 |
| 12 | `AgentRunner` | 随 `TurnService` 迁入 `sunagent_host/runner.py` | `/api/config` 与校验共用 |
| 13 | 鉴权 | 策略对象（None/Basic/Bearer）+ `cors_origins` | 浏览器与 native 需求不同 |
| 14 | 迁移期 | Phase 1 起 `webui/` 变薄包装，Phase 2 迁出 board/frontend 时直接删除 `webui/` 并移出 `packages` | 避免双份代码；`sunagent` 不能反向依赖下游领域 App |

## 13. 待确认

1. **native 技术**：Tauri（Rust + webview，可复用前端）/ Electron / PySide-Qt（不复用前端）？—— 未决，尚未开始 native 壳。
2. **第一个领域 App**：browser desktop 还是 quoting（PCB 报价）？—— ✅ 已确定并完成：`sunagent-browser` 作为第一个实现。
3. **native 传输**：localhost HTTP+SSE，还是 Unix socket / stdio JSON-RPC？—— 未决，尚未开始 native 壳。
4. **Phase 2 删除 `webui/` 后，是否永久保留 `uv run webui` 兼容入口**？—— ✅ 已确定：不保留；`webui/` 已删除，下游领域 App 使用自己的入口。
5. **board 的最终归属**：只属于 `sunagent-browser`，还是做成可复用的 feature 包？—— ✅ 已确定：作为领域 App 的 sample 工作流（`sunagent-browser` 与模板各自持有），不做共享 feature 包。
6. **前端是否拆 `ui-core`**：等第二个 Web UI 出现再拆，还是现在就拆？—— ⏸ 延后：等第二个 Web UI 出现再评估。
