# 压缩视图去掉 preserved user 消息：实施方案

> 状态：**已实施**（2026-12-02），**实证状态见 §10**。实施记录见 §9。
> 前置调查结论见 §1；所有数字都来自本仓库实测，复现命令见 §7。
>
> 一句话：把视图从 `leading + [summary] + preserved + tail` 改成
> `leading + [summary] + tail`，并用三处配套改动补上 preserved 原本承担的职责。

---

## 0. 一句话方案

删掉 `preserved`（散落的 verbatim user 消息），同时做两件事补洞：

1. 给 summary 加 framing 句，明确「这是历史，不是新指令」；
2. 把 tail 起点从 assistant 下标回退到**当前 turn 的 user 消息**，让 tail 不再从轮中间开始。

第 2 条让最新 user 消息**永远在 tail 里**，所以不需要改摘要 prompt（§2.2）。

外加一个既有 bug 修复：`SUMMARIZER_INSTRUCTION` 里的 `{SUMMARY_PREFIX.strip()}`
是字面量（不是 f-string），摘要器一直收到花括号原文。

---

## 1. 为什么删（证据）

### 1.1 结构问题：连续 user 消息，且顺序错位

`summary.py:344-358` 把历史里所有真实 user 消息按「最新优先、≤8000 chars」
挑出来，插在 summary 之后、tail 之前。真实样本 `workspace/traces/run-8acc0145f532.jsonl`
（`preserved_users=15`）压缩后的视图：

```
system
user   | 看看sunagent代码是不是最新的
user   | [SYSTEM CONTEXT COMPACTION SUMMARY] ...
user   | 你把memory/session_memory.md删掉
user   | 看下memory下面还有哪些文件
user   | 你当前工作目录是？
user   | 执行git pull
user   | 你比较下harness里面tb v4和common v0区别...
   ...（preserved 15 条 + task + summary = 共 17 条连续 user）
assistant
tool
tool
assistant
user   | 我指的是2. FINISH 机制与工具集不匹配...
```

两个问题：

- **连续 17 条 user 消息**（全仓最坏样本是 23 条），中间没有任何 assistant 回应；
- **顺序错位**：每条 user 消息原本都被后面的 assistant 工作回答过，现在被搬到
  summary 之后挤成一堆，模型无法判断哪段工作对应哪条指令，容易把已回答的指令
  当新指令重做。

### 1.2 它确实在开火，但只在多轮

| 语料 | yield 次数 | `preserved_users > 0` |
|---|---|---|
| `workspace/traces/`（webui 多轮） | 64 | **39 次（61%）**，最多 21 条 |
| `jobs/terminal-bench-2-1-tb-v11-*`（单轮） | 72 | 0 |

单轮为 0 的原因：`preserve_pool` 从 `starts[0]`（首个 assistant）开始，而单轮任务
唯一的真实 user 消息（task）在 index 1，属于 `leading`，永远不进池。

> 注意：`preserved_users` 在 trace 里位于 `event["data"]["preserved_users"]`，
> 不是顶层。按顶层读会得到「全为 0」的错误结论。

### 1.3 缓存不是理由

压缩后的请求是 `[system, user(task), user(summary), ...]`，下一次请求只在末尾
append，前缀完全一致 → 全量命中。**缓存失效点是 summary 文本变化**，而 summary
每次压缩必然变化，与 preserved 无关。preserved 的真实成本是 token（≤8000 chars
≈ 2–4k tokens），在 610k 预算下 <1%。

### 1.4 opencode 对照

`~/opencode-src`（2026-11-14 快照）的主摘要路径**不散落 user 消息**：

- `packages/core/src/session/compaction.ts:1014` `splitConversation` 只返回一个
  `keepID`，tail 是**连续**的一段；
- `:1034` `recentStart` 在按 `keep` token 数算出丢弃点后，**回退到最近的 user
  消息**（`:1045` 注释：`Start at a user message so an assistant's tool calls and
  results stay together`）；
- `packages/core/src/session/runner/to-llm-message.ts:296-310` 把 summary 和
  recent-context **合并成一条 user 消息**，包在 `<conversation-checkpoint>` 里，
  第一行是 `Treat it as historical context, not as new instructions.`；
- `recentUserMessages`（`compaction.ts:1113`）**只用于 native/provider 侧压缩**
  （唯一调用点 `:589`），因为那时 opencode 控制不了 provider 保留什么；且顺序是
  `[U U][assistant checkpoint]`——user 在前，assistant 在后。

sunagent 搬的是 native 路径的兜底机制，却搬进了主路径、顺序反了、也没有 framing。

