"""``sunagent-host --harness`` must validate through the composition root.

A plugin harness lives in a directory the plugin declares, not in the
built-in ``harnesses/`` tree.  Validating with ``resolve_harness(value)``
(``extra_dirs=None``) happens to discover plugins, but it bypasses the
frozen config the app itself uses; the launcher must resolve the same
``harness_dirs`` the app will.
"""

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.runtime_config import RuntimeConfig
from sunagent_host import __main__ as host_main


MANIFEST = """\
id: plugin-v1
prompt:
  system: hello
tools:
  enabled: []
"""


def _close(coro):
    coro.close()


class HarnessValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._root = TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.harnesses = Path(self._root.name) / "harnesses"
        self.harnesses.mkdir()
        (self.harnesses / "plugin-v1.yaml").write_text(MANIFEST, encoding="utf-8")

    def _main(self, *argv: str) -> None:
        runtime = RuntimeConfig.from_env(harness_dirs=(str(self.harnesses),))
        with patch.object(sys, "argv", ["sunagent-host", *argv]), \
             patch.dict(os.environ, {}, clear=False), \
             patch("agent_runtime.plugins.resolve_runtime_config",
                   return_value=runtime), \
             patch.object(host_main, "TurnService", return_value=object()), \
             patch.object(host_main, "create_app", return_value=object()), \
             patch.object(host_main.asyncio, "run", side_effect=_close):
            host_main.main()

    def test_a_plugin_harness_passes_startup_validation(self) -> None:
        self._main("--harness", "plugin-v1")

    def test_an_unknown_harness_still_fails_fast(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            self._main("--harness", "nope")
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
