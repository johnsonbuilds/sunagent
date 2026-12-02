# 上下文预算改为「模型窗口 × 70%」：实施方案

> 状态：**已实施并提交**（`d4829af`，后续 review 修复见下）。Step 1–6 全部落地，
> `uv run python -m pytest -q` 全绿（1028 passed / 71 subtests）。
> 本文档已按实施反馈修订 5 处不一致（§3 步骤与 §2 设计对齐、Step 1 补透传接线、
> `window_declared` 断链、§2.9 与 Step 2 第 7 项口径统一、§5 纳入 §3），
> 并按逐行 review 修正 3 处代码问题（§5.3 两把尺子、lazy factory 解析、
> 空 segment 保护）与 1 处边界（§2.9 的 `>` 与 anchor 口径）。
> 已按讨论修订：阈值 610k 确认；`context_budget` 弃用（单一真相源 = `model.json`
> 的 `context_window`）；摘要输入上限不引入比例系数，保持 150k + 窗口上界钳制。
> 新增 §2.7（明确不做的两项）、§2.8（视图生命周期）、§2.9（防抖现状确认）。
> **§2.4 已推翻初稿结论**：摘要**保持增量**，不改回全量——全量在第 2 次压缩就
> 超窗（§2.4.1 有推导）。本方案的价值集中在预算改造，不在摘要重写。
> 前置结论：`deepseekv4.1-flash` 实际上下文窗口为 **1M tokens**，
> `docs/llm-summary-frequency-plan.md:92` 记的「128k」是笔误，需一并修正。
> 旁证：`e9c7af5` 的 commit message 原文就是「context_budget 60000 tokens
> **for 1M-ctx models**」——代码作者当时按 1M 设计，是文档写错了。
> `context_budget: 60000` 是 Terminal-Bench 的**观测旋钮**（故意调小以便单任务
> 触发 ~3 次压缩），不是生产阈值，不能作为所有 harness 的默认值。

## 0. 一句话方案

把「压缩阈值」从手写魔数 `context_budget: 60000` 改为
`(context_window - max_output) × 0.7`，`context_window` 由 `model.json` 声明、
缺省 1M。

全仓只留**一个**策略常量 `CONTEXT_COMPACT_RATIO = 0.7`（`schema.py` 一处）；
`context_budget` 降级为**弃用的显式覆盖**（加载时告警），生产 harness 不再写它。

摘要机制**保持增量不变**（§2.4 推翻了初稿的「改回全量」），只做两处零风险简化。

---

## 1. 现状盘点（改动锚点）

| 关注点 | 位置 | 现状 |
|---|---|---|
| 模型目录 | `src/agent_runtime/model_catalog.py:56` `ModelEntry` | 字段只有 `id/label/base_url/api_key/model_id/echo_reasoning`，**无窗口概念** |
| 目录校验 | `model_catalog.py:143` `_entry_from_dict` | `allowed` 白名单硬编码，新增字段必须同步 |
| 预算默认值 | `src/agent_runtime/harness/schema.py:129` | `DEFAULT_CONTEXT_BUDGET = 60_000`（chars 语义遗留，现按 tokens 用）；改造后仅作弃用键的兜底常量 |
| 预算基因 | `schema.py:193` `ContextGenome.context_budget: int = DEFAULT_CONTEXT_BUDGET` | 非 Optional，无法表达「未设置」 |
| 基因解析 | `src/agent_runtime/harness/loader.py:207` `_context_genome` | `_check_keys` 白名单在 `:218` |
| 预算估值 | `src/agent_runtime/agent/context/budget.py` `ViewBudget.for_context` | 直接读 `context.context_budget` |
| 摘要实现 | `src/agent_runtime/agent/context/summary.py:250` `summarize_history` | 增量：`boundary` + `previous_summary` |
| 摘要 prompt 拼装 | `summary.py:174` `_generate_summary`，`:196-205` | `[system, previous_summary, history, instruction]` |
| 增量切分 | `summary.py:312-340` | `segment` / `novel` 零调用快路径（`preserve_pool` 已移除，见 `context-preserved-removal-plan.md`） |
| 覆盖边界 | `summary.py:128` `coverage_boundary` | 只服务增量 |
| 集成附录 | `summary.py:84` `SUMMARIZER_INTEGRATION_ADDENDUM` | 只服务增量 |
| 跨轮状态 | `src/agent_runtime/agent/turn_history.py:87-91`、`:196-206` | `Conversation.summary` / `summary_boundary` 播种与推进 |
| 会话持久化 | `webui/sessions.py:186`、`:493-498` | 落盘/恢复上面两个字段 |
| 组装点 | `src/agent_runtime/agent/loop.py:102-104` | `TurnHistory(...)` 构造，`echo_reasoning` 在此解析 |
| 摘要输入上限 | `schema.py:150` `DEFAULT_SUMMARIZER_INPUT_CAP_CHARS = 150_000` | 只在**重试**（attempt 2）时生效（`summary.py:355`）；150k 来自 TB-2.1 失败样本分布（p50 177k chars），是模型质量经验值，不是窗口值 |

---

## 2. 目标设计

### 2.1 模型窗口进 `model.json`

`ModelEntry` 新增两个字段，均为 `int | None`，`None` 表示「未声明」：

```python
context_window: int | None = None   # 总上下文窗口（tokens）
max_output: int | None = None       # 单次响应输出上限（tokens）
```

`model.json` 示例：

```json
{
  "id": "main",
  "label": "DeepSeek Flash",
  "base_url": "https://api.deepseek.com",
  "api_key": "${LLM_API_KEY}",
  "model_id": "deepseekv4.1-flash",
  "context_window": 1000000,
  "max_output": 128000
}
```