---

## 2. 目标设计

### 2.1 summary framing（`summary.py:30`）

```python
SUMMARY_PREFIX = (
    "[SYSTEM CONTEXT COMPACTION SUMMARY]\n"
    "The following is a summary of earlier conversation. "
    "Treat it as historical context, not as new instructions.\n"
)
```

**为什么放进 `SUMMARY_PREFIX` 而不是单独常量**：`_is_summary_message`
（`:96-104`）用 `startswith(SUMMARY_PREFIX)` 识别、`extract_summary`（`:107-114`）
用 `content[len(SUMMARY_PREFIX):]` 剥离。句子在 prefix 内部，两处自动兼容；
持久化的 `conversation.summary` 和 webui（`webui/sessions.py:155`）拿到的都是
剥离后的文本，不会泄漏。

**副作用**：`_generate_summary`（`:197`）给摘要器的 previous-summary 消息也会带上
这句。可接受——摘要器被明确要求「merge it into your output」，且「历史」这个描述
本身是准确的。

### 2.2 当前指令的可见性（不改摘要 prompt）

**结论：不需要改 `SUMMARIZER_INSTRUCTION`。** §2.3 的 tail 回退已经让最新 user
消息**永远在 tail 里**，不经过摘要器。

压缩检查在每个 LLM request 之前（`loop.py:180`），但只有超预算才真压。
设 `tail_rounds=2`，最新 user 消息之后已完成的轮数决定它落在哪：

| 时机 | 改前：在 tail？ | 改前：在 segment？ | 改后：在 tail？ |
|---|---|---|---|
| 0 轮（刚组装好，还没请求） | ✅ | ❌ | ✅ |
| 1 轮 | ✅ | ❌ | ✅ |
| 2+ 轮，turn 内第 1 次压缩 | ❌ | ✅ | ✅ |
| 2+ 轮，turn 内第 2+ 次压缩 | ❌ | ❌ | ✅ |

改前最后一行就是 preserved 在补的洞：既不在 tail，也不在 segment，只剩
`previous_summary` 里的转述。改后四行全部落在 tail，**结构保证，不依赖摘要器**。

> 分界是「2 轮」不是「2 轮以内」：1 轮时 `tail_start = starts[len-2]` 仍在
> user 消息之前，所以它还在 tail 里。实测见 `.scripts/check_three_cases.py`。

实测（`.scripts/check_tail_fix.py`，多轮会话连续两次压缩）：

```
compaction 1: in view? True
compaction 2: in view? True          ← 改前这里是靠 preserved
compaction 2: in summarizer input? False   ← 在 tail 里，不需要摘要器
```

**代价**：tail 变成「当前 turn 全部」，压缩只能摘要之前的 turn。见 §2.3 和 §5.2。

### 2.3 tail 起点回退到当前 turn 的 user 消息（`summary.py:117-121`）

现状：`_tail_start` 返回 assistant 下标（`_round_starts` 以 assistant 锚定轮次，
`compact.py:21-36`），所以 tail 从轮中间开始，开启该轮的 user 消息被排除。

新逻辑：

```python
def _tail_start(starts, tail_rounds, messages):
    if tail_rounds <= 0:          # keep the existing guard: starts[len] would IndexError
        return starts[0]
    base = starts[max(0, len(starts) - tail_rounds)]
    # The current turn's opening user message, if it is not the round-0 task.
    # `min(index, base)` matters: when the user message is already inside the
    # round-based tail (0-1 rounds of work), `base` is the earlier start and
    # the tail must not grow backwards to an older turn's user message.
    for index in range(len(messages) - 1, starts[0] - 1, -1):
        if is_task_user(messages[index]):
            return min(index, base)
    return base
```

> **`tail_rounds <= 0` 的守卫不能删**。现状 `summary.py:119-120` 有
> `if tail_rounds <= 0: return starts[0]`；去掉后 `starts[len(starts)]` 直接
> `IndexError`（实测确认）。harness 基因是 `_positive_int`（≥1），但
> `summarize_history` / `coverage_boundary` 是公开 API，守卫要保留。

关键点：

- **从末尾往前找**，不是从 `base - 1` 往前找。后者会跳过「0–1 轮」时还在
  `base` 之后的当前 user 消息，转而命中**上一个 turn** 的 user 消息，把 tail
  无谓地拉大。
- **`min(index, base)`**：当前 user 消息已经在 round-based tail 里时（0–1 轮），
  取更早的 `base`，tail 不变大。
