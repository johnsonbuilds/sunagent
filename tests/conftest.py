"""Shared test isolation.

The runtime root is process-wide state resolved from the environment, so
any test that reaches storage through the real code path (a board store
without an explicit root, ``finalize_run``, the web UI turn executor)
would otherwise append to the developer's ``~/.sunagent`` tree.  Pointing
``SUNAGENT_ROOT`` at a per-test temporary directory keeps sessions,
traces, ``metrics/runs.jsonl`` and the agent sandbox inside it.

Tests that assert on the root itself still patch or clear the variable
locally, which overrides this fixture for their own scope.
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

ENV_ROOT = "SUNAGENT_ROOT"


@pytest.fixture(autouse=True)
def isolated_runtime_root(tmp_path, monkeypatch):
    """Every test gets its own empty runtime root."""
    root = tmp_path / "runtime-root"
    monkeypatch.setenv(ENV_ROOT, str(root))
    # A harness id leaking in from the developer's shell would make unit
    # tests depend on the machine they run on.
    if "AGENT_RUNTIME_HARNESS" in os.environ:
        monkeypatch.delenv("AGENT_RUNTIME_HARNESS", raising=False)
    # ``run_turn``/``create_agent_turn`` now default to ``runtime.streaming``
    # (True).  Most tests use chat-only fakes, so keep the suite on the
    # non-streaming path unless a test explicitly asks for streaming.
    monkeypatch.setenv("AGENT_RUNTIME_STREAM", "0")
    return root