校验（`_entry_from_dict`）：正整数，`bool` 不算 `int`（沿用
`loader.py` 里 `isinstance(x, bool)` 的既有写法），`max_output < context_window`。

**为什么放 `model.json` 而不是 harness gene**：按
`docs/runtime-config-vs-harness-and-turn-assembly-1126.md:120` 的判据，
「模型窗口」是**端点事实**，不是可 A/B 的 agent 策略；写进 harness 会让
「同一 harness 换模型」时预算失真，破坏横向对比。

### 2.2 缺省值：1M / 128k，且必须可观测

新增 `src/agent_runtime/runtime_config.py` 里的解析器，**完全镜像
`resolve_echo_reasoning`（`:212`）的形态**，并把四个端点事实收成一个值对象：

```python
DEFAULT_CONTEXT_WINDOW = 1_000_000
DEFAULT_MAX_OUTPUT = 128_000

@dataclass(frozen=True)
class EndpointFacts:
    echo_reasoning: bool = False
    context_window: int = DEFAULT_CONTEXT_WINDOW
    max_output: int = DEFAULT_MAX_OUTPUT
    window_declared: bool = False

    @classmethod
    def resolve(cls, llm: Any | None) -> "EndpointFacts": ...
```

`resolve_context_window(llm) -> (window, max_output, declared)` 保留为薄封装
（`trace.py` / `harbor.py` / `webui/server.py` 仍用 `resolve_echo_reasoning`，
不扩散改动）。

**为什么是值对象而不是直接传 `llm`**：`TurnHistory` 从不调主模型，它只读这四个
标量；传 provider 会新增一个用不上的依赖，并把「组合根解析一次」下沉到深层。
四个标量又永远同源、同传，所以收成一个值对象，而不是四个参数。

- 有 `llm.context_window` 属性（provider 适配器从 `ModelEntry` 透出，形态同
  `providers/llm.py:314` 的 `echo_reasoning` property）→ 用它，`declared=True`。
- 否则 → `(1_000_000, 128_000, False)`，并在 `context.llm_summary.{error,
  invalid,yield}` 三个事件里都带 `window_declared=False`，让「默认 1M」在 trace
  里可见而不是静默（字段清单见 Step 3 第 4 项）。

> 缺省 1M 是**乐观假设**：真跑在 128k 端点上会先撞 400，再由既有的
> `shrink_view(0.7)` 硬门救回来（`turn_history.py:208`）。这条兜底必须保留，
> 见 §2.5。

### 2.3 预算推导

全仓只新增**一个**策略常量，与其它 `DEFAULT_*` 并列放在 `schema.py`：

```python
CONTEXT_COMPACT_RATIO = 0.7   # 可用窗口用到多满开始压缩；策略，不随模型变
```

推导（`ViewBudget.for_context` 内，唯一计算点）：

```
usable = context_window - max_output
limit  = context_budget if context_budget is not None      # 弃用的显式覆盖
         else int(usable * CONTEXT_COMPACT_RATIO)
```

- 1M / 128k / 0.7 → `usable = 872_000`，`limit = 610_400`。
- 128k / 16k / 0.7 → `usable = 112_000`，`limit = 78_400`。

**为什么还要一个硬编码的 0.7**：`context_window` 回答「模型有多大」，0.7 回答
「用到多满开始压缩」，两者不是同一个量——前者随模型变，后者是全局策略。所以
硬编码只剩这一个数、只出现在 `schema.py` 一处，不再有「每个 harness 一份
60000」的重复。想改成 700k 就把它调 0.8（→ 697_600），不动任何配置。

**为什么减 `max_output`**：不减的话 128k 模型在 89.6k 输入 + 128k 输出时必然
超窗。1M 场景下 700k 与 610k 都安全，但公式必须对小窗口也成立，否则「默认 1M」
一旦落到小模型上就是错的。

**0.7 是刻意的保守值**：它让触发点落在 ≈61% 窗口（1M/128k 下 610_400）。保守的
原因是 `_view_size` 没有 tokenizer，只能靠 provider 回传的 anchor 外推，误差远大于
真实 tokenizer；不要为了「压得更满」把它调到 0.85 以上。

**`context_budget` 弃用（保留为逃生舱）**：单一真相源是 `model.json` 的
`context_window`；`context_budget` 不再是「默认值」，只在显式设置时覆盖推导结果：

- `ContextGenome.context_budget` 默认改 `None`（`schema.py:193`）。
- `loader.py:240` 仍接受该键，但 `logger.warning` 一条
  `context.context_budget is deprecated; declare context_window in model.json`。
- 生产 harness 全部删掉该键（Step 5）；只有 benchmark 观测旋钮
  （`terminal-v1.yaml`）保留，注释里写明这是逃生舱用法。
- 显式覆盖时公式整段跳过，所以 `context_budget: 60000` 与
  `max_output: 128000` 不会互相打架，不存在「窗口减输出为负」的边界。

### 2.4 摘要输入：**必须保持增量**（全量在第 2 次压缩就超窗）

> 本节推翻了本文初稿的结论。初稿主张「改回全量摘要」，理由是「增量只为省成本，
> 而缓存能抵消成本」。**这个理由不成立**：增量不是为了省成本，是为了让摘要输入
> 有界。下面是推导。

#### 2.4.1 全量摘要在第 2 次压缩就放不下

设阈值 `L = 610_400`，窗口 `W = 1_000_000`，`max_output = 128_000`。
压缩后视图缩到 `S ≈ 20_000`（`leading + summary + tail`）。
视图要重新长到 `L` 才能触发下一次压缩，所以每次压缩之间新增 `L - S` 个 token。

