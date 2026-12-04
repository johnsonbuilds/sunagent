"""``create_app`` must not clobber an explicitly-set environment.

``.env`` is a convenience for a developer's shell, not an authority over the
process: a deployment that exports ``AGENT_RUNTIME_HOME`` (or a test that
patches it) must keep that value.  ``load_dotenv(override=True)`` inside the
library silently replaced it, so the observation index read the developer's
real runtime home instead of the isolated one.
"""

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from starlette.testclient import TestClient

from agent_runtime import storage
from webui import server
from webui.board import BoardStore
from webui.sessions import SessionStore


class ExplicitEnvWinsTests(unittest.TestCase):
    def test_create_app_keeps_the_callers_runtime_home(self) -> None:
        with TemporaryDirectory() as root:
            home = Path(root) / "home"
            with patch.dict(os.environ, {"AGENT_RUNTIME_HOME": str(home)}), \
                 patch.object(server, "credentials_from_env", return_value=None):
                sessions = SessionStore(home / "sessions")
                board = BoardStore(home)
                board.load()
                app = server.create_app(sessions, board, enable_executor=False)
                with TestClient(app) as client:
                    client.get("/api/health")

                self.assertEqual(storage.runtime_home(), home)
                self.assertEqual(app.state.observation.runs_path,
                                 home / "metrics" / "runs.jsonl")
                self.assertEqual(app.state.observation._traces_dir,
                                 home / "traces")


if __name__ == "__main__":
    unittest.main()
