# 上下文预算改为「模型窗口 × 70%」：实施方案

> 状态：待实施（本文只描述方案，未改代码）
> 已按讨论修订：阈值 610k 确认；`context_budget` 弃用（单一真相源 = `model.json`
> 的 `context_window`）；摘要输入上限不引入比例系数，保持 150k + 窗口上界钳制。
> 新增 §2.7（opencode 参考实现）、§2.8（视图生命周期）、§2.9（防抖现状确认）。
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
| 预算估值 | `src/agent_runtime/agent/context/metrics.py` `ViewBudget.for_context` | 直接读 `context.context_budget` |
| 摘要实现 | `src/agent_runtime/agent/context/summary.py:250` `summarize_history` | 增量：`boundary` + `previous_summary` |
| 摘要 prompt 拼装 | `summary.py:174` `_generate_summary`，`:196-205` | `[system, previous_summary, history, instruction]` |
| 增量切分 | `summary.py:312-340` | `segment` / `preserve_pool` / `novel` 零调用快路径 |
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
`resolve_echo_reasoning`（`:212`）的形态**：

```python
DEFAULT_CONTEXT_WINDOW = 1_000_000
DEFAULT_MAX_OUTPUT = 128_000

def resolve_context_window(llm: Any | None) -> tuple[int, int, bool]:
    """(context_window, max_output, declared) —— declared=False 表示走了缺省。"""
```

- 有 `llm.context_window` 属性（provider 适配器从 `ModelEntry` 透出，形态同
  `providers/llm.py:314` 的 `echo_reasoning` property）→ 用它，`declared=True`。
- 否则 → `(1_000_000, 128_000, False)`，并在 `context.llm_summary.yield`
  事件里带 `window_declared=False`，让「默认 1M」在 trace 里可见而不是静默。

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
压缩后视图缩到 `S ≈ 20_000`（`leading + summary + preserved + tail`）。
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

opencode 之所以能两者兼得，是因为它的 checkpoint 是**持久化会话结构**——原文
被摘要替换掉了，所以「全量」指的是「当前视图全量」，天然有界。sunagent 的
`conversation.messages` 保留原文，所以「全量」= 无界。**架构不同，不能照搬。**

#### 2.4.5 结论：保留增量，只做三处简化

既然增量是必需的，本方案对 `summary.py` 的改动收缩为：

1. **确认 `SUMMARIZER_SYSTEM` 是常量**（它已经是，`summary.py:44` 附近）。
   只要 `previous_summary` 参与输入，它就必须排在 history 之前（否则 summarizer
   会把它当成待摘要的内容），所以缓存 miss 无法避免。能做的是让
   `[system]` 这一段稳定命中——它本来就稳定，**本项无需改动，只是确认**。

2. **`SUMMARIZER_INTEGRATION_ADDENDUM` 折进 `SUMMARIZER_SYSTEM`**。
   现状是「有 previous_summary 时把 addendum 拼到 instruction 末尾」
   （`summary.py:194-195`），导致 instruction 有两种形态。折进 system 后
   instruction 恒为常量，少一个分支。

3. **删 `novel` 过滤与零调用快路径**（`summary.py:340-350`）。
   它只在「segment 里全是已保留的 user 消息」时省一次调用，代价是一个额外分支
   和 `preserve_pool` 与 `segment` 的分离。删掉后 `preserve_pool = segment`，
   逻辑线性化。省下的调用极少（segment 为空本身罕见）。

**保留不动**：`boundary`、`previous_summary`、`coverage_boundary`、
`_tail_start`、跨轮持久化。这些是有界性的实现，不是包袱。

#### 2.4.6 净效果

| 项 | 变化 |
|---|---|
| 摘要输入 | 不变（增量） |
| 摘要输入有界性 | 不变（恒 ≤ L） |
| 缓存 | 不变（miss，但 system 段稳定） |
| `summary.py` 分支数 | −2（addendum 分支、novel 分支） |
| 代码行数 | 约 −40（不是初稿说的 −180） |

**本方案的主要价值回到 §2.1–2.3 的预算改造**（窗口 × 70%），而不是摘要重写。