| 压缩次数 | 全量 history 大小 | 加 `max_output` 后 | 是否超窗 |
|---|---|---|---|
| 1 | 610_400 | 738_400 | ✅ 放得下 |
| 2 | 1_200_800 | 1_328_800 | ❌ 超 328_800 |
| 3 | 1_791_200 | 1_919_200 | ❌ 超 919_200 |

**全量摘要只能成功一次。** 第二次压缩时 summarizer 的输入是 1.2M tokens，
provider 直接 400。而 `summarize_history` 的异常处理是
`return compact_observations(...)`（`summary.py:398`）——于是第 2 次及以后的
压缩**全部静默退化成确定性折叠**，摘要彻底失效。

这不是「成本高一点」的问题，是**功能失效**。

#### 2.4.2 阈值越低，全量能撑的次数越多，但都不够

| 阈值 `L` | 全量可支撑的压缩次数 | 第 N+1 次时的 history |
|---|---|---|
| 610_400 | 1 | 1.2M |
| 400_000 | 2 | 1.16M |
| 300_000 | 3 | 1.14M |
| 200_000 | 4 | 920k |
| 100_000 | 10 | 900k |

要让全量撑住 10 次压缩，阈值必须降到 100k——正好回到今天被诟病的 60k 量级。
**「610k 阈值」和「全量摘要」在数学上互斥。**

#### 2.4.3 为什么增量是有界的

增量只读 `messages[boundary:tail_start]`（上次摘要覆盖点之后、verbatim 尾巴之前），
这个区间的大小天然 ≤ 两次压缩之间的新增量 ≈ `L - S`，与历史总长无关。
所以无论压缩多少次，summarizer 输入恒在 `L` 量级以内。

**`boundary` 和 `previous_summary` 不是历史包袱，是「输入有界」的实现手段。**
`6513b7a` 的注释说得很清楚：persisted boundary 必须是 `tail_start` 而非
`len(messages)`，否则 tail 滑出窗口时会静默丢消息——这是有界性带来的真实约束，
不是可以删掉的复杂度。

#### 2.4.4 缓存与有界性互斥

| 方案 | 摘要输入 | 有界 | 缓存 |
|---|---|---|---|
| 全量 | `messages[starts[0]:tail_start]` | ❌ 随历史线性增长 | ✅ 前缀稳定 |
| 增量（现状） | `previous_summary + messages[boundary:tail_start]` | ✅ 恒 ≤ L | ❌ `previous_summary` 每次都变 |

缓存命中的前提是「前缀逐字节相同」。全量的前缀是原始消息（稳定），增量的前缀
含 `previous_summary`（每次都变）。**要缓存就得读全量，读全量就无界。**
这是硬约束，不是实现缺陷。

要让「全量」也有界，只有一条路：让摘要结果**替换掉原文**（持久化 checkpoint，
`conversation.messages` 不再保留原文），那样「全量」= 当前视图全量，天然有界。
那是架构级改动，不在本次范围。本方案不动 `conversation.messages` 的原文语义，
所以「全量」= 无界，**只能读增量，缓存 miss 只能接受**。

#### 2.4.5 结论：保留增量，只做两处简化

既然增量是必需的，本方案对 `summary.py` 的改动收缩为**两处**（外加一个只确认、
不改代码的前提）：

1. **`SUMMARIZER_INTEGRATION_ADDENDUM` 折进 `SUMMARIZER_SYSTEM`**。
   现状是「有 previous_summary 时把 addendum 拼到 instruction 末尾」
   （`summary.py:194-195`），导致 instruction 有两种形态。折进 system 后
   instruction 恒为常量，少一个分支。

2. **删 `novel` 过滤与零调用快路径**（`summary.py:340-350`）。
   它只在「segment 里全是已保留的 user 消息」时省一次调用，代价是一个额外分支。
   删掉后逻辑线性化。省下的调用极少（segment 为空本身罕见）。

   > **实施修正**：初稿还写了「删掉后 `preserve_pool = segment`」，**这是错的**。
   > 快照是摘要文本，不是逐字记录，所以上一次压缩保留的 user 消息**不在**快照里；
   > 一旦 `preserve_pool` 只扫 segment，这些消息在第二次压缩时会被静默丢弃
   > （`test_verbatim_users_survive_a_second_compaction` 就是守这个的）。
   > 因此 `preserve_pool` **继续扫全历史**，只删 `novel` 分支。
   >
   > **另一处实施修正（review 后）**：删 `novel` 时不能连带删掉**空 segment 保护**。
   > `len(starts) <= tail_rounds` 或 `boundary >= tail_start` 时 `segment == []`，
   > 把空列表发给摘要器等于让它凭空编造状态。保留 `if not segment:`：有
   > `previous_summary` 就组装 `leading + [summary_msg] + tail` 返回，
   > 没有就 `return messages`。这与「删 `novel`」不冲突：`novel` 空但 segment 非空
   > 时仍然会调摘要器。
   >
   > **后续变更（已实施）**：`preserve_pool` 与 `preserved` 已整体移除，
   > 视图改为 `leading + [summary] + tail`，tail 起点回退到当前 turn 的 user 消息。
   > 详见 `docs/context-preserved-removal-plan.md`。

**只确认、不改代码**：`SUMMARIZER_SYSTEM` 已经是常量（`summary.py:44` 附近）。
只要 `previous_summary` 参与输入，它就必须排在 history 之前（否则 summarizer
会把它当成待摘要的内容），所以缓存 miss 无法避免。能做的是让 `[system]`
这一段稳定命中——它本来就稳定，故本项仅作前提记录，不计入改动。

**保留不动**：`boundary`、`previous_summary`、`coverage_boundary`、
`_tail_start`、跨轮持久化。这些是有界性的实现，不是包袱。