- **`starts[0]` 是硬下界**。单轮任务的 task 在 index 1 < `starts[0]`，永远找不到，
  于是退回 `base`——压缩行为不变。实测：单轮会话若按「最后一条 task user」取
  tail，会覆盖 13/14 条消息，压缩变 no-op；加上下界后 `tail_start=10`（历史 14 条）。
- 多轮会话里 tail 变成「当前 turn 全部」，`summary_tail_rounds` 从「精确轮数」
  变成「最少轮数」。
- **已知代价**：当前 turn 本身超过预算时无法再压缩。这不是新问题——
  `docs/context-window-budget-plan.md:§2.9` 已记录「`leading` 或 `tail` 本身就超过
  阈值」是既有死循环路径，由 `context.compaction.stalled` + 400 硬门兜底。
  如果实测发现长 turn 变多，补强方向见 §5.2（给 `compact_observations` 加
  exchange 丢弃，而不是给 tail 加 cap）。

`coverage_boundary`（`:124-136`）复用 `_tail_start`，签名不变，自动跟随。

#### 后果：turn 内摘要会冻结（本方案最大的行为变化）

这是「摘要管过去、tail 管现在」的语义切换，不是「修 tail 的洞」那么小。

```
压缩 1：boundary 推进到 tail_start = 当前 turn 的 user 消息下标（比如 15）
压缩 2（同一 turn 内）：tail_start 仍是 15（当前 turn 的 user 消息没变）
         → segment = messages[15:15] = []
         → 走 `if not segment:` 分支（`summary.py:360-367`）
         → 不调摘要器，快照原样复用
```

也就是说：**一个 turn 内只有第一次压缩会更新摘要，之后摘要冻结**，视图只能缩到
`leading + summary + 当前 turn`。

这本身是自洽的（当前 turn 在 tail 里逐字可见，不丢信息），但必须明确写出来，
否则会被误认为「压缩失效」。守住它的测试见 §4.3 的
`test_summary_is_frozen_within_a_turn`。

#### 与 opencode 的对应关系

opencode 的 `recentStart`（`compaction.ts:1034`）做的是同一件事：先按 `keep`
token 数算出丢弃点，再回退到最近的 user 消息。它的守卫是 `userBoundary > 0`
（`:1047`）——**不把第一条 user 消息当 tail 起点**，否则单轮任务会退化成
「tail = 整个会话」。sunagent 的 `starts[0]` 下界是同一个守卫的等价形式
（round-0 task 在 `leading` 里）。

opencode 的 `keep` 默认 **15_000 tokens**（`:269`），比 sunagent 的
`summary_tail_rounds: 2` 大得多；回退到 user 边界后 tail 可以超过 `keep`，
这是设计意图（`Start at a user message so an assistant's tool calls and results
stay together`）。

### 2.4 删 preserved（`summary.py:3`、`:281-288`、`:338-367`、`:478-482`）

- 删 `preserve_pool` 注释与 `preserved` 循环（`:338-358`）；
- 视图组装改为 `leading + [summary_msg] + tail`（`:367`、`:479`）；
- 删 `summarize_history` 的 `user_preserve_budget` 参数（`:260`）；
- 删 trace 的 `preserved_users` 字段（`:482`）——全仓无消费者（已 grep 确认）；
- **改两处 docstring**：`:3` 模块 docstring 和 `:281-288` `summarize_history`
  docstring 都写着 `leading + [summary] + preserved user messages + tail`，
  后者还整段论证「User messages are kept verbatim because they are the
  authoritative record of intent」。删掉 preserved 后这段会变成**主动误导后人
  的过期论据**，必须重写成「tail 从当前 turn 的 user 消息开始，所以当前指令
  逐字可见；历史 turn 的 user 消息由摘要承载」。

---

## 3. 实施步骤

每一步独立可验证、可回滚。建议按顺序做，Step 1–2 是纯增益，Step 3 是行为变更。

### Step 1：framing + f-string bug（零行为风险）

1. `summary.py:30` 改 `SUMMARY_PREFIX`（§2.1）。
2. `summary.py:83` 把 `SUMMARIZER_INSTRUCTION` 改成 f-string，或直接把
   `"{SUMMARY_PREFIX.strip()}"` 写成 `"[SYSTEM CONTEXT COMPACTION SUMMARY]"`。
   **推荐后者**：f-string 会让整段 prompt 依赖 `SUMMARY_PREFIX` 的格式，而这段
   prompt 是给摘要器看的，不该跟着主模型的 framing 变。
3. 验证：`uv run python -m pytest -q tests/agent/test_context_gates.py`。