### 2.5 明确保留的复杂度（不是增量的锅，别一起删）

| 保留项 | 理由 |
|---|---|
| `boundary` / `previous_summary` / `coverage_boundary` | **摘要输入有界性的实现**（§2.4.3），删了第 2 次压缩就超窗 |
| `Conversation.summary` / `summary_boundary` 跨轮持久化 | 同上；`6513b7a` 的注释说明 persisted boundary 必须是 `tail_start` 而非 `len(messages)`，否则 tail 滑出窗口时静默丢消息 |
| `leading`（system + round 0）不动 | 锚定任务，且让请求前缀跨压缩稳定 |
| `preserved`（user 消息 verbatim） | 用户消息是意图的权威记录，不能被改写；与摘要方式正交 |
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

### 2.7 参考实现：opencode 怎么限制摘要输入（`/root/opencode-src`）

`packages/core/src/session/compaction.ts` 有完整的一套，**全部由窗口推导，没有一个
固定 chars 常量**。可借鉴的六层：

| 机制 | 位置 | 做法 |
|---|---|---|
| 触发天花板 | `calculateCeiling`（`:1163`） | `window - max(floor(15% × window), 16_000)`（`RESERVE_SHARE=0.15`、`RESERVE_MIN=16_000`，16k 仅在 `window >= 32_000` 时生效）；注释说明余量用来「吸收一次大跳变，让整段对话原样发出并复用缓存」 |
| 摘要请求上限 | `summaryRoom`（`:1177`） | `inputWindow - min(16_000, output)`，即给摘要输出至少留 16k；**没有固定 chars 上限** |
| 输入超限时降级 | `flattenAndDropOldest`（`:654`） | 按 `TRANSCRIPT_LEVELS = [0, OUTPUTS_CLIPPED, OUTPUTS_REMOVED, USER_ONLY, OMITTED]` **逐级、从最老开始**缩短；所有 exchange 都到某一级后才整体丢弃；最新 exchange 永不丢 |
| verbatim 尾巴 | `splitConversation(messages, keep)`（`:1014`） | `keep: 15_000` **tokens**（不是轮数），且起点对齐到 user 消息，保证 tool_call/result 不拆开 |
| 溢出重试 | `SHRINK_STEPS = [0.85, 0.7, 0.5, 0.35]`（`:127`） | 每次「too long」后按首次被拒尺寸的比例重试 |
| 未知窗口 | `UNKNOWN_WINDOW = 200_000`（`:137`） | 模型没声明窗口时的假设值（比 sunagent 拟用的 1M 保守得多） |
| 摘要输出下限 | `SUMMARY_OUTPUT_FLOOR = 32_000`（`:139`） | 摘要至少给 32k 输出空间 |

**最值得抄的一条**（`:455-470` 注释原文）：

> The model is sent the whole conversation, including the tail kept beside the summary,
> then the summary prompt. **Keeping the normal request's prefix intact lets the summary
> reuse its prompt cache:**
> `[system][S1 + "E9 E10"][E11 … E18][E19][prompt]`

这直接印证了缓存论证。而且它揭示了关键一点：**opencode 的摘要输入是
「整个当前对话」，不是 delta**。注释里的演进是

```
first:  [E1 … E8][E9 E10]                →  [S1 + "E9 E10"]
again:  [S1 + "E9 E10"][E11 … E18][E19]  →  [S2 + "E19"]   S2 covers the whole current conversation
```

第二次摘要的输入是 `S1 + E9…E19` 全部，不是 `E11…E19` 的增量。`S1` 作为一条普通
user 消息留在**对话里的自然位置**，所以前缀 `[system][S1…][E11…]` 与主请求完全
一致 → 缓存命中。

**但 opencode 的「全量」是有界的**：它的 checkpoint 是持久化会话结构，原文已被
`S1` 替换掉，所以「全量」= 当前视图全量，大小恒 ≤ 窗口。sunagent 的
`conversation.messages` 保留原文，所以「全量」= 无界（§2.4.1）。

三种做法对比：