#### 2.4.6 净效果

| 项 | 变化 |
|---|---|
| 摘要输入 | 不变（增量） |
| 摘要输入有界性 | 不变（恒 ≤ L） |
| 缓存 | 不变（miss，但 system 段稳定） |
| `summary.py` 分支数 | −1（addendum 分支、novel 分支） |
| 代码行数 | 约 −40（不是初稿说的 −180） |

**本方案的主要价值回到 §2.1–2.3 的预算改造**（窗口 × 70%），而不是摘要重写。

### 2.5 明确保留的复杂度（不是增量的锅，别一起删）

| 保留项 | 理由 |
|---|---|
| `boundary` / `previous_summary` / `coverage_boundary` | **摘要输入有界性的实现**（§2.4.3），删了第 2 次压缩就超窗 |
| `Conversation.summary` / `summary_boundary` 跨轮持久化 | 同上；`6513b7a` 的注释说明 persisted boundary 必须是 `tail_start` 而非 `len(messages)`，否则 tail 滑出窗口时静默丢消息 |
| `leading`（system + round 0）不动 | 锚定任务，且让请求前缀跨压缩稳定 |
| `preserved`（user 消息 verbatim） | **已移除**（`docs/context-preserved-removal-plan.md`）：连续 user 消息且顺序错位；职责由「tail 从当前 turn 的 user 消息开始」接管 |
| `tail`（最近 `summary_tail_rounds` 轮 verbatim） | tool_call/tool_result 不能切一半 |
| `_validate_summary` 四段校验 + 重试 1 次 | 实测模型不听话：`6f72e05` 记录 3/6 次返回不可用 snapshot |
| 失败 → `compact_observations` 兜底 | 摘要失败不能中断 turn |
| `summary_max_tokens` 硬上限 | 是安全边界不是写作目标 |
| `_view_size` 的 anchor 外推 | 无 tokenizer，只能靠 provider 回传的 billed tokens 自校准 |
| 400 硬门 + `shrink_view(0.7)` | 估算必然有误差；缺省 1M 落到小窗口时这是唯一兜底 |
| `echo_reasoning` 策略 | reasoning 是否上线决定算不算，直接影响阈值 |
| `retrieval_exempt_tools` | 只作用于 `compact_observations`，与摘要无关 |

### 2.6 摘要输入上限：保持 150k，只加窗口上界钳制

先纠正一个前提：`DEFAULT_SUMMARIZER_INPUT_CAP_CHARS` **不是常态阈值**，它只在
**重试**（attempt 2）时生效（`summary.py:355-365`）：attempt 1 永远读完整
segment，只有 attempt 1 返回空/跑格式时才折叠重试。所以它不影响正常路径的
覆盖度，只决定「重试时把输入压到多小」。

它的取值依据是**模型质量**而非窗口：TB-2.1 的失败样本输入 p50 177k / max 548k
chars，150k 是「模型还能稳定产出合规 snapshot」的经验上界。窗口从 128k 变成 1M
不改变这个上界，所以**不跟着窗口放大**。

唯一要补的是「不能超上下文窗口」这条硬约束：

```python
cap_chars = min(DEFAULT_SUMMARIZER_INPUT_CAP_CHARS, budget_chars)
```

`budget_chars = limit_tokens × ViewBudget.chars_per_token`（anchor 校准值，缺省
4.0；`budget_unit == "chars"` 时 `budget_chars = limit`）。1M 下
`budget_chars ≈ 2.44M`，`min` 取 150k，行为与今天一致；小窗口下
（128k/16k → 78_400 tokens ≈ 313k chars）仍取 150k，也不会超窗。

> 严格说这条钳制是双保险：summarizer 就是主模型（`loop.py:70` 同一个 provider），
> 而 segment 长度天然 ≤ `limit`，本来就不会超窗。加 `min` 是为了让「cap 不可能
> 大于窗口」成为代码里的不变量，而不是靠推理成立。

不新增基因、不新增比例参数。

### 2.7 明确不做的两项

两条替代做法在讨论中否决过，记下来避免实施时重新引入：

| 不做 | 理由 |
|---|---|
| 「摘要请求本身也放不下」时的多级降级（逐级裁剪 transcript 到只剩 omitting） | sunagent 的 `compact_observations` 兜底已覆盖同一场景，且更简单：失败就确定性折叠，不中断 turn |
| 后台预摘要（压缩前先算好摘要、下一轮换入） | 需要跨 turn 的后台任务，与当前 turn-local 架构冲突；本方案用 §2.8 的「turn 内持续、跨 turn 重建」视图生命周期替代 |

### 2.8 视图生命周期：turn 内持续，跨 turn 重建

这一点容易误解，先钉死（`loop.py:102`、`turn_history.py:83-91`）：

| 范围 | 行为 |
|---|---|
| **turn 内** | `self.view` 持续存活。首次超阈值压缩后，view 与 `messages` 分叉（view 带摘要、messages 是原文）；之后每轮 `append` 同时进 `messages` 和 view，直到 view 再次超阈值触发第二次压缩 |
| **跨 turn** | `TurnHistory` **每 turn 重建**（`loop.py:102`）。`self.view = list(conversation.messages)` —— **全量原文，不带摘要**。跨 turn 只持久化两个标量：`conversation.summary`（摘要文本）和 `conversation.summary_boundary`（覆盖到哪） |

所以新 turn 开始时：

- 若全量原文**未超阈值** → view 就是全量原文，**摘要不参与**（旧摘要只是躺在
  `conversation.summary` 里，不发出去）。