### Step 2：tail 起点回退

1. 把 `turn_fold.py:27-33` 的 `_is_task_user` 提升为
   `runtime_message.is_task_user`（公开），`turn_fold.py` 改为 import。
   理由：`summary.py` 也要用，而 `runtime_message.py` 已经是「user-role 消息
   provenance」的归属地。
2. `summary.py:117-121` 改 `_tail_start`（§2.3），签名加 `messages`。
3. 更新两处调用：`summary.py:335`、`summary.py:136`（`coverage_boundary` 内部）。
4. 验证：新增单测（§4.3）。

### Step 3：删 preserved

1. `summary.py`：删 `preserve_pool` / `preserved` / 参数 / trace 字段（§2.4）。
2. `summary.py` 的**两处 docstring 必须同步改**，否则会变成主动误导后人的过期论据：
   - `:3` 模块 docstring：`Structure: leading + [summary] + preserved user messages + tail`
   - `:281-288` `summarize_history` docstring：同一句结构描述，以及整段
     「User messages are kept verbatim because they are the authoritative record
     of intent」的设计理由。删掉 preserved 后这段理由不再成立，要改写成
     「tail 从当前 turn 的 user 消息开始，所以当前指令逐字可见；历史 turn 的
     user 消息由摘要承载」。
3. `strategies.py:88`：删 `user_preserve_budget=...`。
4. `schema.py:140`：删 `DEFAULT_USER_PRESERVE_BUDGET`；`:211` 删
   `ContextGenome.user_preserve_budget`。
5. `harness/__init__.py:38,67`、`agent/context/__init__.py:29,65`：删导出。
6. `loader.py`：**保留** `user_preserve_budget` 在 `_check_keys` 白名单里
   （`:225`），但不再解析，改为「接受 + 告警 + 忽略」，形态照抄
   `_deprecated_context_budget`（`:199-208`）：

   ```python
   def _deprecated_user_preserve_budget(section: Mapping[str, Any]) -> None:
       """The retired ``user_preserve_budget`` gene: accepted, validated, ignored."""
       raw = section.get("user_preserve_budget")
       if raw is None:
           return
       # Validate exactly as before so a malformed value still fails loudly;
       # the default is unreachable (``raw is None`` returned above).
       _positive_int(raw, "context.user_preserve_budget", 1)
       logger.warning(
           "context.user_preserve_budget is retired and ignored: user messages "
           "are no longer kept verbatim beside the summary")
   ```

   **必须连 `_positive_int` 一起抄**。`_deprecated_context_budget`（`:199-208`）
   是先校验再告警；只做 `section.get(...)` 判空的话，`user_preserve_budget: "abc"`
   会静默通过，而今天它会报 `HarnessError`——那是行为回退。

   调用点：`_context_genome`（`:211`）开头，与 `_deprecated_context_budget`
   并列。

   理由：20 个 harness yaml 带这个键（9 个 active + 11 个 archived），
   直接删白名单会让它们全部加载失败。`context_budget` 已有同样的弃用先例。
7. 清理 active harness 的 yaml（可选，建议同批做）：`coding-v1/v2/v3`、
   `general-v1/v2/v3`、`readonly-v1/v2`、`terminal-v1`（共 9 个）。
   `archived/` 不动（靠弃用告警兜底）。
8. 验证：全量 pytest + 逐个 harness 加载。

### Step 4：文档

1. `docs/context-window-budget-plan.md:289` 的 `preserved` 行改为「已移除」，
   指向本文档。
2. 本文档状态改为「已实施」。

---

## 4. 测试改动清单

### 4.1 删除（`tests/agent/test_context_gates.py`）

`UserPreservationTests`（`:205-307`）整类删除，共 4 个测试：

- `test_mid_users_kept_verbatim_budget_order`（`:206`）
- `test_verbatim_users_survive_a_second_compaction`（`:226`）
- `test_overflow_users_join_summarizer_input`（`:263`）
- `test_runtime_nudges_are_not_preserved_as_user_messages`（`:287`）

另删 2 个依赖 preserved 的测试：

- `test_preserved_users_fed_to_summarizer`（`:598`）——它守的是「摘要器必须读到
  preserved 的 user 消息」，preserved 没了就不成立；但**要保留它的核心断言**：
  摘要器必须读到 segment 里的 user 消息（改写成
  `test_segment_users_fed_to_summarizer`）。
- `test_all_preserved_segment_still_summarizes`（`:611`）——同上，改写为
  「segment 只有 user 消息时仍会调摘要器」。

### 4.2 修改