| 做法 | 摘要输入 | 有界 | 缓存 | 早期内容 |
|---|---|---|---|---|
| sunagent 现状 | `previous_summary + delta` | ✅ | ❌ 全 miss | 摘要的摘要 |
| opencode | `S1 + 后续全部`（S1 在自然位置） | ✅ | ✅ 命中 | 摘要的摘要 |
| 全量（初稿方案，已否决） | `starts[0]` 起原始消息全部 | ❌ 第 2 次就超窗 | ✅ 命中 | 原文 |
| **本方案** | `previous_summary + delta`（不变） | ✅ | ❌ miss | 摘要的摘要 |

**本方案在摘要机制上不向 opencode 靠拢**，因为靠拢需要把原文替换掉（持久化
checkpoint），那是架构级改动，不在本次范围。本方案只改预算来源。

**唯一可借鉴的缓存优化**：opencode 把 `S1` 放在自然位置而不是前置。sunagent
做不到——`previous_summary` 必须排在 history 之前，否则 summarizer 会把它当成
待摘要内容。所以缓存 miss 是结构性的，接受它。

**不抄的部分**：`flattenAndDropOldest` 的五级降级。它是为「摘要请求本身也放不下」
设计的，sunagent 的 `compact_observations` 兜底已经覆盖同一场景，且更简单。
`PRECOMPUTE_LEAD` 的后台预摘要也不抄——它需要跨 turn 的后台任务，与当前
turn-local 架构冲突。

**一个数值对比值得注意**：opencode 的触发点是 `window - 15%`（≈85% 窗口），
本方案是 `(window - max_output) × 0.7`（≈61% 窗口）。sunagent 更保守，因为
`_view_size` 没有 tokenizer、只能靠 anchor 外推，误差比 opencode 的
`Token.estimate` 大。这个保守度是刻意的，不要为了「对齐 opencode」而调高。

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
  重新摘要，view 变成 `leading + [summary] + preserved + tail`。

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

opencode 有四道**显式**防抖，sunagent 一道都没有：

| opencode | 作用 |
|---|---|
| `due()` 的 one-shot guard（`:440-444`） | `if (last?.type === "compaction" && last.status === "completed") return false` —— 刚压完先让 runner 用新视图重建请求 |
| `keep: 15_000` tokens | 尾巴按 token 封顶，压缩后视图有界 |
| `PRECOMPUTED_TAIL_SHARE = 0.4`（`:169`） | 换入的摘要旁边保留的 verbatim 尾巴最多占预算 40%，注释明说「so the next cycle keeps room」；尾巴更长时改为从头摘要 |
| `RESERVE_SHARE/RESERVE_MIN` 的余量 | 注释明说「absorbs a large step past the trigger」 |

**但 sunagent 有隐式回滞**：压缩后视图 ≈
`leading + summary(≤4k) + preserved(≤8k chars) + tail(2 轮)`，远小于 `limit`；
之后每轮 `append` 只加一条消息，要重新长到 `limit` 需要很多轮。所以「压完马上
又超」只在**压缩结果本身仍 ≥ limit** 时发生，不是常态。

**610k 让这个风险变小，不是变大**：60k 时压缩后视图可能占掉大半预算（大 system
prompt + 大首轮），余量小；610k 时同样的 `leading` 只占几个百分点，余量大得多。
所以本方案**降低**了抖动概率。

**唯一真实的死循环路径**（今天就有，改完仍在）：`leading`（system + round 0）
或 `tail` 本身就超过阈值 → 压完仍超 → 下一轮再压 → 无限。60k 下这很现实，
610k 下几乎不可能。

**建议加一道廉价保险**（Step 2 第 7 项，约 10 行）：`TurnHistory` 记
`_compacted_at_size`，若本次压缩后 `size(view) >= limit` 且
`size(view) >= _compacted_at_size`（压不动了），则跳过压缩并打
`context.compaction.stalled` 事件，交给 400 硬门兜底。这比 opencode 的
one-shot guard 更精确——它只在「压了也没用」时停手，不会误伤正常的高频压缩。

---

## 3. 实施步骤

四个可独立验证的提交（Step 4 已取消），顺序不可颠倒（后一步依赖前一步的类型）。

### Step 1 — 模型窗口进目录（无行为变化）

