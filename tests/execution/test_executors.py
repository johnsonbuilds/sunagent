import os
import sys
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.execution.local import LocalShellExecutor


class ExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_executor_runs_commands(self) -> None:
        result = await LocalShellExecutor().execute("printf local")

        self.assertEqual(result["stdout"], "local")
        self.assertEqual(result["exit_code"], 0)
        self.assertNotIn("error", result)

    async def test_local_executor_scrubs_control_plane_secrets(self) -> None:
        injected = {
            "LLM_API_KEY": "llm-secret",
            "DEEPSEEK_API_KEY": "provider-secret",
            "AGENT_RUNTIME_WEBUI_AUTH_PASSWORD": "webui-secret",
        }
        probes = "; ".join(
            f"print(os.environ.get('{name}', 'missing'))" for name in injected)
        command = (f'"{sys.executable}" -c "import os; {probes}; '
                   "print('PATH' in os.environ)\"")

        with mock.patch.dict(os.environ, injected):
            result = await LocalShellExecutor().execute(command)

        self.assertEqual(result["exit_code"], 0, result.get("stderr"))
        self.assertEqual(result["stdout"].splitlines(),
                         ["missing"] * len(injected) + ["True"])


if __name__ == "__main__":
    import sys as _sys
    from pathlib import Path as _Path

    # A direct run skips ``conftest.py``: isolate the runtime home here too.
    _sys.path.insert(0, str(next(parent for parent in
                                 _Path(__file__).resolve().parents
                                 if (parent / "conftest.py").is_file())))
    from _direct_run import isolate_runtime_root

    isolate_runtime_root()
    unittest.main()