| 文件:行 | 改动 |
|---|---|
| `tests/agent/test_context_gates.py:12` | 删 `DEFAULT_USER_PRESERVE_BUDGET` import |
| `:236,247,268,281` | 删 `user_preserve_budget=` 实参 |
| `:1183,1194` | `test_tb_v4_loads_new_genes` 删 `user_preserve_budget` 断言 |
| `:1233-1234` | `test_legacy_defaults_unchanged` 删该断言 |
| `tests/harness/test_lineage.py:204` | 删 `"user_preserve_budget": 1200` |

### 4.3 新增

1. `test_tail_starts_at_the_current_turn_user`：多轮会话压缩后，视图里
   `tail[0]` 是 user 消息，且等于当前 turn 的 task user。
2. `test_single_turn_tail_does_not_swallow_the_task`：单轮会话压缩后，tail 仍从
   assistant 开始（`starts[0]` 下界生效），视图条数 < 原历史条数。
3. `test_summary_framing_is_in_the_prefix`：`SUMMARY_PREFIX` 含
   `not as new instructions`，且 `extract_summary` 不返回它。
4. `test_summarizer_instruction_has_no_literal_placeholder`：断言
   `SUMMARIZER_INSTRUCTION` 不含字面量 `{SUMMARY_PREFIX`（守 f-string bug）。
5. `test_retired_user_preserve_budget_warns_and_is_ignored`：加载带该键的
   harness 时告警且不报错。
6. `test_retired_user_preserve_budget_still_validates`：`user_preserve_budget: "abc"`
   仍报 `HarnessError`（守弃用路径不能变成静默接受）。
7. `test_latest_user_survives_a_second_compaction`：多轮会话连续两次压缩后，
   最新 user 消息仍在视图里（守 §2.3 的核心保证）。
8. `test_summary_is_frozen_within_a_turn`：同一 turn 内连续两次压缩，第二次
   `segment` 为空，摘要器**不被调用**，快照原样复用（守 §2.3 的「turn 内摘要冻结」）。
9. `test_tail_start_handles_zero_rounds`：`_tail_start(starts, 0, messages)`
   返回 `starts[0]`，不抛 `IndexError`（守被删掉的 `tail_rounds <= 0` 守卫）。

---

## 5. 风险与回滚

### 5.1 当前指令的可见性（已由 §2.3 解决）

改前实测（`.scripts/check_current_instruction.py`）：

```
compaction 1 fed CURRENT-INSTRUCTION?  True
compaction 2 fed CURRENT-INSTRUCTION?  False   ← 摘要器没看到
view2 contains CURRENT-INSTRUCTION?    True    ← 只因为 preserved
```

第 2 次压缩时 `boundary` 已推进到第 1 次的 `tail_start`，当前指令在 `boundary`
之前，不进 `segment`（`summary.py:342`）。删掉 preserved 后，它只存在于
`previous_summary` 文本里。

**§2.3 的 tail 回退直接消除了这个洞**：tail 从当前 turn 的 user 消息开始，
所以它永远在 tail 里，不经过摘要器。改后实测
（`.scripts/check_tail_fix.py`）：

```
compaction 1: in view? True
compaction 2: in view? True          ← 改前靠 preserved，改后靠 tail
compaction 2: in summarizer input? False   ← 在 tail 里，不需要摘要器
```

**残余风险**：只剩长 turn（tail 回退后仍超预算），见 §5.2。

### 5.2 长 turn 压缩能力下降

见 §2.3。回滚方式：给 `_tail_start` 加 `max_chars` 参数，超限退回 `base`。

**opencode 怎么处理同一问题**（供参考，不在本方案范围）：

opencode 的 tail 同样可以大到「整个当前 turn」，但它有两层兜底，sunagent 没有：

1. **压缩请求可以无限缩短**：`flattenAndDropOldest`（`compaction.ts:720`）把待摘要
   历史**扁平成一条文本消息**（无 tools、无 reasoning、无 media），然后按
   `TRANSCRIPT_LEVELS = [0, OUTPUTS_CLIPPED, OUTPUTS_REMOVED, USER_ONLY, OMITTED]`
   （`:148`）**从最旧的 exchange 开始逐级缩短**，最新 exchange 永不省略（`:773`）。
   还放不下就显式失败：`The compaction request cannot be reduced further without
   losing the latest exchange or checkpoint`（`:665`）。
2. **连续 400 时逐级降目标**：`SHRINK_STEPS = [0.85, 0.7, 0.5, 0.35]`（`:127`），
   每次按首次被拒尺寸的比例重算。