1. `model_catalog.py:56` `ModelEntry` 加 `context_window` / `max_output`。
2. `model_catalog.py:143` `_entry_from_dict`：`allowed` 加两个键；校验正整数、
   `max_output < context_window`。
3. `providers/llm.py`：`__init__` 加 `context_window` / `max_output` 参数，
   加同名只读 property（形态照抄 `:314` 的 `echo_reasoning`）。
4. `runtime_config.py`：加 `DEFAULT_CONTEXT_WINDOW` / `DEFAULT_MAX_OUTPUT` /
   `resolve_context_window`，加进 `__all__`。
5. `model.json`：给 `main` 补 `context_window: 1000000`、`max_output: 128000`。

验证：`pytest tests/test_model_catalog.py`；新增用例见 §4。

### Step 2 — 预算由窗口推导

1. `schema.py:129`：新增 `CONTEXT_COMPACT_RATIO = 0.7`；`DEFAULT_CONTEXT_BUDGET`
   保留（仅作弃用键的兜底常量，不再进 `ContextGenome` 默认值）；
   `ContextGenome.context_budget` 默认改 `None`。
2. `loader.py:207` `_context_genome`：`context_budget` 改为「缺省 None，给了才
   校验正整数」，并在给了的时候 `logger.warning` 弃用提示。
3. `metrics.py` `ViewBudget.for_context`：新增 `context_window` / `max_output`
   关键字参数，按 §2.3 公式算 `limit`；`context.context_budget` 非 None 时优先。
4. `turn_history.py`：`__init__` 加 `context_window` / `max_output` 参数；
   `_budget()` 把两者传进 `ViewBudget.for_context`。
5. `loop.py:102-104`：`TurnHistory(...)` 传
   `*resolve_context_window(self.llm)` 的前两项。
6. `view.py:23` `apply_context_strategy`：`:68-69` 的 `budget is None` 兜底
   （`ViewBudget.for_context(context)`）需要窗口才能算。两条路：
   (a) 从 `**options` 取 `context_window` / `max_output` 传进 `for_context`；
   (b) 删掉兜底，把 `budget` 收成必填。
   **推荐 (b)**——`TurnHistory` 是唯一生产调用方（`turn_history.py:121`），
   测试直接传 `ViewBudget` 更明确，也避免「窗口」从两个入口渗进 view 层。
7. 防抖保险（§2.9）：`TurnHistory` 加 `_compacted_at_size: int | None`；
   `refresh_view` 在调用策略前判断「上次压完仍超阈值且尺寸没降」→ 直接返回
   当前 view 并打 `context.compaction.stalled` 事件（字段：`size`、`limit`、
   `previous_size`）。约 10 行，无新基因。

验证：新增 `ContextWindowBudgetTests`（§4）；`pytest tests/agent/test_context_gates.py -k ViewBudget`。

### Step 3 — 摘要机制：只做两处零风险简化（**不删增量**）

1. `summary.py:84` `SUMMARIZER_INTEGRATION_ADDENDUM` 折进 `SUMMARIZER_SYSTEM`，
   删掉 `:194-195` 的「有 previous_summary 时拼 addendum」分支。
   效果：instruction 恒为常量，少一个分支。
2. `summary.py:340-350`：删 `novel` 过滤与零调用快路径，`preserve_pool = segment`。
   效果：逻辑线性化，少一个分支。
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

验证：`pytest tests/agent/test_context_gates.py`（应全绿，无预期失败）。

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
   这是全仓唯一保留该键的地方。
4. `docs/llm-summary-frequency-plan.md:92`：把「128k 上下文（非 100 万）」改为
   「1M 上下文」，并注明该处原为笔误；同时说明 60k 是观测旋钮。
5. `docs/runtime-config-vs-harness-and-turn-assembly-1126.md`：在 §1 判据表补一行
   「模型窗口 → `model.json`（端点事实）；压缩比例 → `schema.py` 常量（全局策略）」。

验证：`pytest tests/agent/test_context_gates.py -k TB4Harness`；`python -m agent_runtime.harness` 类加载自检（若存在）。

---

## 4. 测试改动清单

`tests/agent/test_context_gates.py`（1178 行）：

