# 插件化架构：公开 runtime + 私有插件（2026-12-03）

状态：方案已认可，**步骤 1–4 已实施**（2026-12-03）。2026-12-03 评审后修订：新增 §5.4 / §8.6（读放开 + 写锁定 workspace）、
§7.1（插件内 playbook 约束）、§12（P0/P1 待修项），并收紧 §5.1 / §6.2 / §8.4 / §8.5 的契约。

> 实施记录（分支 `feat/plugin-seam`，off `main`）：
> - 步骤 1：`fix/proxy-and-503`（cherry-pick `run.sh` 代理清理 + webui 503 错误信息），单独 PR。
> - 步骤 2：`storage.sunagent_root()` 默认 `~/.sunagent`（2026-12-03 修订，原双态规则作废；同日再收敛为
>   单一 `SUNAGENT_ROOT` + `state/` / `workspace/` 两个子目录，见 `docs/sunagent-root-layout-change.md`）；
>   `harnesses/*.yaml` 进 wheel（hatch `force-include` →
>   `agent_runtime/harnesses`，`builtin_harnesses_dir()` 读取）；`agent` 入口迁入 `agent_runtime/cli.py`
>   （根目录 `run_agent.py` 保留为 shim）；webui 前端缺失时启动即提示；`tests/test_packaging.py` 打包 smoke。
> - 步骤 3：`RuntimeConfig.allow_external_reads` + `LocalWorkspace._resolve(write=)` / `check_writable()`，
>   `edit_file` / `apply_patch` 前置 fail-fast。
> - 步骤 4：`agent_runtime/plugins.py`、`storage.plugin_dir()`、harness / skills 多目录、`resolve_runtime_config()`，
>   `version = "3.5.0"`。
> - 步骤 5–7（私有 repo `sunagent-browser`）不在本仓范围。
> - 本文档原先只存在于 `feat/browser-tool`，已 cherry-pick 到本分支，以免该分支退役后丢失。

范围：如何把 `feat/browser-tool` 的 browser 能力从公开 runtime 中拆出，做成可插拔的私有插件。
本文只定架构与契约，不含具体代码实现。
相关：`docs/social-automation-layering-plan.md`（browser 的 tool / skill / memory 分层）、
`docs/runtime-config-vs-harness-and-turn-assembly-1126.md`（`RuntimeConfig` 契约）。

> 发布注意：本文含私有插件的名字（`sunagent-browser`、`social-v1`、`x-playbook` 等），
> 但不含选择器 / 话术 / 站点策略。如果公开 repo 连"存在 browser 插件"都不想暴露，
> 发布前把 §3.2 / §7 的具体名字替换为"私有插件资产"。

---

## 0. 结论摘要

- 公开 repo `sunagent` 继续开源维护 runtime + webui；私有 repo `sunagent-browser`
  只放 browser 专属代码，通过包依赖引入公开 runtime。
- runtime 暴露一个**最小插件接缝**：`Plugin` 协议 + entry point 发现 +
  `storage.plugin_dir()` + harness / skills 多目录。
- 依赖方向三条同时成立：
  - **静态依赖：browser → runtime**（包 / import，不能反）；
  - **动态调用：runtime → browser**（运行时通过 entry point 发现并调用）；
  - **功能依赖：harness 配置 → browser**（`tools.enabled: [browser]`）。
- 拆分成本很低：接缝本身在 runtime 里只需改 3 个文件、约 5 行代码；其余 browser
  资产整体搬迁。评审后额外多了两项**前置工作**（不是接缝本身）：独立安装自洽（§11.5）
  与读放开 / 写锁定（§8.6）。
- 发现机制：直接用 entry points（`sunagent.plugins` group），不做 `extra_specs` 过渡。
- 插件资产（`skills/*/references/`）装在 `site-packages` 里，必然在 `workspace.root` 之外，
  所以文件工具改为**读放开（可配置开关）+ 写锁定 workspace**（§8.6）。这是插件 skill
  能按需读取 `references/` 的前提，也是本次唯一改动核心工具语义的地方。
- 公开 runtime 必须能作为**独立安装包**自洽运行（wheel / git tag）：`storage` 默认 home、
  内置 `harnesses/`、`agent` CLI、WebUI 前端产物都要进包（§12 P0）。

---

## 1. 问题与目标

### 1.1 问题

当前 `feat/browser-tool` 基于 `main`，新增了 browser 自动化能力。这部分不想公开，
但 agent runtime 是共用的、要公开维护。候选方案：

1. 两个 repo 拷贝代码；
2. runtime 作为依赖，browser 私有依赖 runtime；
3. 把当前项目插件化，browser 作为私有插件。

### 1.2 目标

- 公开 runtime 可以独立构建、安装、运行、发版；
- 私有 browser 代码不进入公开 repo；
- runtime 更新后，私有 repo 不需要拷贝代码，只 bump 依赖版本；
- 将来可以加更多私有插件，不改 runtime 源码；
- 不引入大框架，符合仓库 `AGENTS.md` 的"避免过度设计"。

### 1.3 非目标

- 不把核心工具（files / shell / search / patch / code）插件化；
- 不把 harness 引擎、context 策略、providers、channels 插件化；
- 不做运行时热加载 / 热卸载；
- 不做插件市场 / 沙箱隔离；
- 不拆 `sunagent` 为 `agent-runtime` + `sunagent-webui`（可选后续，见 §13）。

---

## 2. 术语：依赖的三个轴

"依赖"在中文里有三个不同含义，混在一起会得出相反结论。本方案要求三者同时成立：

| 轴 | 问的问题 | 正确方向 | 体现 |
|---|---|---|---|
| **静态依赖**（包 / import） | 谁的代码 import 谁？谁的 `pyproject` 写谁？ | **browser → runtime** | 私库 `dependencies = ["sunagent"]`；`from agent_runtime.tools.spec import ToolSpec` |
| **动态调用**（运行时控制流） | 运行时谁调用谁？ | **runtime → browser** | runtime 通过 entry point 发现插件，调用 `plugin.tool_specs()` |
| **功能依赖**（配置 / 装配） | 哪个 harness 需要 browser 工具？ | **harness 配置 → browser** | `social-v1.yaml` 的 `tools.enabled: [browser]` |

