# 运行根目录收敛：`SUNAGENT_ROOT`（2026-12-03）

状态：**方案已确认，待实施**（2026-12-03 评审通过）。本文只列改动清单与手动迁移项，不含代码。
范围：把 `AGENT_RUNTIME_HOME` / `AGENT_RUNTIME_WORKSPACE` / `AGENT_RUNTIME_MEMORY_DIR`
三个环境变量收敛成一个 `SUNAGENT_ROOT`，并把 memory 移进 sandbox。
相关：`docs/storage.md`（磁盘布局）、`docs/plugin-architecture.md`（§5.4 / §8.6 / §11.3 读写边界）。

---

## 0. 结论摘要

- 一个配置项 `SUNAGENT_ROOT`（默认 `~/.sunagent`），下面两个子目录：
  - `workspace/` —— **唯一可写根**（agent sandbox），memory 在它里面；
  - `state/` —— 运行账本（sessions / traces / metrics / board / plugins），**模型不可写**。
- 删掉 `AGENT_RUNTIME_HOME`、`AGENT_RUNTIME_WORKSPACE`、`AGENT_RUNTIME_MEMORY_DIR`，
  **不留过渡别名**（用户手动迁移）。
- memory 从 `<home>/memory` 移到 `<root>/workspace/memory`：相对 sandbox root 的路径
  从 `workspace/memory/` 变成 `memory/`，少一层嵌套。
- 破坏性变更，版本 **3.6.0**。

### 0.1 已确认的决策

| # | 决策 | 理由 |
|---|---|---|
| 1 | `state/` 下**保留 `plugins/` 这一层**（`state/plugins/<name>/`） | 否则插件名会和 `sessions` / `traces` 抢命名空间 |
| 2 | `RuntimeConfig.workspace_root` / `memory_dir` **保留字段，改为派生值** | `run.config` 仍记录**实际路径**，可复现性不丢 |
| 3 | `AGENT_RUNTIME_MEMORY` 开关**保留** | 本次只动目录，不动功能 |
| 4 | 旧变量**不留过渡别名** | 用户手动迁移（§8），避免两套路径规则 |

---

## 1. 动机

### 1.1 三个变量表达的是同一件事

`AGENT_RUNTIME_HOME`（运行状态）和 `AGENT_RUNTIME_WORKSPACE`（agent sandbox）是
两个独立旋钮，但它们永远应该一起移动——分开设置只会制造"数据在 A、工作区在 B"的
错配。`AGENT_RUNTIME_MEMORY_DIR` 更是只为了绕开"memory 在 sandbox 外写不进去"这个
自造的问题。

### 1.2 旧的双态探测靠巧合工作

`storage.py` 曾用 `_PROJECT_ROOT = Path(__file__).resolve().parents[2]` 猜"源码仓还是
装好的包"。装进 `site-packages` 后 `parents[2]` 是 `<venv>/lib/python3.12`，
`site-packages` 在 `parents[1]`——所以"是否在 site-packages 下"的判断**恒为 False**，
只是碰巧因为 `<venv>/lib/python3.12/pyproject.toml` 不存在才走到用户目录分支。
它还把仓库布局写进了契约。

### 1.3 memory 放在 sandbox 外的理由已经消失

`memory.py` 的 docstring 写着"锚在 runtime home 而不是 sandbox，这样 memory 算持久状态"。
这个理由的前提是 **sandbox 会变**（`AGENT_RUNTIME_WORKSPACE` 可以是任意目录、Harbor
容器挂载点）。删掉 `AGENT_RUNTIME_WORKSPACE` 后 sandbox 固定为 `<root>/workspace`，
前提消失，memory 放里面才是对的——而且只有这样模型才写得进去（写锁在 sandbox）。

---

## 2. 新布局

```text
SUNAGENT_ROOT/                    ← 唯一配置项（默认 ~/.sunagent）
├── workspace/                    ← 唯一可写根（agent sandbox）
│   ├── memory/                   ← 模型写的持久记忆
│   └── ...                       ← 模型的工作文件
└── state/                        ← 只读（模型不可写）
    ├── sessions/                 one JSON document per conversation
    ├── traces/                   one JSONL file per agent turn
    ├── metrics/runs.jsonl        append-only run index
    ├── board.json                the web UI task board
    ├── board_events.jsonl        board lifecycle events
    └── plugins/<name>/           per-plugin data (audit logs live here)
```

读写边界（`docs/plugin-architecture.md` §8.6 不变）：