| 类 | 行 | 处置 |
|---|---|---|
| `ViewSizeTests` | 103 | 保留 |
| `ViewBudgetTests` | 133 | 改：`for_context` 新增窗口参数 |
| `UserPreservationTests` | 170 | 保留 |
| `IncrementalSummaryTests` | 273 | 保留（增量机制不变） |
| `HardGateRecoveryTests` | 319 | 保留 |
| `TurnHistoryAnchorTests` | 396 | 保留（`_summary_boundary` 不变） |
| `RetrievalExemptionTests` | 417 | 保留 |
| `PromptForwardingTests` | 475 | 保留 |
| `SummaryCoverageTests` | 485 | 保留（`coverage_boundary` 不变） |
| `StreamUsageTests` | 522 | 保留 |
| `OverflowClassifierTests` | 542 | 保留 |
| `AnchorLifecycleTests` | 562 | 保留 |
| `ForceBudgetTests` | 610 | 保留 |
| `SummarizerObservabilityTests` | 628 | 改：事件字段加 `budget_source` / `window_declared`（`boundary` 保留） |
| `BoundaryChaseTests` | 840 | 保留（增量机制不变） |
| `CrossTurnSummaryTests` | 918 | 保留（跨轮持久化不变） |
| `ContextWindowHardGateLoopTests` | 1018 | 保留（缺省 1M 落到小窗口时靠它兜底） |
| `TB4HarnessTests` | 1071 | 改：`context_budget` 默认变 None |
| `SummarizerOutputBudgetTests` | 1133 | 保留 |

新增：

- `ContextWindowBudgetTests`：`(1M,128k)→610_400`、`(128k,16k)→78_400`、
  显式 `context_budget` 覆盖生效且优先于公式、`max_output >= context_window` 被拒。
- `SummarizerCapTests`：`cap_chars = min(150_000, budget_chars)`；1M 下取 150k，
  小窗口下取 `budget_chars`。
- `ModelCatalogContextWindowTests`（`tests/test_model_catalog.py`）：
  缺省为 `None`、正整数校验、`max_output >= context_window` 被拒、
  `test_unknown_keys_are_rejected`（`:115`）的 `allowed` 集合同步。
- `ResolveContextWindowTests`：有属性→`declared=True`；无属性→`(1M,128k,False)`。
- `CompactionStalledTests`（§2.9）：`leading` 本身超阈值时，第二次 `refresh_view`
  不再调用 summarizer（`llm.calls` 保持 1），且发出 `context.compaction.stalled`。

`tests/webui/test_turn_context.py`：无 `summary_boundary` 断言（已 grep），Step 3 后跑一遍即可。

---

## 5. 风险与验证

| 风险 | 影响 | 缓解 |
|---|---|---|
| **大输入产出不合规摘要** | TB-2.1 实测 p50 177k / max 548k chars 输入开始返回空/跑格式 snapshot。增量下 segment 恒 ≤ `L`，但 610k 阈值下 segment 可达 ~590k tokens（≈2.4M chars），是经验上界的 16 倍 → 重试路径可能变成常态（多一次 LLM 调用，且覆盖度掉到 150k） | cap 保持 150k（§2.6，不随窗口放大，因为它是模型质量上界）；**上线前必须实测**：跑 3~5 个长任务，统计 `context.llm_summary.invalid` 与 `input_capped` 事件率；若 `input_capped` 成为常态，再考虑「segment 超 cap 时先折叠再发 attempt 1」 |
| 缺省 1M 落到小窗口端点 | 首次请求 400 | `shrink_view(0.7)` 硬门（`turn_history.py:208`）+ `ContextWindowHardGateLoopTests` 覆盖；`window_declared=False` 在 trace 里可见 |
| 摘要成本 | 每次压缩 ~590k 输入（增量，非全量） | 压缩次数从 3~18 降到 0~1，总成本下降；缓存 miss 但只影响 summarizer 一次调用 |
| `_view_size` 无 anchor 时按 4 c/t 估算 | 610k 预算下误差可达 ±300k tokens | 硬门兜底；anchor 在首次响应后即校准 |
| **压缩后仍超阈值 → 反复压缩** | 今天就有（无任何防抖，§2.9）；610k 下余量 ~560k，概率远低于 60k | `context.compaction.stalled` 保险（Step 2 第 7 项）；`leading`/`tail` 本身超阈值时停手，交 400 硬门 |