判据：

> **谁定义接口，谁被依赖；谁实现接口，谁依赖别人。**
> runtime 定义 `ToolSpec` / `Plugin`，所以 browser 依赖 runtime；
> runtime 在运行时调用 browser，所以控制流反过来。

"browser 可以插拔到 runtime 上"描述的是**动态调用**轴，正确。
"browser 私有依赖 runtime"描述的是**静态依赖**轴，也正确。
两者不矛盾：插拔 = runtime 在运行时调用 browser；但代码上 browser 依赖 runtime 的接口。


---

## 3. 现状盘点

### 3.1 耦合点只有 3 处

| 文件 | 现状 | 处理 |
|---|---|---|
| `src/agent_runtime/tools/tools.py` | `from .browser import browser_spec, default_browser_session` + `browser_spec(...)`（2 行） | 改为插件发现 |
| `src/agent_runtime/storage.py` | `social_dir()` / `browser_audit_path()`（browser 专属路径写进 runtime） | 改为通用 `plugin_dir(name)` |
| `tests/tools/test_registry.py` | `BUILTIN_TOOLS` 多了 `browser`（1 行） | 移除 `browser` |

### 3.2 可整体搬走的资产

| 资产 | 说明 |
|---|---|
| `src/agent_runtime/browser/`（`__init__` / `cdp` / `errors` / `intent` / `session` / `steps`） | browser 机制 |
| `src/agent_runtime/tools/browser.py` | `ToolSpec` 绑定 |
| `harnesses/social-v1.yaml` | 站点策略 |
| `skills/x-playbook/`、`skills/linkedin-playbook/` | 站点知识 |
| `scripts/browser_login.py`、`browser_smoke.py`、`check_playbooks.py` | 运维脚本（改为 `[project.scripts]` 命令，见 §7.1） |
| `tests/browser/`、`tests/tools/test_browser.py`、`tests/test_browser_login.py`、`tests/test_check_playbooks.py`、`tests/integration/test_browser_live.py` | browser 测试 |
| `docs/social-automation-layering-plan.md` | 含站点策略 |
| `pyproject.toml` 的 `websockets>=13` | 只有 browser 用 |

### 3.3 通用改进，不属于 browser

这两项应留在公开 runtime，或单独 cherry-pick 到 `main`：

- `run.sh` 的代理清理（httpx 只接受 http/https 代理）；
- `webui/server.py` 的 503 错误信息（把真实原因带出来）。

### 3.4 证据

- `browser/` 包只 import 自己 + stdlib + `websockets`，不依赖 runtime 其他模块；
- `tools/browser.py` 只依赖 `agent_runtime.storage`（审计路径）和
  `agent_runtime.tools.spec.ToolSpec`；
- `webui/` 里出现的 "browser" 都是"浏览器 UI"的意思，与自动化 browser 无关。

---

## 4. 目标架构

```text
公开 repo: sunagent                        私有 repo: sunagent-browser
├─ src/agent_runtime/                      ├─ src/sunagent_browser/
│  ├─ tools/spec.py      ToolSpec          │  ├─ browser/        (cdp/session/steps/intent)
│  ├─ tools/tools.py     ToolRegistry      │  ├─ tool.py         (browser_spec)
│  ├─ plugins.py         (新增) 发现插件    │  ├─ plugin.py       (BrowserPlugin)
│  ├─ harness/           加载 harness      │  ├─ storage.py      (audit path)
│  ├─ skills.py          加载 skill        │  ├─ harnesses/social-v1.yaml
│  └─ storage.py         plugin_dir()      │  └─ skills/x-playbook, linkedin-playbook
├─ webui/                                  ├─ scripts/           (login/smoke/check)
└─ pyproject.toml  name=sunagent           ├─ tests/
                                           └─ pyproject.toml  depends on sunagent
```

依赖 DAG：

```text
部署 / 装配层（用户的 venv，或私有 repo 的 launcher）
   ├── depends on sunagent (public)
   └── depends on sunagent-browser (private)
        └── depends on sunagent (public)
```

装配层依赖两者；browser 依赖 runtime；runtime 谁都不依赖。

---

## 5. 插件契约

### 5.1 `Plugin` 协议

新增 `src/agent_runtime/plugins.py`：

```python
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent_runtime.execution.base import ShellExecutor, Workspace
from agent_runtime.runtime_config import RuntimeConfig
from agent_runtime.tools.spec import ToolSpec

PLUGIN_API_VERSION = 1
ENTRY_POINT_GROUP = "sunagent.plugins"


@dataclass(frozen=True)
class PluginContext:
    """Everything a plugin may touch, frozen at composition time."""

    runtime: RuntimeConfig | None
    workspace: Workspace | None
    executor: ShellExecutor | None


class Plugin(Protocol):
    name: str
    api_version: int

    def tool_specs(self, ctx: PluginContext) -> list[ToolSpec]: ...
    def harness_dirs(self) -> list[Path]: ...
    def skills_dirs(self) -> list[Path]: ...
```

`tool_specs` 的唯一参数是**冻结上下文对象**，不是裸 `runtime`：

- §5.2 已经把 `Workspace` / `ShellExecutor` 纳入插件公开面，而 `create_default_registry()`
  在调用点本来就持有这两者，没有理由不传；
- 若签名写成 `tool_specs(self, runtime)`，将来任何插件需要 `workspace`（例如 browser 要把
  截图 / 导出路径约束在当前 workspace 内）都得改签名 → 破坏性变更 → 必须 +1
  `PLUGIN_API_VERSION` 并联动改所有已有插件；
- 用 `PluginContext` 后，新增能力（`event_emitter`、`plugin_dir` 等）只需追加**带默认值**的
  字段，`PLUGIN_API_VERSION = 1` 可以长期不动。

`harness_dirs()` / `skills_dirs()` 保持无参：它们只声明静态目录，不需要运行期上下文。

一个插件贡献三类东西：