| 操作 | 边界 |
|---|---|
| `read_file` / `list_dir` / `grep_search` / `find_files` | 默认允许读 `workspace/` 之外（`AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0` 关闭） |
| `write_file` / `edit_file` / `apply_patch` / `execute_code` | 始终锁在 `workspace/` 内 |
| `read_output` | 始终锁在 `workspace/.outputs/` |
| `webui/workspace.py`（HTTP 文件 API） | 始终锁在 `workspace/` 内 |

`state/` 在 sandbox 外，所以模型读得到（读放开）、写不了（写锁）——审计属性保留。

---

## 3. 配置项变更

| 变量 | 处理 | 新语义 |
|---|---|---|
| `SUNAGENT_ROOT` | **新增** | 运行根目录，默认 `~/.sunagent` |
| `AGENT_RUNTIME_HOME` | **删除** | → `SUNAGENT_ROOT/state` |
| `AGENT_RUNTIME_WORKSPACE` | **删除** | → `SUNAGENT_ROOT/workspace` |
| `AGENT_RUNTIME_MEMORY_DIR` | **删除** | → `SUNAGENT_ROOT/workspace/memory` |
| `AGENT_RUNTIME_MEMORY` | 保留 | memory 开关（`1/true/on` 开启） |
| `AGENT_RUNTIME_ALLOW_EXTERNAL_READS` | 保留 | 读放开开关 |
| 其余 `AGENT_RUNTIME_*` | 保留 | 不变 |

**不留过渡别名**：设了旧变量不会警告、不会映射，直接忽略。迁移由用户手动完成（§8）。

---

## 4. 代码改动清单

### 4.1 `src/agent_runtime/storage.py`（核心，7 处）

| 现在 | 改为 |
|---|---|
| `user_root()` → `Path.home() / ".sunagent"` | `sunagent_root()` → 读 `SUNAGENT_ROOT`，默认 `~/.sunagent` |
| `runtime_home()` → `<root>/home` | `state_dir()` → `<root>/state` |
| `default_workspace_root()` → `<root>/workspace` | `workspace_dir()` → `<root>/workspace` |
| `sessions_dir()` / `traces_dir()` / `trace_path()` / `board_path()` / `board_events_path()` / `metrics_dir()` / `metrics_path()` | 全部改锚到 `state_dir()` |
| `plugin_dir(name)` → `<home>/plugins/<name>` | → `<root>/state/plugins/<name>` |

模块 docstring 同步改写（去掉双态描述，写清新布局）。

### 4.2 `src/agent_runtime/runtime_config.py`（1 处）

- 删掉 `AGENT_RUNTIME_WORKSPACE` / `AGENT_RUNTIME_MEMORY_DIR` 的 `os.getenv` 读取。
- `workspace_root` / `memory_dir` **字段保留，改为派生值**（`storage.workspace_dir()` /
  `storage.workspace_dir() / "memory"`），这样 `run.config` 仍记录**实际路径**，可复现性不丢。
- 新增 `sunagent_root` 字段（派生自 `storage.sunagent_root()`），供 trace 记录。

### 4.3 `src/agent_runtime/memory.py`（2 处 + 文案）

- `memory_root()` 锚点从 `runtime_home()` 改为 `storage.workspace_dir()`；
  docstring 里"not on the agent's sandbox"的理由整段重写。
  `memory_root(memory_dir=...)` 的**参数保留**（测试与显式覆盖的钩子），只删环境变量。
- `MEMORY_CONVENTION` 文案：`{location}` 现在是 sandbox 内的 `memory/`，
  措辞从"relative to the sandbox root"改为"inside the sandbox root"。
- `memory.py:250` 的错误信息里 `AGENT_RUNTIME_WORKSPACE` 改为 `SUNAGENT_ROOT`。
- `_display_prefix()` 的 `relative_to(workspace_root)` 逻辑简化（memory 现在必然在 sandbox 内）。

### 4.4 `src/agent_runtime/run_records.py`（1 处）

`ENV_WHITELIST`：`AGENT_RUNTIME_HOME` / `AGENT_RUNTIME_WORKSPACE` / `AGENT_RUNTIME_MEMORY_DIR`
→ `SUNAGENT_ROOT`。

### 4.5 `src/agent_runtime/trace.py`（1 处）

`_runtime_snapshot()`：`workspace_root` / `memory_dir` 保留（派生值），
新增 `sunagent_root`。

### 4.6 `src/agent_runtime/execution/local.py`（1 处）