**上线前必做的实测**（Step 3 完成后、Step 5 之前）：

1. 单任务压缩次数：对比 60k 与 610k 在 `terminal-bench` 同一批任务上的
   `context.llm_summary.yield` 计数，确认从 3~18 次降到 0~1 次。
2. 摘要合规率：`context.llm_summary.invalid` / `yield` 比值，目标 < 5%
   （现状 trial-2 是 34/40 静默回退，见 `e9c7af5`）。
3. 摘要输入规模：`context.llm_summary.yield` 的 `input_chars` 应恒 ≤ `L` 换算值，
   不随任务时长增长（验证增量有界性）。

---

## 6. 回滚

Step 1、2 与 Step 3 相互独立：

- 只回滚 Step 3（恢复摘要原状）：`git revert` 一个提交即可。
- 只回滚 Step 2（恢复固定预算）：把 `ContextGenome.context_budget` 默认值改回
  `60_000` 并删掉 `CONTEXT_COMPACT_RATIO` 分支即可——`context_budget` 的显式
  覆盖语义保证这条路径始终可用，不需要动 harness。

---

## 7. 预期净变化

| 项 | 变化 |
|---|---|
| `agent/context/` + `turn_history.py` | 约 −40 行（addendum 分支、novel 分支） |
| `Conversation` 字段 | 不变 |
| `ContextGenome` 基因 | +0；`context_budget` 默认改 `None` 并弃用（保留为逃生舱） |
| 新增策略常量 | +1（`CONTEXT_COMPACT_RATIO = 0.7`，`schema.py` 一处） |
| `ModelEntry` 字段 | +2（`context_window` / `max_output`） |
| 测试 | +5 个类（无删除） |
| harness 里的魔数 | 7 处 `context_budget: 60000` 消失，仅 `terminal-v1.yaml` 1 处保留并加注释 |

---

## 8. 摘要器 thinking 与思考强度（2026-11 补充）

> 本节是**追加方案**，与 §2.4「摘要保持增量」不冲突：增量决定「读哪段」，
> 本节决定「读到的 thinking 要不要发、摘要器自己要不要思考」。仍未改代码。

### 8.1 两处改动

| # | 改动 | 位置 | 现状 → 目标 |
|---|---|---|---|
| 1 | 摘要器回放 thinking | `providers/factory.py:24` `_cached_summarizer` | `echo_reasoning=False` → `True` |
| 2 | 摘要器思考强度 | `harness/schema.py:145` `DEFAULT_SUMMARY_REASONING_EFFORT` | `"none"` → `"low"` |

改动 1 的效果：`_generate_summary` 把 segment 交给 `model.chat()` 后，
`_project_messages_for_wire(messages, echo=True)` **不再** `pop("reasoning_content")`
（`providers/llm.py:262-273`），主循环 assistant 的 thinking 作为摘要器输入保留；
纯 thinking 轮次也不会再被替换成 `"(reasoning omitted)"`。

改动 2 的效果：`_generate_summary` 把 `reasoning_effort="low"` 放进
`request_kwargs`（`summary.py:207-210`），provider 的 `chat()` 用
`kwargs.setdefault("reasoning_effort", ...)` 不会覆盖它（`providers/llm.py:335-337`），
所以摘要器自己以 low 强度思考。

### 8.2 参数怎么传（已实测 OpenRouter + DeepSeek 官方端点）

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

### 8.3 上面说的「口径不一致」是否顺带修了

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

所以彻底修法不是靠这两处改动，而是把 `count` 改成**摘要器自己的**回放策略
（`summarizer.echo_reasoning`，或 `summarize_history` 新增一个
`summarizer_echo_reasoning` 参数），而不是复用主模型的 `echo_reasoning`。
建议与 §8.1 一起做，否则「主模型 OpenAI + 摘要器 deepseek」的组合会漏算。

### 8.4 连带影响（实施时同步改）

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