sunagent 的对应物 `compact_observations` 只折叠 tool 输出和 assistant reasoning
（`compact.py:150-170`），**从不丢弃整个 exchange、也不扁平化成文本**，所以
「tail 本身超预算」时它压不动。这是两个实现的真实差距，不是本方案引入的。

如果实测发现长 turn 变多，最小补强是给 `compact_observations` 加一个
「按 exchange 丢弃最旧」的 pass，而不是给 tail 加 cap。

### 5.3 回滚粒度

- Step 1（framing + f-string）和 Step 2（tail 回退）各自独立，可单独 revert。
- Step 3（删 preserved）是行为变更，revert 需要同时恢复 `preserved` 逻辑和 4 个测试。
- 建议 Step 1–2 先合，跑一轮多轮会话确认最新 user 消息在 tail 里，再合 Step 3。

---

## 6. 明确不做

| 不做 | 理由 |
|---|---|
| 把 summary 和 tail 合并成一条 `<conversation-checkpoint>` 消息（opencode 结构） | 要动 `extract_summary` / `_is_summary_message` / `coverage_boundary` 的语义，量级更大；本方案先用 framing 句达到 80% 效果 |
| 把 summary 的 role 改成 `system` | 中途 system 消息的 provider 兼容性不一致（Anthropic 要求 system 在顶层） |
| 把 `_round_starts` 改成以 user 锚定 | 会改变 `leading` 的定义（task 会从 `leading` 掉进 segment/tail），波及 `compact_observations` |
| 在 wire 层合并连续 user 消息 | 影响所有 strategy，且 `extract_summary` 读的是 view 不是 wire |
| 保留 1 条 preserved（当前 turn 的 task user） | 与「删 preserved」的决定冲突；Step 3 的 tail 回退已覆盖同一职责 |

---

## 7. 验证方法

```bash
# 全量
uv run python -m pytest -q

# 只跑上下文相关
uv run python -m pytest -q tests/agent/test_context_gates.py tests/agent/test_context.py

# 视图结构（多轮）
uv run python .scripts/demo_view.py

# 当前指令是否被摘要器读到
uv run python .scripts/check_current_instruction.py

# 摘要器输入覆盖度
uv run python .scripts/check_summarizer_input.py
```

真实语料复核（改完后）：

```bash
# 压缩后视图里连续 user 消息的最大长度
# 改前基线：23（全部是真实 user 消息，即 preserved 的贡献）
# 改后期望：wire 上 ≤ 3（task + summary + 可能紧跟的 runtime nudge），
#           真实 user 消息 ≤ 1
# 注意：trace 里有两种 JSON 格式（`"event_type": "llm.start"` 和
# `"event_type":"llm.start"`），必须用 `: *` 同时匹配，否则只看到一半事件。
grep -hE '"event_type": *"llm.start"' workspace/traces/*.jsonl \
  | uv run python -c "
import sys, json
worst_all = worst_real = 0
for line in sys.stdin:
    try: ev = json.loads(line)
    except Exception: continue
    run_all = run_real = 0
    for m in (ev.get('data') or {}).get('messages') or []:
        if m.get('role') != 'user':
            run_all = run_real = 0
            continue
        run_all += 1
        if (m.get('metadata') or {}).get('origin') == 'runtime':
            run_real = 0
        else:
            run_real += 1
        worst_all = max(worst_all, run_all)
        worst_real = max(worst_real, run_real)
print('max consecutive user-role messages (wire):', worst_all)
print('max consecutive REAL user messages:', worst_real)
"
```

改前实测：`wire=23`、`real=23`（两者相等，说明那 23 条全是 preserved 的真实
user 消息）。

---

## 8. 改动锚点汇总