- 若全量原文**超阈值** → 首次 `refresh_view` 用 `boundary` + `previous_summary`
  重新摘要，view 变成 `leading + [summary] + tail`。

**这解释了为什么 `boundary` 必须持久化**（`6513b7a`）：新 turn 重建 view 时，
摘要要能接上上次的覆盖点，否则每 turn 都从 0 重摘全量——那正是 §2.4.1 的超窗路径。

**对 §2.4 的补充**：全量摘要在「单 turn 内第 2 次压缩」就超窗；跨 turn 更糟——
第 2 个 turn 的首次压缩如果从 `starts[0]` 读全量，输入就是「turn 1 全部 + turn 2 新增」，
比单 turn 场景更大。增量 + 持久化 boundary 是唯一能同时满足「跨 turn 接续」和
「输入有界」的方案。

### 2.9 防抖：sunagent 现在没有，本方案也不引入（但要知道边界）

**确认：sunagent 里没有任何防抖机制。** `grep cooldown|hysteresis|compact_target|
just_compacted|last_compact` 在 `src/` 下零命中。`refresh_view` →
`apply_context_strategy`（`view.py:79`）只有一条判断：

```python
if definition.budget_gated and gate_budget.size(working) <= gate_budget.limit:
    return working          # 没超就原样返回
# 超了就压，压完是什么就是什么，没有「压到目标水位」这一步
```

`docs/llm-summary-frequency-plan.md:56` 提过 `compact_target_chars`（默认
`0.7 × context_budget`），但**代码里不存在**，是没落地的提案。

**但 sunagent 有隐式回滞**：压缩后视图 ≈
`leading + summary(≤4k) + tail(2 轮)`，远小于 `limit`；
之后每轮 `append` 只加一条消息，要重新长到 `limit` 需要很多轮。所以「压完马上
又超」只在**压缩结果本身仍 ≥ limit** 时发生，不是常态。

**610k 让这个风险变小，不是变大**：60k 时压缩后视图可能占掉大半预算（大 system
prompt + 大首轮），余量小；610k 时同样的 `leading` 只占几个百分点，余量大得多。
所以本方案**降低**了抖动概率。

**唯一真实的死循环路径**（今天就有，改完仍在）：`leading`（system + round 0）
或 `tail` 本身就超过阈值 → 压完仍超 → 下一轮再压 → 无限。60k 下这很现实，
610k 下几乎不可能。

**建议加一道廉价保险**（Step 2 第 7 项，约 10 行）。状态转移必须定准，否则会
误伤正常的高频压缩：

- `_compacted_at_size: int | None` 存的是**压缩前**的视图尺寸（`compacted_from`），
  不是压缩后的。
- 只在「压缩后仍 `> limit`」时才写入它；压缩成功降到 `limit` 及以下时置 `None`。
  这样「压得动」的压缩永远不会留下状态。
- 判断时机在**调用策略之前**（`refresh_view` 开头）：若
  `_compacted_at_size is not None and size > limit and size >= _compacted_at_size`，
  说明上次从同样大的视图压过、压完仍超阈值，而视图又长回了那个尺寸——再压一次
  只会重写同一个超标的 `leading`/`tail`，于是跳过压缩并打
  `context.compaction.stalled`（字段 `size` / `limit` / `previous_size`），交给
  400 硬门兜底。
- 门限用**严格 `>`**：`view.py` 是 `size <= limit` 就跳过压缩，恰好等于 `limit`
  时根本不会压，不能报「停滞」。
- 压缩后复测必须用**同一把尺子**：`self._budget(context, self._usage_anchor)`。
  视图变了时 anchor 已被清空（等价于 `None`），视图没变时则保持原 anchor；
  写成 `None` 会在 anchor 比 4 chars/token 更密时误判成「已降到 limit 以下」。
- `force_budget is not None`（400 硬门）时**不跳过**：那条路径必须尝试收缩。

它只在「压了也没用」时停手，不会误伤正常的高频压缩。

---

## 3. 实施步骤

五个可独立验证的提交（Step 4 已取消，Step 6 为 §5 追加方案），顺序不可颠倒
（后一步依赖前一步的类型）。

### Step 1 — 模型窗口进目录（无行为变化）

1. `model_catalog.py:56` `ModelEntry` 加 `context_window` / `max_output`。
2. `model_catalog.py:143` `_entry_from_dict`：`allowed` 加两个键；校验正整数、
   `max_output < context_window`。
3. `providers/llm.py`：`__init__` 加 `context_window` / `max_output` 参数，
   加同名只读 property（形态照抄 `:314` 的 `echo_reasoning`）。
4. `runtime_config.py`：加 `DEFAULT_CONTEXT_WINDOW` / `DEFAULT_MAX_OUTPUT` /
   `resolve_context_window`，加进 `__all__`。
5. `model.json`：给 `main` 补 `context_window: 1000000`、`max_output: 128000`。
6. **透传接线**（漏了这步，`model.json` 的声明永远到不了 `llm`，运行时一直走
   缺省 1M）：实例化 `OpenAICompatibleLLM` 时把目录字段传进去。生产路径是
   `webui/turn_context.py:75` `resolve_turn`：
   `OpenAICompatibleLLM(config=runtime, echo_reasoning=entry.echo_reasoning,
   context_window=entry.context_window, max_output=entry.max_output)`。
   `run_agent.py:50` 与 `integrations/harbor.py:58` 不经目录，保持不传（走缺省，
   由 `window_declared=False` 在 trace 里暴露）。

验证：`pytest tests/test_model_catalog.py`。

### Step 2 — 预算由窗口推导