`LocalWorkspace.__init__` 的兜底从 `default_workspace_root()` 改为 `storage.workspace_dir()`。
`check_writable()` / `_resolve(write=)` 逻辑不变（仍是单一可写根）。

### 4.7 `webui/workspace.py`（3 处）

`_default_root()` 从 `AGENT_RUNTIME_WORKSPACE` 改为 `storage.workspace_dir()`。

### 4.8 需确认无残留

`src/agent_runtime/cli.py`、`webui/server.py`、`webui/turn_context.py`、
`src/agent_runtime/integrations/harbor.py` 目前不直接读这三个变量（走
`resolve_runtime_config()`），预期无需改动——实施时逐个 grep 确认。

---

## 5. 测试改动清单

| 文件 | 处数 | 改动 |
|---|---|---|
| `tests/conftest.py` | 3 | 隔离 fixture 改为设 `SUNAGENT_ROOT` 到 tmp；删掉对 `AGENT_RUNTIME_WORKSPACE` / `AGENT_RUNTIME_MEMORY_DIR` 的 `delenv` |
| `tests/_direct_run.py` | 3 | 同上（直接运行路径） |
| `tests/test_storage.py` | 11 | 按新布局重写：`state_dir()` / `workspace_dir()` / `plugin_dir()` 的默认值与父子关系 |
| `tests/test_runtime_config.py` | 2 | 删掉已删除变量的解析用例；断言 `workspace_root` / `memory_dir` 是派生值 |
| `tests/execution/test_workspace.py` | 2 | 默认 root 断言改为 `workspace_dir()` |
| `tests/agent/test_persistent_memory.py` | 2 | memory 现在在 sandbox 内；`workspace/memory/new.md` → `memory/new.md`；默认布局断言改为 `<root>/workspace/memory` |
| `tests/webui/test_env_isolation.py` | 2 | 改用 `SUNAGENT_ROOT` |
| `tests/webui/test_observation.py` | 1 | 同上 |
| `tests/test_packaging.py` | 1 | 子进程断言 `home` → `state`，并断言 `SUNAGENT_ROOT` 生效 |
| `tests/integration/test_harbor_agent.py` | 1 | `setUp` 里 pin 的变量改为 `SUNAGENT_ROOT` |

新增用例：

- `state/` 与 `workspace/` 同父目录，且 `state/` 不在 `workspace/` 内；
- memory 目录在 `workspace/` 内，`check_writable(memory/notes.md)` 通过；
- `state/traces/run-x.jsonl` 的 `check_writable` 抛 `path escapes the workspace`；
- 设了旧变量（`AGENT_RUNTIME_HOME` 等）时**不生效**（无别名）。

---

## 6. 文档改动清单

| 文件 | 改动 |
|---|---|
| `README.md` | 环境变量表：`AGENT_RUNTIME_HOME` → `SUNAGENT_ROOT`；Quick Start 的 `workspace/` 路径 |
| `docs/storage.md` | 整篇布局图与"one runtime root"段落重写 |
| `docs/plugin-architecture.md` | §5.3（`plugin_dir` 路径）、§8.5（`RuntimeConfig` 字段）、§9 步骤 2、§10.1、§11.3、§11.5 表格 |
| `docs/observation.md` | `metrics/runs.jsonl` 路径 |
| `docs/session-thinking-loop-analysis-1126.md` | 若提到 `AGENT_RUNTIME_WORKSPACE` |
| `docs/runtime-config-vs-harness-and-turn-assembly-1126.md` | `RuntimeConfig` 字段表 |
| `docs/context-window-budget-plan.md` | 若提到路径 |
| `docs/harness-manifest-and-lineage.md` | 若提到路径 |
| `docs/user-facing-events-and-cli-renderer.md` | 若提到 `--trace workspace/traces/...` 示例 |
| `.env.example` | 三个变量 → 一个 `SUNAGENT_ROOT` |

**不在本次范围**：私有分层设计文档（`social-automation-layering-plan.md`，已移至私库）
里的 `~/.local/share/sunagent/browser-profile` 也是旧路径，但按 §11.4 这份文档只在私库维护，
所以不在这里改——在私库改。

---

## 7. 版本与兼容性

- `pyproject.toml` `version` → **3.6.0**，tag `v3.6.0`。
- 私库 `sunagent-browser` 的 `sunagent>=3.5.0,<4.0.0` **仍然兼容**，无需改。
- 破坏性：删了三个公开环境变量、改了默认数据位置。**无过渡别名**，升级即换目录。

---