| 文件 | 行 | 改动 |
|---|---|---|
| `src/agent_runtime/agent/context/summary.py` | 3 | 模块 docstring：删 `preserved user messages` |
| 同上 | 18 | 删 `DEFAULT_USER_PRESERVE_BUDGET` import |
| 同上 | 30 | `SUMMARY_PREFIX` 加 framing |
| 同上 | 83 | 修 f-string 字面量 bug |
| 同上 | 117-121 | `_tail_start` 回退到 task user（`min(index, base)`） |
| 同上 | 124-136 | `coverage_boundary` 传 `messages` |
| 同上 | 260 | 删 `user_preserve_budget` 参数 |
| 同上 | 281-288 | `summarize_history` docstring：结构句 + 「authoritative record of intent」整段重写 |
| 同上 | 335-336 | `_tail_start` 调用加 `messages` |
| 同上 | 338-358 | 删 `preserve_pool` 注释与 `preserved` 循环 |
| 同上 | 367、479 | 视图组装去掉 `preserved` |
| 同上 | 482 | 删 trace `preserved_users` |
| `src/agent_runtime/agent/runtime_message.py` | — | 新增 `is_task_user` |
| `src/agent_runtime/agent/context/turn_fold.py` | 27-33 | 改为 import `is_task_user` |
| `src/agent_runtime/agent/context/strategies.py` | 88 | 删 `user_preserve_budget=` |
| `src/agent_runtime/harness/schema.py` | 140、211 | 删常量与基因 |
| `src/agent_runtime/harness/loader.py` | 35 | 删 `DEFAULT_USER_PRESERVE_BUDGET` import |
| 同上 | 225、254-256 | 白名单保留 + 弃用告警 |
| `src/agent_runtime/harness/__init__.py` | 38、67 | 删导出 |
| `src/agent_runtime/agent/context/__init__.py` | 29、65 | 删导出 |
| `harnesses/*.yaml` | — | 9 个 active 删键（archived 不动） |
| `tests/agent/test_context_gates.py` | 205-307 等 | 见 §4 |
| `tests/harness/test_lineage.py` | 204 | 删键 |
| `docs/context-window-budget-plan.md` | 46、179、249-258、289、350、376、479 | 全部 `preserved` / `preserve_pool` 字样标注已移除 |

---

## 9. 实施记录（2026-12-02）

按 Step 1–4 全部落地。验证：`uv run python -m pytest -q` → **1023 passed /
2 skipped / 62 subtests**（2 个 skipped 是 §10.4 的联网用例）；9 个 active harness
全部加载成功（archived 的 22 个失败是既有的 `finish_violation_limit` /
`verification.mode` 遗留 schema 问题，与本改动无关）。

与方案的两处偏差，均为实测后修正：

1. **跨 turn 的摘要调用次数：实测更少，不是更多**（方案未写）。压缩与否仍由预算门
   决定（`view_size <= budget` 直接返回原文），下面只在「已超预算」的前提下讨论。
   用 `TurnHistory.refresh_view` 在每次请求前刷新、4 个 turn 的模拟（`context_budget=1`）：

   | 每 turn 轮数 | 改前调用 | 改后调用 |
   |---|---|---|
   | 1 | 4 | 4 |
   | 3 | 12 | 8 |
   | 6 | 24 | 8 |
   | 10 | 40 | 8 |

   原因：turn 内 `tail_start` 固定在该 turn 的 user 消息，`segment` 为空 → 快照冻结。
   实测一个 turn 最多 2 次调用（先折到旧 `base`，再折到当前 user 消息），之后 0 次；
   改前是「每轮一次」。

   唯一「改前不调、改后调」的时刻是**新 turn 的首个请求**（用户刚发消息、还没跑工具）：
   改前 `segment` 为空不调，改后要把上一个 turn 从 tail 折进快照。这不是额外工作，而是
   同一份折叠**提前**发生。实测新 turn 在 0/1/2/3 轮时各刷新一次：
   改前 `[0,1,1,1,1]`（4 次），改后 `[1,1,1,0,0]`（3 次），且两种情况下上一个 turn 的
   最后一轮都被喂给了摘要器。改后必须提前：上一个 turn 此时既不在 `leading` 也不在
   `tail`，不折进快照就会从视图消失。
   `test_second_turn_is_incremental_and_covers_old_tail` 就是按这个情形更新的。
2. **`test_segment_users_fed_to_summarizer` 的断言反转**：最新 user 消息现在在
   tail 里，不再进摘要器输入；断言改为「次新 user 进摘要器、最新 user 在视图里」。
   `test_user_only_segment_still_summarizes` 改用两条连续 user 消息构造
   user-only segment（原构造在新 tail 语义下 segment 为空）。

实测视图（`.scripts/demo_view.py`，多轮）：`system, user(task), user(summary),
user(当前 turn 指令), assistant, tool, ...` —— 连续 user 3 条，其中真实 user 1 条。
连续两次压缩后当前指令仍在视图里且从未进摘要器输入（`.scripts/check_tail_fix.py`、
`.scripts/check_freeze.py` 均符合预期）。

> `.scripts/check_current_instruction.py` 仍 import 已删除的
> `turn_fold._is_task_user`；它是 gitignored 的临时脚本，未同步（等价检查已用
> 内联脚本跑过）。

---

## 10. 实证状态（2026-12-03）