1. `schema.py:129`：新增 `CONTEXT_COMPACT_RATIO = 0.7`；`DEFAULT_CONTEXT_BUDGET`
   保留（仅作弃用键的兜底常量，不再进 `ContextGenome` 默认值）；
   `ContextGenome.context_budget` 默认改 `None`。
2. `loader.py:207` `_context_genome`：`context_budget` 改为「缺省 None，给了才
   校验正整数」，并在给了的时候 `logger.warning` 弃用提示。
3. `metrics.py` `ViewBudget.for_context`：新增 `context_window` / `max_output` /
   `window_declared` 关键字参数，按 §2.3 公式算 `limit`；`context.context_budget`
   非 None 时优先（`source="explicit"`，否则 `source="window"`）。三个来源字段
   存在 `ViewBudget` 上，供 Step 3 的 trace 事件读取。
4. `turn_history.py`：`__init__` 收**一个值对象** `endpoint: EndpointFacts`
   （不是四个标量，也不是主 `llm`——它从不调主模型，拿 provider 只会多一个
   用不上的依赖）；`_budget()` 把 `endpoint` 的四个字段传进
   `ViewBudget.for_context`。
5. `loop.py:102-104`：`TurnHistory(..., endpoint=EndpointFacts.resolve(self.llm))`
   ——解析仍在组合根做一次，`loop.py` 不再 import 两个 `resolve_*`。
6. `view.py:23` `apply_context_strategy`：`:68-69` 的 `budget is None` 兜底
   （`ViewBudget.for_context(context)`）需要窗口才能算。两条路：
   (a) 从 `**options` 取 `context_window` / `max_output` 传进 `for_context`；
   (b) 删掉兜底，把 `budget` 收成必填。
   **推荐 (b)**——`TurnHistory` 是唯一生产调用方（`turn_history.py:121`），
   测试直接传 `ViewBudget` 更明确，也避免「窗口」从两个入口渗进 view 层。
7. 防抖保险（§2.9）：`TurnHistory` 加 `_compacted_at_size: int | None`，存
   **压缩前**尺寸，且只在「压缩后仍 `> limit`」时写入、降到 `limit` 及以下时置
   `None`；`refresh_view` 在调用策略前判断「上次压完仍超阈值且尺寸没降」→ 直接
   返回当前 view 并打 `context.compaction.stalled` 事件（字段：`size`、`limit`、
   `previous_size`）；`force_budget` 非 None 时不跳过。约 10 行，无新基因。
   两处边界必须与 `view.py` 对齐：门限用**严格 `>`**（`view.py` 是
   `size <= limit` 就跳过压缩，恰好等于 `limit` 不算超），且压缩后复测用
   **同一把尺子**（`self._budget(context, self._usage_anchor)`，不是 `None`）。

验证：`pytest tests/agent/test_context_gates.py -k ViewBudget`。

### Step 3 — 摘要机制：两处简化 + cap 参数与 trace 字段（**不删增量**）

**3a 两处零风险简化**（对应 §2.4.5）：

1. `summary.py:84` `SUMMARIZER_INTEGRATION_ADDENDUM` 折进 `SUMMARIZER_SYSTEM`，
   删掉 `:194-195` 的「有 previous_summary 时拼 addendum」分支。
   效果：instruction 恒为常量，少一个分支。
2. `summary.py:340-350`：删 `novel` 过滤与零调用快路径。
   效果：逻辑线性化，少一个分支。**`preserve_pool` 已整体移除**（见
   `docs/context-preserved-removal-plan.md`）。

**3b 两处配套改动**（不属于简化，随 §2.6 与 §4 观测点一起落地）：

3. `summary.py:355` 折叠重试的触发条件改用 §2.6 的 `cap_chars`：
   `summarize_history` 新增参数 `summarizer_input_cap_chars: int | None = None`，
   None 时回落到模块常量 `DEFAULT_SUMMARIZER_INPUT_CAP_CHARS`（保持现有测试兼容）；
   调用方（`strategies.py`）传入 `min(DEFAULT_SUMMARIZER_INPUT_CAP_CHARS, budget_chars)`。
   `:355` 与 `:358` 两处引用改为读该参数。
4. trace 事件：`context.llm_summary.{error,invalid,yield}` 加
   `context_window` / `budget_limit` / `budget_source`（`"window"` / `"explicit"`）/
   `window_declared` 四个字段。**`boundary` 字段保留**。

**不动**：`boundary`、`previous_summary`、`coverage_boundary`、`_tail_start`、
`Conversation.summary` / `summary_boundary` 跨轮持久化、`webui/sessions.py` 的
落盘与恢复。这些是「摘要输入有界」的实现（§2.4.3），删了第 2 次压缩就超窗。

验证：`pytest tests/agent/test_context_gates.py`。Step 3 本身不引入预期失败；
但 §5.4 要改的两个 `summary_reasoning_effort` 默认值断言（`"none"` → `"low"`）
属于 Step 6，在 Step 6 落地前这两个测试仍按 `"none"` 通过。

### Step 4 — （已取消）

初稿的「删除增量状态」整步作废。`Conversation.summary` / `summary_boundary`
保留，`webui/sessions.py` 不动，`BoundaryChaseTests` / `CrossTurnSummaryTests`
保留。

### Step 5 — harness 与文档

1. `harnesses/{coding-v2,general-v2,readonly-v2}.yaml`：删 `context_budget: 60000`
   （走窗口推导）。
2. `harnesses/{coding-v1,general-v1,readonly-v1,evaluation-v1}.yaml`：同样删掉，
   减少误导（`turn_fold` 策略本就不读预算）。
3. `harnesses/terminal-v1.yaml`：**保留** `context_budget: 60000`，加注释
   `# 弃用键的逃生舱用法：benchmark 观测旋钮，故意调小以便单任务触发多次压缩`。
   这是生产 harness 中唯一保留该键的地方；`harnesses/archived/*` 是历史记录，
   原样保留（不参与生产解析，也不回改）。