| 贡献 | 类型 | 用途 |
|---|---|---|
| tools | `list[ToolSpec]` | 追加到 `ToolRegistry`，再走 harness 的 `tools.enabled` 白名单 |
| harness dirs | `list[Path]` | 让插件自带的 `*.yaml` 出现在 harness 选择器里 |
| skills dirs | `list[Path]` | 让插件自带的 `skills/<name>/SKILL.md` 能被 `resolve_skills` 找到 |

### 5.2 插件 API 的公开面

插件只允许依赖以下模块；其余（`agent_runtime.agent.*`、`webui.*`、`trace` 内部）
不是插件 API，重构不保证兼容。

| 模块 | 公开符号 |
|---|---|
| `agent_runtime.tools.spec` | `ToolSpec` |
| `agent_runtime.tools.tools` | `ToolRegistry`、`ToolExecutor` |
| `agent_runtime.runtime_config` | `RuntimeConfig` |
| `agent_runtime.storage` | `sunagent_root`、`state_dir`、`workspace_dir`、`plugin_dir` |
| `agent_runtime.harness` | `HarnessSpec`、`HarnessError`、`load_harness` |
| `agent_runtime.skills` | `Skill`、`resolve_skills` |
| `agent_runtime.execution.base` | `Workspace`、`ShellExecutor` |
| `agent_runtime.events` | `EventEmitter`（可选） |
| `agent_runtime.plugins` | `Plugin`、`PluginContext`、`PLUGIN_API_VERSION`、`ENTRY_POINT_GROUP` |

`Workspace` / `ShellExecutor` 通过 `PluginContext` 传入，插件不自己构造；
`RuntimeConfig` 也只在 `ctx.runtime` 里出现，插件不得再读环境变量。

### 5.3 `storage.plugin_dir(name)`

```python
def plugin_dir(name: str) -> Path:
    """Where a plugin keeps its own data: state/plugins/<name>."""
    return state_dir() / "plugins" / name
```

- 保留"一个地方决定路径"的契约：插件不自己拼 `state_dir()`；
- 保留安全属性：路径在 `<root>/state` 下，不在 agent sandbox（`<root>/workspace`）里，模型不可写；
- 替代 `social_dir()` / `browser_audit_path()`。browser 插件用
  `plugin_dir("browser") / "actions.jsonl"` 作为审计日志。
- 保留 `plugins/` 这一层（而不是直接放 `state/<name>/`），否则插件名会和
  `sessions/` / `traces/` / `metrics/` 抢命名空间；
- 路径变化：`workspace/plugins/browser/` → `<root>/state/plugins/browser/`
  （3.6.0 迁移见 `docs/sunagent-root-layout-change.md` §8）。

### 5.4 插件资产的读写边界

插件包内的 `skills/<name>/SKILL.md` 与 `references/*`（`selectors.json`、`templates.md`、
`write-flows.md`）装在 `site-packages/sunagent_browser/skills/`（开发态是
`../sunagent-browser/src/sunagent_browser/skills/`），**必然在 `workspace.root` 之外**。

契约：

| 操作 | 边界 |
|---|---|
| `read_file` / `list_dir` / `grep_search` / `find_files` | 默认允许读 `workspace.root` 之外（`AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0` 可关闭） |
| `write_file` / `edit_file` / `apply_patch` / `execute_code` | 始终锁在 `workspace.root` 内 |
| `read_output` | 始终锁在 `.outputs/` |
| `webui/workspace.py`（HTTP 文件 API） | 始终锁在 workspace 内 |
| `memory.py` | 不动：仍按“memory 目录必须在 workspace 内”渲染（读放开不改变它的行为） |

推论（插件侧必须遵守）：

- 包内 `references/` 是**只读默认模板**：模型可以读，不能改；
- 可变覆盖（选择器、话术）落到 `plugin_dir("browser")`（`state/` 下，模型不可写）
  或显式配置目录，由插件代码读取，**不靠模型改包内文件**；
- 若部署时设 `AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0`，包内 `references/` 重新不可读，
  此时插件必须把 skill 必需内容内联进 `SKILL.md`（≤4000 字符）或复制到 workspace。

实现细节见 §8.6。

---

## 6. 发现机制

### 6.1 entry points（Python 标准做法）

Python 生态的标准做法是 entry points（`importlib.metadata.entry_points`，
PEP 621 的 `[project.entry-points]`）。pytest、black、flake8、Datasette 都用它。
不要用已弃用的 `pkg_resources`；这个规模也不需要 `pluggy`。

runtime 侧：

```python
def discover_plugins() -> tuple[Plugin, ...]:
    found: list[Plugin] = []
    # 按 ep.name 排序：重名冲突的处理顺序必须确定（§6.2），
    # 不能依赖 entry_points() 的返回顺序。
    for ep in sorted(entry_points(group=ENTRY_POINT_GROUP), key=lambda ep: ep.name):
        try:
            plugin = ep.load()()
        except Exception as exc:          # 一个坏插件不能拖垮 runtime
            logger.warning("plugin.load.failed name=%s error=%s", ep.name, exc)
            continue
        if getattr(plugin, "api_version", None) != PLUGIN_API_VERSION:
            logger.warning("plugin.api_mismatch name=%s expected=%s got=%s",
                           ep.name, PLUGIN_API_VERSION,
                           getattr(plugin, "api_version", None))
            continue
        found.append(plugin)
    return tuple(found)
```

私有侧 `pyproject.toml`：

```toml
[project]
name = "sunagent-browser"
dependencies = ["sunagent>=3.5.0,<4.0.0", "websockets>=13"]

[project.entry-points."sunagent.plugins"]
browser = "sunagent_browser.plugin:BrowserPlugin"

# 运维命令必须由包自己暴露：拆包后 sunagent 工作目录下不再有 scripts/browser_login.py
[project.scripts]
sunagent-browser-login = "sunagent_browser.login:main"
sunagent-browser-smoke = "sunagent_browser.smoke:main"

[tool.uv.sources]
sunagent = { git = "https://github.com/johnsonbuilds/sunagent", tag = "v3.5.0" }
# 3.5.0 = 第一个带插件接缝的版本；3.4.0 没有 plugins.py
# 本地开发时改成：sunagent = { path = "../sunagent", editable = true }
```

私有侧 `plugin.py`：