方案里的断言分三类：**实证**（真实模型 + 真实任务跑出来的）、**结构验证**（单测/离线
脚本钉住结构，但没经过真实模型）、**未验证**。分开列，避免后人把「单测通过」当成
「效果已验证」。

### 10.1 实证（真实模型 + 真实任务）

两次实验，脚本在 `/tmp/vs/`（不在仓库）：

- **实验 A（多轮问答）**：`context_budget: 20000`、`llm_summary`、
  `deepseek-v4.1-flash-1017`、6 个 turn（读 4 个大文件 + 跑命令 + 回忆题）。
- **实验 B（真实编码任务）**：同配置，4 个 turn 写 `workspace/verify/slugify.py`
  + 测试 + `REPORT.md`，压缩在 turn 4 触发（19,326 → 6,215 prompt tokens）。

| 断言 | 证据 |
|---|---|
| 压缩后视图 = `leading + [summary] + tail` | 实验 A 最后一次请求 9 条：`system, user(round-0 task), user(summary), assistant, tool, assistant, user(当前指令), assistant, tool` |
| 连续 user ≤ 3、真实 user 1 条 | 同上（改前基线 23） |
| 当前指令在 tail 里、不进摘要器输入 | 同上；实验 B 压缩后 turn 4 仍正确写出三个签名 |
| 摘要器增量（只读新 segment） | 实验 A 六次压缩 `summarizer_input_count` = 14/7/17/11/8/8 |
| 摘要成功、无 invalid/error | 实验 A 6/6、实验 B 1/1 |
| 模型不重做已答指令 | 实验 A turn 6 明确「没有重做任何一步」 |
| 摘要足以支撑跨压缩完成任务 | 实验 B：独立跑 `python3 -m unittest discover` → **Ran 40 tests, OK**；`inspect.signature` 与摘要声称一致；`REPORT.md` 3512 字节内容真实 |
| `## 4. Open Questions` 能填 | 实验 A 填上了当时未答的问题；实验 B 为 `(none)`（确实没有未答问题） |
| 摘要承载任务状态而非用户原话 | 实验 A：模型只回忆起 5 件里的 4 件并合并了一轮——**这是设计目标，不是缺口** |

### 10.2 结构验证（单测/离线，未经真实模型）

| 断言 | 证据 |
|---|---|
| `SUMMARY_PREFIX` 含 framing 句、`extract_summary` 正确剥离 | `test_summary_framing_is_in_the_prefix` |
| `SUMMARIZER_INSTRUCTION` 无字面量占位符、按 cap 渲染 | `test_summarizer_instruction_has_no_literal_placeholder`、`test_instruction_states_the_cap_the_request_carries` |
| 单轮任务 tail 不吞掉 task（`starts[0]` 下界） | `test_single_turn_tail_does_not_swallow_the_task` |
| `tail_rounds <= 0` 守卫 | `test_tail_start_handles_zero_rounds` |
| turn 内摘要冻结 | `test_summary_is_frozen_within_a_turn` + 实验 A 的调用计数 |
| 弃用 `user_preserve_budget` 告警且仍校验 | `test_retired_user_preserve_budget_*` |
| 跨 turn 调用次数（改前 vs 改后） | `TurnHistory.refresh_view` 模拟，见 §9 |

### 10.3 未验证

| 断言 | 状态 |
|---|---|
| 长 turn 压缩能力下降（§5.2） | 没有长 turn 的真实样本；`context.compaction.stalled` 兜底未在真实 run 中触发过 |
| 缓存命中不受影响（§1.3） | 未测；实验里 `cached_tokens` 有值但没做前后对比 |
| framing 句对模型行为的独立贡献 | 实验 A/B 里 framing 与 tail 回退同时生效，无法分离 |
| `summary_max_tokens` 修复消除了真实失败 | 原始失败从未复现（合成 segment 在 cap 2048 下全部成功），只能证明矛盾已消除、headroom 翻倍 |

### 10.4 可重复的验证入口

```bash
# 离线（默认，不联网）
uv run python -m pytest -q

# 真实模型（联网，2 个用例，约 20s）
SUNANGENT_LIVE_LLM=1 uv run python -m pytest -q tests/agent/test_context_live.py
```

`tests/agent/test_context_live.py` 钉住的是**结构**（视图布局、当前指令在 tail、
turn 内冻结），不是模型输出内容——后者会漂移，不适合做断言。实验 A/B 那种
「真实任务 + 独立验证交付物」的跑法没有固化成测试：它依赖模型能力、耗时且不稳定，
需要时按 §10.1 的配置手工重跑。
