"""Compatibility shim: the CLI lives in :mod:`agent_runtime.cli` (``agent``).

Kept so ``python run_agent.py`` from a source checkout keeps working; the
installed entry point is the ``agent`` console script.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from agent_runtime.cli import main

if __name__ == "__main__":
    main()