4. `docs/llm-summary-frequency-plan.md:92`：把「128k 上下文（非 100 万）」改为
   「1M 上下文」，并注明该处原为笔误；同时说明 60k 是观测旋钮。
5. `docs/runtime-config-vs-harness-and-turn-assembly-1126.md`：在 §1 判据表补一行
   「模型窗口 → `model.json`（端点事实）；压缩比例 → `schema.py` 常量（全局策略）」。

验证：`pytest tests/agent/test_context_gates.py -k TB4Harness`；`python -m agent_runtime.harness` 类加载自检（若存在）。

### Step 6 — 摘要器 thinking 与思考强度（§5 追加方案）

1. `providers/factory.py:24` `_cached_summarizer`：`echo_reasoning=False` → `True`，
   并把 `:22-23` 的注释改写为「摘要器以 low 强度思考，且需要主循环的 thinking
   作为输入」（原注释「pin it off」与改动矛盾）。
2. `webui/turn_context.py:44` `_summarizer_factory`：同样 `False` → `True`，注释
   同步改写。**这是第二处构造摘要器的地方，§5.1 初稿漏了它**。
3. `harness/schema.py:145` `DEFAULT_SUMMARY_REASONING_EFFORT`：`"none"` → `"low"`。
4. §5.3 字符统计口径：`summarize_history` 新增 `summarizer_echo_reasoning: bool |
   None = None` 参数作为显式覆盖；未给时**先解析摘要器**
   （`_resolve_summarizer(llm)`，lazy factory 只构建一次并复用给两次 attempt），
   再从该实例读 `echo_reasoning`。**不能**在 `strategies.py` 里
   `getattr(request.summarizer, "echo_reasoning", None)`：生产路径传的是 factory
   函数，永远返回 `None`。
5. §5.4 `_validate_summary` 补 `finish_reason == "length"` 拒绝：摘要器开 low
   思考后 thinking 与正文共用 `max_tokens`，被截断的摘要仍可能通过字符数校验。
   签名加 `finish_reason: str | None = None`，`summarize_history` 传入
   `last_finish_reason`。
6. §5.4 测试与注释：`tests/agent/test_context_gates.py:1097-1104`、
   `tests/agent/test_context.py:503-510` 的 `"none"` 断言改 `"low"`（测试名同步
   改名 `..._defaults_to_low`）。

验证：`pytest tests/agent/test_context.py tests/agent/test_context_gates.py`。

---

## 4. 待观测点

结论已在 §2 推导过，不再重复验证。落地后只需盯这几个 trace 指标：

| 观测点 | 事件 / 字段 | 期望 | 不达标时看哪里 |
|---|---|---|---|
| 压缩频次 | `context.llm_summary.yield` 计数 | 同批 terminal-bench 任务从 3~18 次降到 0~1 次 | 仍偏高 → `CONTEXT_COMPACT_RATIO` 取值偏保守（§2.3） |
| 摘要合规率 | `context.llm_summary.invalid` / `yield` | < 5%（现状 trial-2 是 34/40 静默回退） | cap 150k 已是兜底（§2.6）；若仍高，再把 attempt 1 也改成先折叠 |
| 摘要输入规模 | `summarizer_input_chars` / `summarizer_input_chars_capped` | 前者恒 ≤ `L` 换算值，不随任务时长增长 | 若增长 → `boundary` 没推进，查跨轮快照的 `summary_boundary` |
| 输入被折叠率 | `input_capped` | 偶发 | 成为常态 → 考虑「segment 超 cap 时先折叠再发 attempt 1」 |
| 摘要被截断 | attempt 1 的 `finish_reason == "length"` | 0（Step 6 已让 `_validate_summary` 拒绝它） | 说明 150k 输入仍撑爆 4096 输出，需降 cap（§2.6） |
| 缺省窗口告警 | `window_declared=false` | 生产 harness 上为 0 | 给对应模型补 `model.json` 的 `context_window` |
| 压缩停滞 | `context.compaction.stalled` | 0（610k 下余量 ~560k） | 出现即说明该 harness 的 `leading`/`tail` 自身超阈值，交 400 硬门 |

以上都从单次 run 的 trace 就能读到，不需要专门跑对照实验。

---

## 5. 摘要器 thinking 与思考强度（2026-11 补充）

> 本节是**追加方案**，与 §2.4「摘要保持增量」不冲突：增量决定「读哪段」，
> 本节决定「读到的 thinking 要不要发、摘要器自己要不要思考」。实施步骤见 Step 6。

### 5.1 两处改动

| # | 改动 | 位置 | 现状 → 目标 |
|---|---|---|---|
| 1 | 摘要器回放 thinking | `providers/factory.py:24` `_cached_summarizer` | `echo_reasoning=False` → `True` |
| 1b | 摘要器回放 thinking（WebUI 路径） | `webui/turn_context.py:44` `_summarizer_factory` | `echo_reasoning=False` → `True` |
| 2 | 摘要器思考强度 | `harness/schema.py:145` `DEFAULT_SUMMARY_REASONING_EFFORT` | `"none"` → `"low"` |

> 改动 1 有**两处**构造点：`providers/factory.py` 是 agent 层的默认工厂，
> `webui/turn_context.py` 是 WebUI 每 turn 自建的工厂。只改前者，WebUI 跑起来
> 仍然不回放 thinking。