```python
class BrowserPlugin:
    name = "browser"
    api_version = 1

    def tool_specs(self, ctx):
        # ctx.workspace / ctx.executor 可用；当前 browser 工具还不需要
        return [browser_spec(default_browser_session())]

    def harness_dirs(self):
        return [Path(__file__).parent / "harnesses"]

    def skills_dirs(self):
        return [Path(__file__).parent / "skills"]
```

### 6.2 失败隔离

“一个坏插件不能拖垮 runtime”必须覆盖**发现、回调、注册**三个阶段，只包 `ep.load()` 不够：

| 阶段 | 隔离边界 | 失败处理 |
|---|---|---|
| 发现 | `ep.load()` 与 `ep.load()()` | log + skip 该插件 |
| 版本 | `api_version != PLUGIN_API_VERSION` | log + skip |
| 回调 | 逐个插件调 `tool_specs(ctx)` / `harness_dirs()` / `skills_dirs()` | log + skip 该插件的该项贡献，其他插件与 runtime 启动不受影响 |
| 校验 | 每个 `ToolSpec` 单独校验（`name` 非空、`handler` 是 `async` 函数、`schema` 是 dict） | log + skip 该 spec，**不**让 `ToolRegistry.register()` 抛 `TypeError` 拖垮所有 harness |
| 目录 | `harness_dirs()` / `skills_dirs()` 返回的目录不存在 | log + skip 该目录 |

重名策略（必须确定性，不能依赖 `entry_points()` 的返回顺序）：

- 内置工具优先：插件工具与内置工具重名 → log + skip 插件工具；
- 插件之间重名：按 entry point 名称排序后**先注册者胜出**，后者 log + skip；
- harness / skills 同名：按“本地 > 插件 > 内置”优先级去重（见 §8.4）。

插件名建议带前缀（`browser` 本身已足够独特）。

### 6.3 版本兼容

- runtime 维护 `PLUGIN_API_VERSION`，只在**破坏性变更**时 +1；
- 插件声明 `api_version`，不匹配直接 skip；
- 插件 `pyproject.toml` 用依赖范围（`sunagent>=3.5.0,<4.0.0`）表达兼容区间；
  下界是**第一个带插件接缝的版本**，不是 3.0.0——3.0.0 没有 `plugins.py` / `plugin_dir`；
- 包版本用 PEP 440（`3.5.0`），git tag 用 `v3.5.0`，两者不要混；
- 公开 runtime 的 `pyproject.toml` `version` 必须和 git tag 对齐（tag `v3.4.0` →
  `version = "3.4.0"`）；当前 `pyproject.toml` 是 `0.1.0`，和 `v3.4.0` 不一致，需要先修；
- 接缝（A）是 3.4.0 之后的新工作，应发 `3.5.0`，不要复用已打过的 `3.4.0`。
- 私有 repo 的 CI 固定一个 runtime tag，升级时显式 bump。

### 6.4 为什么直接上 entry points

entry points 的 runtime 侧代码约 20 行（`discover_plugins()` + 一个 `Plugin` 协议），
不值得为它做一套 `extra_specs` 过渡：

- 只有一条注册路径，测试和线上行为一致；
- `uv add sunagent-browser` 后自动生效，不用在每个入口设 env 或改 launcher；
- 失败隔离、版本校验都集中在 `discover_plugins()` 一处。

`create_default_registry` 仍保留 `plugins: Sequence[Plugin] | None = None` 参数，
用于测试注入 fake 插件；`plugins=None` 时走 `discover_plugins()`。
不引入 `extra_specs`，避免两套注册路径。

---

## 7. 拆分清单

| 内容 | 去向 | 理由 |
|---|---|---|
| `browser/` 包、`tools/browser.py` | 私有插件 | 需要 Python 代码、私有 |
| `harnesses/social-v1.yaml` | 私有插件 | 站点策略，私有 |
| `skills/x-playbook`、`linkedin-playbook` | 私有插件 | 站点知识，私有 |
| `scripts/browser_*`、`check_playbooks.py` | 私有插件 | 运维脚本 |
| `tests/browser/*`、browser 相关测试 | 私有插件 | 跟着代码走 |
| `websockets` 依赖 | 私有插件 `pyproject.toml` | 只有 browser 用 |
| `storage.social_dir` / `browser_audit_path` | 私有插件（用 `plugin_dir`） | browser 专属路径 |
| `docs/social-automation-layering-plan.md` | 私有插件 | 含站点策略 |
| **核心工具**（files / shell / search / patch / code） | **留在 runtime** | 稳定核心，不是插件 |
| **harness 引擎、context 策略、providers、channels** | **留在 runtime** | 稳定核心 |
| `run.sh` 代理清理、`webui/server.py` 错误信息 | **留在 runtime** | 通用改进，不是 browser 专属 |

关键判断：**harness 和 skill 已经是"数据插件"了**，不需要再包一层 Python 插件框架。
Python 插件只贡献"代码"（`ToolSpec`）和"数据目录"（harness / skills）。

### 7.1 插件内 playbook 的约束

两个 playbook（`x-playbook` / `linkedin-playbook`）现在硬编码了两类**原仓布局 / 可写包文件**
假设，拆包后会直接失效，必须同步改写：

| 现状 | 问题 | 改写为 |
|---|---|---|
| `python3 scripts/browser_login.py --clone` | 拆包后 `sunagent` 工作目录下没有该脚本 | `sunagent-browser-login --clone`（`[project.scripts]` 暴露，见 §6.1） |
| “选择器失效时直接改 `references/selectors.json` 和 `SKILL.md`” | 包目录在 `site-packages` 下只读，且写操作锁在 workspace 内 | 只描述“如何报告失效”；可变覆盖由插件代码从 `plugin_dir("browser")` 读取 |

其他约束：

- playbook 不得引用原仓相对路径（`scripts/`、`harnesses/`、`skills/`），只写命令名或包内相对路径；
- `SKILL.md` 保持 ≤4000 字符，长内容放 `references/`，靠 `read_file` 按需读取（依赖 §8.6 的读放开）；
- 若部署关闭外部读（`AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0`），`references/` 不可读，
  插件需提供内联版或把内容复制进 workspace。

---

## 8. runtime 需要新增的最小 API

### 8.1 `plugins.py`