## 8. 手动迁移步骤（用户执行）

当前数据在 `/home/jun/sun-agent-runtime/home`，sandbox 在
`/home/jun/sun-agent-runtime/workspace`。目标 `SUNAGENT_ROOT=/home/jun/sun-agent-runtime`。

迁移前先看一眼实际有什么（`board.json` / `board_events.jsonl` / `plugins/` 可能还不存在）：

```bash
ls -a /home/jun/sun-agent-runtime/home
# memory  metrics  sessions  social  traces
```

```bash
OLD=/home/jun/sun-agent-runtime/home
NEW=/home/jun/sun-agent-runtime

mkdir -p "$NEW/state" "$NEW/workspace"

# 运行账本：state 侧
mv "$OLD/sessions" "$NEW/state/"
mv "$OLD/traces"   "$NEW/state/"
mv "$OLD/metrics"  "$NEW/state/"

# 以下三项当前不存在，存在时再移
[ -e "$OLD/board.json" ]         && mv "$OLD/board.json"         "$NEW/state/"
[ -e "$OLD/board_events.jsonl" ] && mv "$OLD/board_events.jsonl" "$NEW/state/"
[ -d "$OLD/plugins" ]            && mv "$OLD/plugins"            "$NEW/state/"

# 旧 browser 审计日志：social/ 是 feat/browser-tool 时代的 social_dir()，
# 新位置是 plugin_dir("browser") = state/plugins/browser/
mkdir -p "$NEW/state/plugins/browser"
[ -e "$OLD/social/actions.jsonl" ] && mv "$OLD/social/actions.jsonl" "$NEW/state/plugins/browser/"
rmdir "$OLD/social" 2>/dev/null || true

# memory 是唯一跨目录的一项：从 state 侧移到 sandbox 侧
mv "$OLD/memory" "$NEW/workspace/memory"

rmdir "$OLD"
```

`.env` 改动：

```diff
-AGENT_RUNTIME_WORKSPACE=/home/jun/sun-agent-runtime/workspace
-AGENT_RUNTIME_HOME=/home/jun/sun-agent-runtime/home
+SUNAGENT_ROOT=/home/jun/sun-agent-runtime
```

迁移后核对：

```bash
ls "$NEW/state"        # metrics sessions traces [board.json board_events.jsonl plugins]
ls "$NEW/state/plugins/browser"   # actions.jsonl
ls "$NEW/workspace"    # memory sunagent sunagent-browser
```

注意：`workspace/` 里同时放着两个 git 仓库（`sunagent/`、`sunagent-browser/`），
迁移后它们仍在 sandbox 内，模型可写——与迁移前一致。

---

## 9. 验收标准

- `uv run pytest -q` 全绿（当前基线 1095 passed / 2 skipped）。
- 默认（不设任何环境变量）：`state_dir() == ~/.sunagent/state`、
  `workspace_dir() == ~/.sunagent/workspace`、`memory_root() == ~/.sunagent/workspace/memory`。
- 设 `SUNAGENT_ROOT=/tmp/x`：三者分别落到 `/tmp/x/state`、`/tmp/x/workspace`、
  `/tmp/x/workspace/memory`。
- 设 `AGENT_RUNTIME_HOME=/tmp/y`：**无效果**（无别名）。
- 模型可 `write_file` 到 `workspace/memory/notes.md`；对 `state/traces/run-x.jsonl`
  的 `write_file` / `edit_file` / `apply_patch` 均报 `path escapes the workspace`。
- `uv build --wheel` 后装进干净 venv：`agent --help` 可运行、内置 harness 可见、
  默认根目录是 `~/.sunagent`。

---

## 10. 非目标

**本次变更只动目录，不动功能。** 具体地：

- 不引入 `SUNAGENT_ROOT` 之外的任何新配置项。
- 不做自动迁移脚本（用户手动执行 §8）。
- 不改 `AGENT_RUNTIME_MEMORY` 开关的语义（`1/true/on` 开启，默认关）。
- 不改 `AGENT_RUNTIME_ALLOW_EXTERNAL_READS` 的语义。
- 不改 `webui/workspace.py` 的 HTTP 文件 API 边界（仍锁 `workspace/`）。
- 不改 `read_output` 的 `.outputs/` 边界。
- 不改 `plugin_dir()` 的“模型不可写”属性（只是路径从 `<home>/plugins` 变成 `<root>/state/plugins`）。
- 不动私库 `sunagent-browser`（它只依赖 `plugin_dir()`，路径变化对它透明）。
