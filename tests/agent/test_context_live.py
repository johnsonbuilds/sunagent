"""Live (network) checks for the compaction view against a real summarizer.

Opt-in: set ``SUNANGENT_LIVE_LLM=1``.  Skipped by default so the suite stays
offline and deterministic; the offline tests pin the same structure with a
fake summarizer.

What this covers that the fakes cannot: a real model actually returns a
four-section snapshot under the real prompt, and the view it produces keeps
the current instruction verbatim in the tail.
"""

from __future__ import annotations

import os
import unittest
from typing import Any

from agent_runtime.agent.context import (
    SUMMARY_PREFIX,
    coverage_boundary,
    extract_summary,
    summarize_history,
)
from agent_runtime.agent.runtime_message import is_task_user

LIVE = os.getenv("SUNANGENT_LIVE_LLM") == "1"

_REQUIRED_SECTIONS = (
    "## 1. Work State",
    "## 2. Next Move",
    "## 3. Working Context & Anchors",
    "## 4. Open Questions",
)

CURRENT = "CURRENT-INSTRUCTION: 把 preserved 删掉，先给方案再实施"


def _rounds(count: int, tag: str) -> list[dict[str, Any]]:
    """``count`` assistant/tool rounds with enough text to matter."""
    out: list[dict[str, Any]] = []
    for index in range(count):
        out.append({
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": f"{tag}-{index}", "type": "function",
                "function": {"name": "run_command",
                             "arguments": '{"command":"grep -rn preserved src"}'},
            }],
        })
        out.append({
            "role": "tool", "tool_call_id": f"{tag}-{index}",
            "content": f"src/agent_runtime/agent/context/summary.py:{330 + index}: "
                       "preserved.append(message)\n" * 20,
        })
        out.append({
            "role": "assistant",
            "content": f"第 {index} 轮：确认 preserved 在 summary.py 有 4 处引用，"
                       f"trace 命中率多轮 39/64、单轮 0/72；下一步核对 boundary。",
        })
    return out


def _conversation() -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "TASK-0: 删掉压缩视图里的 preserved"},
    ]
    messages += _rounds(3, "a")
    messages.append({"role": "user", "content": CURRENT})
    messages += _rounds(3, "b")
    return messages


class _CountingProvider:
    """Wrap the real provider so the test can tell a call from a freeze."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls = 0

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None,
                   **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        return await self.inner.chat(messages, tools=tools, **kwargs)


@unittest.skipUnless(LIVE, "set SUNANGENT_LIVE_LLM=1 to run live summarizer checks")
class LiveSummaryViewTests(unittest.IsolatedAsyncioTestCase):
    def _provider(self) -> _CountingProvider:
        from agent_runtime.providers.llm import OpenAICompatibleLLM

        return _CountingProvider(OpenAICompatibleLLM())

    async def test_real_summarizer_produces_the_designed_view(self) -> None:
        messages = _conversation()
        provider = self._provider()

        view = await summarize_history(messages, budget=1, tail_rounds=2,
                                       llm=provider)

        # leading + [summary] + tail, with the current turn's user message
        # opening the tail.
        self.assertEqual(view[0]["content"], "SYS")
        self.assertEqual(view[1]["content"], "TASK-0: 删掉压缩视图里的 preserved")
        self.assertTrue(str(view[2]["content"]).startswith(SUMMARY_PREFIX))
        self.assertTrue(is_task_user(view[3]))
        self.assertEqual(view[3]["content"], CURRENT)

        # The snapshot is a real four-section summary, and the current
        # instruction rides the tail instead of being paraphrased into it.
        summary = extract_summary(view)
        self.assertIsNotNone(summary)
        for section in _REQUIRED_SECTIONS:
            self.assertIn(section, summary)
        self.assertNotIn("CURRENT-INSTRUCTION", summary)

        # No preserved pile-up: task + summary + current instruction at most.
        longest = run = 0
        for message in view:
            run = run + 1 if message.get("role") == "user" else 0
            longest = max(longest, run)
        self.assertLessEqual(longest, 3)

    async def test_second_compaction_freezes_within_the_turn(self) -> None:
        messages = _conversation()
        provider = self._provider()
        view = await summarize_history(messages, budget=1, tail_rounds=2,
                                       llm=provider)
        snapshot = extract_summary(view)
        self.assertIsNotNone(snapshot)
        self.assertEqual(provider.calls, 1)
        boundary = coverage_boundary(messages, tail_rounds=2)

        # More work in the same turn: the tail start does not move, so the
        # segment is empty and the snapshot is reused without a call.
        messages += _rounds(2, "c")
        view2 = await summarize_history(messages, budget=1, tail_rounds=2,
                                        boundary=boundary,
                                        previous_summary=snapshot,
                                        llm=provider)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(extract_summary(view2), snapshot)
        self.assertIn(CURRENT, [str(m.get("content")) for m in view2])


if __name__ == "__main__":
    unittest.main()