- `PLUGIN_API_VERSION`、`ENTRY_POINT_GROUP`；
- `Plugin` 协议、`PluginContext`（冻结 dataclass）；
- `discover_plugins()`（建议 `lru_cache`，测试用 `cache_clear()`）；
- 发现结果按 entry point 名称排序，保证重名冲突的处理顺序确定（§6.2）。

### 8.2 `create_default_registry`

```python
def create_default_registry(
    executor: ShellExecutor | None = None,
    enabled: list[str] | None = None,
    workspace: Workspace | None = None,
    *,
    runtime: RuntimeConfig | None = None,
    plugins: Sequence[Plugin] | None = None,
) -> ToolRegistry:
    ...
```

- `builtin_tool_specs()` 保持纯净（不发现插件），这样 runtime 自己的测试稳定；
- 插件 specs 在 `create_default_registry` 里追加，再走 `enabled` 白名单；
- `plugins=None` 时用 `discover_plugins()`；测试传 `plugins=[fake]` 注入；
- 调用插件时构造 `PluginContext(runtime=runtime, workspace=workspace, executor=executor)`，
  并把 `tool_specs()` 调用与每个 `ToolSpec` 的校验包在失败隔离边界内（§6.2）。

### 8.3 `storage.plugin_dir`

见 §5.3。

### 8.4 harness / skills 多目录

```python
def manifest_candidates(harness_id: str, *,
                        extra_dirs: Sequence[str | Path] | None = None) -> list[Path]: ...
def list_harnesses(*,
                   extra_dirs: Sequence[str | Path] | None = None) -> list[HarnessSpec]: ...
def resolve_harness(value: str | None, *,
                    extra_dirs: Sequence[str | Path] | None = None) -> HarnessSpec: ...
def resolve_skills(names: Sequence[str],
                   skills_dir: str | Path | None = None, *,
                   extra_dirs: Sequence[str | Path] | None = None) -> list[Skill]: ...
```

`extra_dirs` 的三种取值（`None` 是默认值，不是 `()`）：

| 取值 | 语义 |
|---|---|
| `None`（默认） | 自动合并已发现插件的目录（`discover_plugins()` 的 `harness_dirs()` / `skills_dirs()`，经 §8.5 的 `collect_plugin_dirs()` 隔离），调用方不需要手工透传 |
| `()` | 不扫插件目录，只扫本地 / 内置（测试隔离，或组合根已冻结为“无插件目录”） |
| 非空序列 | 只用给定目录，叠加在本地 / 内置之后 |

类型统一为 `Sequence[str | Path]`：§8.5 的 `RuntimeConfig.harness_dirs` / `skills_dirs` 是
`tuple[str, ...] | None`，直接传 `Path` 会类型不匹配，两边必须能互相喂。

搜索顺序：cwd / 默认目录 → 插件目录 → repo 内置。这样本地覆盖仍然有效。

去重：`list_harnesses` 跨多目录扫描后按 `spec.id` 去重，优先级 **本地 > 插件 > 内置**
（先出现者胜出）。否则本地覆盖插件同名 harness 时，选择器会出现重复条目。

### 8.5 `RuntimeConfig` 与统一装配入口

```python
harness_dirs: tuple[str, ...] | None = None
skills_dirs: tuple[str, ...] | None = None
```

路径字段（3.6.0 起）：`sunagent_root` / `workspace_root` / `memory_dir` **都保留**，
但不再是独立旋钮，而是从 `SUNAGENT_ROOT` 派生的具体路径（`storage.sunagent_root()` /
`storage.workspace_dir()` / `storage.workspace_dir()/"memory"`），`from_env()` 不再读
`AGENT_RUNTIME_WORKSPACE` / `AGENT_RUNTIME_MEMORY_DIR`。保留字段的理由：`run.config`
和 trace 仍记录**实际路径**，可复现性不丢。

**默认值必须是 `None`，不能是 `()`**：§8.4 把 `()` 定义为“不扫插件目录”，而
`open_turn(runtime=None)` / `create_agent_turn(runtime=None)` / 直接 `AgentRunner()` 这些
路径会把 `config.harness_dirs` / `config.skills_dirs` 原样透传下去。若默认值是 `()`，
这些路径正好命中“不扫插件目录”，反而触发了本节要避免的“静默丢插件资产”。

三态语义（与 §8.4 一一对应）：

| 来源 | `harness_dirs` / `skills_dirs` | 下游行为 |
|---|---|---|
| `RuntimeConfig.from_env()`（默认） | `None` | `extra_dirs=None` → 自动发现插件目录 |
| `resolve_runtime_config()`（组合根） | 冻结的具体 `tuple`（无插件时 `()`） | 直接用，不再扫描 |
| 测试隔离 | 显式 `()` | 只扫本地 / 内置 |

**不要**让每个入口自己写 `replace(RuntimeConfig.from_env(), ...)`：tools 在
`create_default_registry(plugins=None)` 里默认自动发现插件，而 harness / skills 靠手工透传，
两边不对称。任何直接调 `RuntimeConfig.from_env()` / `resolve_harness()` /
`open_turn(runtime=None)` 的路径都会静默丢插件资产。

统一装配入口（组合根只调这一个）：

```python
def collect_plugin_dirs(plugins: Sequence[Plugin], attr: str) -> tuple[str, ...]:
    """插件目录：逐插件隔离失败，跳过不存在的目录（§6.2）。"""
    dirs: list[str] = []
    for plugin in plugins:
        try:
            raw = getattr(plugin, attr)()
        except Exception as exc:          # 一个坏插件不能拖垮启动
            logger.warning("plugin.%s.failed name=%s error=%s",
                           attr, getattr(plugin, "name", "?"), exc)
            continue
        for item in raw or ():
            path = Path(item).expanduser()
            if not path.is_dir():
                logger.warning("plugin.%s.missing name=%s path=%s",
                               attr, getattr(plugin, "name", "?"), path)
                continue
            dirs.append(str(path))
    return tuple(dirs)


def resolve_runtime_config(*, plugins: Sequence[Plugin] | None = None) -> RuntimeConfig:
    """RuntimeConfig.from_env() + 已发现插件的 harness / skills 目录。"""
    plugins = discover_plugins() if plugins is None else plugins
    return replace(
        RuntimeConfig.from_env(),
        harness_dirs=collect_plugin_dirs(plugins, "harness_dirs"),
        skills_dirs=collect_plugin_dirs(plugins, "skills_dirs"),
    )
```