改动 1 的效果：`_generate_summary` 把 segment 交给 `model.chat()` 后，
`_project_messages_for_wire(messages, echo=True)` **不再** `pop("reasoning_content")`
（`providers/llm.py:262-273`），主循环 assistant 的 thinking 作为摘要器输入保留；
纯 thinking 轮次也不会再被替换成 `"(reasoning omitted)"`。

改动 2 的效果：`_generate_summary` 把 `reasoning_effort="low"` 放进
`request_kwargs`（`summary.py:207-210`），provider 的 `chat()` 用
`kwargs.setdefault("reasoning_effort", ...)` 不会覆盖它（`providers/llm.py:335-337`），
所以摘要器自己以 low 强度思考。

### 5.2 参数怎么传（已实测 OpenRouter + DeepSeek 官方端点）

实测脚本：`.scripts/0106.py`（DeepSeek 直连）、`.scripts/0107.py`（OpenRouter 直连）、
`.scripts/0109.py` / `.scripts/0112.py`（走 `OpenAICompatibleLLM.chat` 全链路）。

| 端点 | 模型 | 传参 | 结果 |
|---|---|---|---|
| DeepSeek 官方 `https://api.deepseek.com` | `deepseek-flash` | `reasoning_effort: "low"` | 200，`reasoning_content` 非空，`completion_tokens_details.reasoning_tokens=60` |
| DeepSeek 官方 | `deepseek-flash` | `reasoning_effort: "none"` | 200，`reasoning_content=""`，`reasoning_tokens=None`（确认 none 是真正的关闭） |
| OpenRouter `https://openrouter.ai/api/v1` | `deepseek/deepseek-v4.1-flash-1017` | `reasoning_effort: "low"` | 200，返回 `reasoning` 字段（非 `reasoning_content`），`reasoning_tokens=52` |
| OpenRouter | 同上 | `reasoning: {"effort": "low"}` | 200，同样生效（OpenRouter 原生写法，二选一即可） |
| 两端 | 同上 | 输入 assistant 消息带 `reasoning_content` + `tool_calls` | 200 接受，不报 400 |

结论：

- **统一用顶层 `reasoning_effort: "low"` 即可**，DeepSeek 与 OpenRouter 都接受；
  不需要为 OpenRouter 单独拼 `reasoning: {effort: ...}`。
- 响应字段名不统一：DeepSeek 是 `reasoning_content`，OpenRouter 是 `reasoning`。
  `providers/llm.py:108-116` 的 `_reasoning_text` 已同时读两者（还有
  `reasoning_details`），所以 `_SummaryCall.reasoning_chars` 在两端都能拿到值。
- 输入回放 `reasoning_content` 两端都接受，改动 1 不会引入 400。

### 5.3 上面说的「口径不一致」是否顺带修了

**没有完全修，只修了一半。**

`summarize_history` 里 `count = echo_reasoning`（`summary.py:286`）取的是
**主模型**的回放策略（`ViewBudget.echo_reasoning` ← `resolve_echo_reasoning(self.llm)`，
`agent/loop.py:104`），而 `full_input_chars = total_chars(summarizer_input, count)`
（`summary.py:352`）用它来算摘要输入字符数。

- 改动前：摘要器 `echo=False`，`count` 却按主模型（echo 家族=True）算 → **高估**。
- 改动后：摘要器 `echo=True`，若主模型也是 echo 家族（默认同模型）→ `count=True`
  → 与摘要器一致，**这一半修好了**。
- 但若主模型是 OpenAI 这类不回放的端点（`echo=False`），摘要器仍是 `echo=True`
  → 摘要器输入含 reasoning，`count=False` → **少算**。

所以彻底修法不是靠这两处改动，而是把**摘要器输入**的统计改成摘要器自己的回放
策略（`summarizer.echo_reasoning`，或 `summarize_history` 新增一个
`summarizer_echo_reasoning` 参数），而不是复用主模型的 `echo_reasoning`。

> **实施修正（review 后）**：不能把 `count` 整体换掉。`summarize_history` 里有
> **两把尺子**：
> - **主模型**（`echo_reasoning`）：`_view_size(messages, ...) <= budget` 的视图
>   门限，以及失败/无效后 `compact_observations(messages, ...)` 的兜底折叠；
> - **摘要器**（`summarizer_count`）：`total_chars(summarizer_input, ...)`、
>   `summarizer_input_chars_capped`，以及 attempt 2 对 `summarizer_input` 的折叠。
>
> 初版把两者合成一个 `count`，主模型 `echo=True` + 摘要器 `echo=False` 时会让
> 视图门限按摘要器口径判定「未超限」而直接返回未压缩的 `messages`。
> 另外 `summarizer_count` 必须从**解析后的 provider 实例**读：生产路径传的是
> lazy factory，`getattr(factory, "echo_reasoning", None)` 永远是 `None`。

### 5.4 连带影响（实施时同步改）

- `tests/agent/test_context_gates.py:1097-1099`
  `test_summary_reasoning_effort_defaults_to_none` 断言 `"none"`，需改为 `"low"`；
  `:1101-1104` 的「absent key keeps default」同理。
- `tests/agent/test_context.py:503-510` `test_summary_reasoning_effort_defaults_to_none`
  同样断言 `"none"`，需同步。
- `providers/factory.py:22-23` 的注释「reasoning-effort "none" call ... pin it off」
  与改动 1 矛盾，需改写为「摘要器以 low 强度思考，且需要主循环的 thinking 作为输入」。
- `_validate_summary`（`summary.py:231-247`）只按 `content` 字符数校验
  `summary_max_tokens * 6`，不检查 `finish_reason`；摘要器开 low 思考后
  thinking 与正文共用 `max_tokens=4096`，被截断的摘要仍可能通过校验。
  建议同时补 `finish_reason == "length"` 的拒绝（独立小改动，可后置）。
