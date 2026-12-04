"""Keep a direct ``python tests/xxx.py`` run out of the developer's root.

``pytest`` loads ``conftest.py``, which points ``SUNAGENT_ROOT`` at a
per-test temporary directory.  Running one test file directly skips that,
so a board store without an explicit root, a turn executor, or
``finalize_run`` would append to the real runtime root.  The ``__main__``
block of every test file calls :func:`isolate_runtime_root` so both ways of
running the suite write to a throwaway directory.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile


ENV_ROOT = "SUNAGENT_ROOT"

# Shell variables that would make a unit test depend on the machine.
ENV_CLEARED = ("AGENT_RUNTIME_HARNESS",)


def isolate_runtime_root() -> str:
    """Point the runtime root at a fresh temporary directory."""
    root = tempfile.mkdtemp(prefix="sunagent-tests-")
    atexit.register(shutil.rmtree, root, True)
    os.environ[ENV_ROOT] = root
    for name in ENV_CLEARED:
        os.environ.pop(name, None)
    return root


__all__ = ["ENV_CLEARED", "ENV_ROOT", "isolate_runtime_root"]