- `RuntimeConfig.from_env()` 保持纯净（不发现插件），供测试与不需要插件的路径使用；
- §8.4 的 `extra_dirs=None` 分支复用同一个 `collect_plugin_dirs()`，
  保证“自动发现”与“组合根冻结”走同一条隔离路径（不会出现两套失败处理）；
- 冻结后的 `()` 表示“组合根已确认没有插件目录”，与测试隔离同义，不会重新扫描。

调用点（全部必须走统一装配，否则静默丢插件资产）：

| 位置 | 现状 | 处理 |
|---|---|---|
| `webui/server.py` `AgentRunner._resolve_harness` / `list_harnesses` | `_resolve_harness` 是 `staticmethod`，无 `extra_dirs` | 改实例方法，传 `self.runtime.harness_dirs` |
| `webui/server.py` `_require_harness(harness_id)` | 直接 `resolve_harness(harness_id)`；被 `POST/PATCH /api/sessions`、`POST/PATCH /api/board/tasks` 共 4 个接口调用 | 传 `extra_dirs`，否则 picker 能看到 `social-v1` 但切换返回 **HTTP 400** |
| `webui/turn_context.py` `resolve_turn` | 直接 `resolve_harness(harness_id)` | 由组合根传入 runtime / `extra_dirs`，否则该 session 发消息返回 **HTTP 400** |
| `webui/turn_context.py` `_turn_tools` | 无 plugins 参数 | 由组合根传入已发现的 plugins，避免每轮扫描 |
| `webui/__main__.py` `--harness` 启动校验 | 直接 `resolve_harness(args.harness)` | 传 `extra_dirs`，否则 `uv run webui --harness social-v1` 直接退出报错 |
| `agent/turn_opening.py` `open_turn` | — | `resolve_skills(..., extra_dirs=config.skills_dirs)` |
| `run_agent.py` | — | 同上 |
| `integrations/harbor.py` | — | 不管，后续弃用 |

### 8.6 文件工具的读写边界：读放开 + 写锁定

目标：让模型能读插件包内的 `references/`（§5.4），同时不把写能力放出 workspace。

| 文件 | 改动 |
|---|---|
| `src/agent_runtime/runtime_config.py` | 新增 `allow_external_reads: bool = True`；`from_env()` 读 `AGENT_RUNTIME_ALLOW_EXTERNAL_READS`（沿用 `_env_flag(..., True)`，支持 `0/false/no/off` 关闭） |
| `src/agent_runtime/run_records.py` | `ENV_WHITELIST` 加入 `AGENT_RUNTIME_ALLOW_EXTERNAL_READS`，保证 trace 可复现 |
| `src/agent_runtime/trace.py` | `_runtime_snapshot()` 记录 `"allow_external_reads": runtime.allow_external_reads` |
| `src/agent_runtime/execution/local.py` | `LocalWorkspace.__init__` 增加 `allow_external_reads: bool \| None = None`（未传时从 `runtime` 取，默认 `True`）；`_resolve(path, *, write=False)` 仅在 `write or not allow_external_reads` 时做 `is_relative_to(root)` 检查；新增 `check_writable(path)` 供编辑类工具前置校验；`read_file` / `list_dir` 走 `write=False`，`write_file` 走 `write=True` |
| `src/agent_runtime/tools/files.py` | `edit_file()` 在 `ws.read_file(path)` **之前**调 `ws.check_writable(path)`（若存在），外部路径立即报 `path escapes the workspace`，而不是误导性的 `cannot read file`；更新 `read_file_spec` / `list_dir_spec` 的 `path` 描述（去掉“inside the workspace”），写工具描述不变 |
| `src/agent_runtime/tools/patch.py` | `apply_patch()` 同样在 `ws.read_file(path)` 前调 `ws.check_writable(path)` |
| `src/agent_runtime/tools/search.py` | 更新 `grep_search_spec` 的 `path` 描述（去掉“inside the workspace”） |

不动的边界：`read_output` 仍锁 `.outputs/`；`webui/workspace.py`（HTTP 文件浏览 / 编辑 API）
仍锁 workspace；`memory.py` 不动（memory 既要读也要写，保持现有“必须在 workspace 内”语义，
读放开不会让它自动受益）；`execution/harbor.py` 不动（后续弃用，且本身在容器内）。

风险：`grep_search` / `find_files` 若被传入过大外部目录（`/`、`~`）可能扫描偏慢，
目前靠 `SKIP_DIRS` + `max_results` 兜底，先观察；对外部署的只读场景应显式设
`AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0`。

---

## 9. 迁移步骤

1. **清理 diff**：把 `run.sh` 代理清理、`webui/server.py` 错误信息 cherry-pick 到
   `main`（或单独 PR），让 `feat/browser-tool` 只剩 browser 专属改动。
2. **独立安装自洽（P0，先做）**：不先修这一项，后面所有“装包验收”都跑不通。
   - `storage.sunagent_root()`：**单一用户目录，不做双态**（2026-12-03 修订，取代原双态规则）：
     - 默认 `~/.sunagent`，`SUNAGENT_ROOT` 是唯一开关（3.6.0 起不再读 `AGENT_RUNTIME_HOME`）；
     - 源码仓、wheel、git tag 三种安装态解析到同一路径：重建 venv 不会删掉运行状态，
       只读安装不会 `PermissionError`，仓库布局也不再是契约的一部分；
     - 两个子目录：`storage.state_dir()`＝`<root>/state`（sessions / traces / metrics /
       board / plugins），`storage.workspace_dir()`＝`<root>/workspace`（agent sandbox，
       含 `memory/`），**不再回落到进程 cwd**；
     - 测试：断言默认值等于 `~/.sunagent/state` / `~/.sunagent/workspace`，
       两者同父目录且 `state/` 不在 `workspace/` 内。
   - 内置 `harnesses/*.yaml` 纳入包资源（wheel 打包 + `importlib.resources` 读取），
     `REPO_HARNESSES_DIR` 仅作为源码仓回退；
   - `agent` 入口从根目录 `run_agent.py` 迁入 `agent_runtime` 包内（`[project.scripts]` 同步改）；
   - 明确 git tag / wheel 交付场景下 WebUI 前端产物的打包或启动前提（`webui/frontend/out`
     目前在 `.gitignore` 里，tag 安装后没有前端）；
   - 加一个打包 smoke 测试（§10.1）。
3. **读放开 + 写锁定（§8.6）**：改 `LocalWorkspace` / `runtime_config` / `trace` /
   `run_records` / 三个工具描述，补测试；默认行为变化写进 `AGENTS.md` 或 README 的边界说明。
4. **公开 runtime 引入接缝（纯增量，无行为变化）**：
   - 加 `plugins.py`（`Plugin` / `PluginContext` / `discover_plugins()`）、`storage.plugin_dir()`、
     harness / skills 多目录参数、`resolve_runtime_config()`；
   - `main` 上本来就没有 `browser`，所以**不需要移除** `builtin_tool_specs()` /
     `BUILTIN_TOOLS` 里的 `browser`；`browser` 的注册由 B 的 `BrowserPlugin` 提供；
   - 加 fake plugin 测试（monkeypatch `entry_points`），验证发现、过滤、失败隔离、重名策略；
   - `main` 的 `pyproject.toml` 改为 `3.5.0`；
   - 此时公开 runtime 测试全绿，但还没有 browser。
5. **新建私有 repo `sunagent-browser`**：从 `feat/browser-tool` 的 `d8e5d43` 复制 §7 的
   browser 资产（保留 provenance：初始 commit 写 "import browser from sunagent@d8e5d43"），
   `pyproject.toml` 依赖 `sunagent>=3.5.0,<4.0.0`（git tag `v3.5.0` 或本地 path），
   并用 `[project.scripts]` 暴露登录 / 自检命令。
6. **私有 repo 实现 `BrowserPlugin`**，跑通 `browser` 工具 + `social-v1` harness +
   两个 skill；按 §7.1 改写 playbook（命令名代替 `scripts/browser_login.py`，
   不再指导模型改包内文件）；私库测试断言 `browser` 在 registry 里。
7. **私有 repo CI**：`uv sync` 装公开 runtime 的某个 tag，跑自己的测试；
   runtime 更新时 bump 依赖版本，不拷贝代码。
8. **之后**：新插件（私有 CRM、私有消息工具等）复制同一套 `Plugin` 协议即可。

---

## 10. 测试策略

### 10.1 公开 runtime

- `tests/test_plugins.py`：
  - fake entry point 返回一个合法插件 → `discover_plugins()` 能拿到；
  - fake entry point 抛异常 → log + skip，其他插件仍加载；
  - `api_version` 不匹配 → skip；
  - `create_default_registry(plugins=[fake])` 的 schema 包含插件工具；
  - `enabled` 过滤对插件工具同样生效；
  - `builtin_tool_specs()` 不包含 `browser`；
  - 失败隔离：`tool_specs()` / `harness_dirs()` / `skills_dirs()` 抛异常 → 只丢该插件贡献，
    registry 与启动仍正常；返回非 `async` handler → 只 skip 该 spec；
  - 重名：插件工具与内置重名 → 内置胜出；两插件同名工具 → 按 entry point 名排序先注册者胜出；
  - `collect_plugin_dirs()`：`harness_dirs()` 抛异常 / 返回不存在的目录 → warning + skip，
    其他插件目录仍收集；`discover_plugins()` 结果按 `ep.name` 排序。
- `tests/tools/test_registry.py`：`BUILTIN_TOOLS` 去掉 `browser`。
- `tests/test_storage.py`：`plugin_dir("x")` 在 `state_dir()/plugins/x` 下；
  默认 `state_dir()` 是 `~/.sunagent/state`、`workspace_dir()` 是
  `~/.sunagent/workspace`，两者同父目录、`state/` 不在 `workspace/` 内，
  memory 在 `workspace/` 内可写、`state/traces/run-x.jsonl` 不可写。
- `tests/harness/test_list_harnesses.py`：`list_harnesses(extra_dirs=[tmp])` 能找到插件目录里的 yaml；
  多目录同名 `spec.id` 去重且本地优先；`extra_dirs=None` 自动合并已发现插件目录，`()` 关闭。
- `tests/harness/test_skills.py`：`resolve_skills(..., extra_dirs=[tmp])` 能找到插件目录里的 skill。
- `tests/execution/test_workspace.py` + `tests/tools/test_files.py` / `test_patch.py` / `test_search.py`：
  - 默认允许外部读（绝对路径与 `../`），外部写仍报 `path escapes the workspace`；
  - `allow_external_reads=False` 时外部读与列目录均报 `escapes`；
  - `edit_file` / `apply_patch` 对已存在的外部文件 fail-fast 报 `escapes`（不是 `cannot read file`）；
  - `read_file` / `list_dir` / `grep_search` / `find_files` 读外部路径成功。
- `tests/test_runtime_config.py` / `tests/test_trace.py`：`AGENT_RUNTIME_ALLOW_EXTERNAL_READS` 解析
  与 `run.config` 快照断言；`harness_dirs` / `skills_dirs` 默认 `None`（不是 `()`），
  `resolve_runtime_config()` 冻结为具体 `tuple`（无插件时 `()`）。
- 打包 smoke：`uv build` 后在临时 venv `pip install dist/*.whl`，断言 `agent --help` 可运行、
  `list_harnesses()` 含 `general-v1`、默认根目录是 `~/.sunagent` 且不在 `site-packages` 下。

### 10.2 私有 repo

- 搬过去的 browser 测试原样跑；
- 加一个 `test_plugin.py`：`BrowserPlugin().tool_specs(PluginContext(runtime=None, workspace=None,
  executor=None))` 返回 `browser` spec，`harness_dirs()` / `skills_dirs()` 指向包内目录；
- 加一个端到端 smoke：装好插件后 `create_default_registry()` 的 schema 含 `browser`；
- 加一个 playbook 静态检查：`SKILL.md` 不出现 `scripts/browser_login.py`，不指导修改
  `references/` 或 `SKILL.md` 自身。

### 10.3 验收标准

- 公开 repo：`uv run pytest -q` 全绿；不装私有包时 `pip install sunagent` 成功，
  `create_default_registry()` 不含 `browser`，webui 正常启动。
- 独立安装：从 wheel / git tag 装到干净 venv 后，`agent` 可运行、内置 harness 可见、
  `sunagent_root()` 不在 `site-packages` 下、webui 能启动（前端产物缺失时给出明确提示）。
- 文件边界：默认配置下模型可用 `read_file` 读工作区外文件，`write_file` / `edit_file` /
  `apply_patch` 对工作区外路径均立即报 `path escapes the workspace`；
  设 `AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0` 后读写全部回到严格隔离。
- 私有 repo：`uv run pytest -q` 全绿；装插件后 `browser` 工具可用，
  `social-v1` 出现在 harness 选择器，`x-playbook` 能被 `resolve_skills` 找到。
- 端到端：webui 选 `social-v1`，`browser` 工具可调用；不装插件时选不到
  `social-v1`，且不报错。
- 端到端（插件资产）：`social-v1` session 里模型能 `read_file` 读到插件包内
  `skills/x-playbook/references/selectors.json`，且对它 `write_file` 被拒。

---

## 11. 风险与边界

### 11.1 API 稳定性

插件依赖 `ToolSpec`、`ToolRegistry`、`RuntimeConfig`、`storage`、`harness` loader。
这些要标成 public（`__all__`、文档、语义化版本），否则 runtime 重构会悄悄破坏
私有插件。用 `PLUGIN_API_VERSION` 兜底。

### 11.2 harness / skills 发现

目前 `harnesses_dir()` 是 cwd 优先、repo 兜底；`skills_dir` 是单目录。
插件自带 harness / skill 必须支持多目录，这是本次唯一需要动 runtime 加载逻辑的地方。
搜索顺序保持"本地覆盖优先"，避免插件目录意外盖掉用户自己的同名文件；
跨多目录扫描后必须按 `spec.id` 去重（本地 > 插件 > 内置），否则选择器会出现重复条目。
`extra_dirs` 默认 `None`（自动合并插件目录），`()` 不扫插件目录（测试隔离，或组合根已冻结为
“无插件目录”），见 §8.4。

### 11.3 storage 安全属性

审计日志必须在 runtime root 下（模型不可写），这个属性要保留；
`plugin_dir("browser")` 仍返回 `state/plugins/<name>`（在 sandbox 外），语义不变。插件不得把审计日志写进
agent sandbox（`<root>/workspace`）。独立安装态下 runtime root 是用户数据目录（§9 步骤 2），
审计日志随之落位，仍不在 sandbox 内。

### 11.4 隐私 checklist

- 私有 repo 不要放 runtime 的 fork，只放 browser 专属代码；
- 公开 repo 的 `pyproject.toml` 不得出现 `sunagent-browser`（包括
  `optional-dependencies`）；
- `docs/social-automation-layering-plan.md` 搬走私库（含站点策略）；
- 私有 repo 的 CI 固定公开 runtime 的 tag，升级时显式 bump；
- 公开 repo 的测试不得依赖私有包。

### 11.5 独立安装（wheel / git tag）

“公开 runtime 可独立安装”是 §1.2 的目标，但当前实现仍强假设运行在源码仓目录中：

| 位置 | 现状 | 后果 |
|---|---|---|
| `storage.py` 曾用 `_PROJECT_ROOT = Path(__file__).resolve().parents[2]` 作默认根 | 装进 `site-packages` 后 `parents[2]` 是 `<venv>/lib/python3.12` | 未设 `SUNAGENT_ROOT` 时，会话 / trace / 审计日志写进 venv（重建即丢，或只读环境 `PermissionError`）。处理：默认改为 `~/.sunagent`，与安装态无关（§9 步骤 2） |
| `harness/loader.py` `REPO_HARNESSES_DIR` + wheel `packages` 不含根目录 `harnesses/` | 内置 `*.yaml` 未进 wheel | 装包后只剩 `baseline-v0`，`general-v1` / `coding-v1` 全部不可见 |
| `pyproject.toml` `agent = "run_agent:main"` | `run_agent.py` 未进 wheel | 装包后 `agent` 直接 `ModuleNotFoundError` |
| `webui/frontend/out` 在 `.gitignore` | git tag 安装不含前端产物 | 启动 webui 只看到 "frontend not built" |

处理见 §9 步骤 2。这一项不修，§10.3 的“装包验收”无法通过。

### 11.6 不要过度插件化

核心工具、harness 引擎、context 策略、providers、channels 都留在 runtime。
插件点只覆盖"需要 Python 代码的新工具 / 新执行器"。harness 和 skill 已经是数据
扩展点，不需要再包一层。

### 11.7 读放开的边界

“读放开”是**可用性**选择，不是安全边界：

- 写仍然锁在 `workspace.root`；审计日志 / 插件数据在 `state/`（模型不可写），memory 在 sandbox 内（`workspace/memory/`，模型可写）；
- 读放开后，模型能读到宿主机上进程可读的任何文件（包括 `.env`、`~/.ssh` 等），
  这是有意的取舍：插件资产在 `site-packages` 里，不放开就读不到；
- 对外部署 / 只读场景必须显式设 `AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0`，
  并在部署文档里写清楚；
- `grep_search` / `find_files` 对过大外部目录（`/`、`~`）可能扫描偏慢，
  靠 `SKIP_DIRS` + `max_results` 兜底，先观察，不提前做配额。

---

## 12 待决问题

1. **是否现在拆 `agent-runtime` core**：插件只依赖 `agent_runtime`，多装一个 webui
   不影响。等有"无 webui 的 VPS 部署"需求再拆。
2. **插件 conformance test**：是否在 runtime 提供一个
   `agent_runtime.plugins.check_plugin(plugin)`，让插件自测。可选。
3. **私有 repo 的依赖方式**：git tag、私有 PyPI、还是本地 path。建议 CI 用 git tag，
   本地开发用 `[tool.uv.sources]` 的 path + editable。

