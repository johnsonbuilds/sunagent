import base64
import os
import sys
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from sunagent_host.http.auth import (
    PASSWORD_ENV,
    TOKEN_ENV,
    USER_ENV,
    BasicAuth,
    BasicAuthMiddleware,
    BearerToken,
    BearerTokenMiddleware,
    Credentials,
    auth_warning,
    credentials_from_env,
)


async def hello(_request):
    return PlainTextResponse("ok")


def _client(credentials: Credentials) -> TestClient:
    app = Starlette(routes=[Route("/", hello)])
    app.add_middleware(BasicAuthMiddleware, credentials=credentials)
    return TestClient(app)


def _bearer_client(token: str) -> TestClient:
    app = Starlette(routes=[Route("/", hello)])
    app.add_middleware(BearerTokenMiddleware, token=token)
    return TestClient(app)


def _header(username: str, password: str) -> dict[str, str]:
    raw = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


class BasicAuthTests(unittest.TestCase):
    def test_request_without_credentials_is_challenged(self) -> None:
        client = _client(Credentials("admin", "secret"))
        response = client.get("/")
        self.assertEqual(response.status_code, 401)
        self.assertIn("Basic", response.headers["www-authenticate"])

    def test_request_with_the_right_credentials_passes(self) -> None:
        client = _client(Credentials("admin", "secret"))
        response = client.get("/", headers=_header("admin", "secret"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "ok")

    def test_wrong_password_is_challenged(self) -> None:
        client = _client(Credentials("admin", "secret"))
        response = client.get("/", headers=_header("admin", "wrong"))
        self.assertEqual(response.status_code, 401)

    def test_wrong_user_is_challenged(self) -> None:
        client = _client(Credentials("admin", "secret"))
        response = client.get("/", headers=_header("root", "secret"))
        self.assertEqual(response.status_code, 401)

    def test_malformed_header_is_challenged(self) -> None:
        client = _client(Credentials("admin", "secret"))
        response = client.get("/", headers={"Authorization": "Basic !!!!"})
        self.assertEqual(response.status_code, 401)

    def test_other_scheme_is_challenged(self) -> None:
        client = _client(Credentials("admin", "secret"))
        response = client.get("/", headers={"Authorization": "Bearer secret"})
        self.assertEqual(response.status_code, 401)


class BearerTokenTests(unittest.TestCase):
    def test_request_without_the_token_is_challenged(self) -> None:
        client = _bearer_client("t0ken")
        response = client.get("/")
        self.assertEqual(response.status_code, 401)
        self.assertIn("Bearer", response.headers["www-authenticate"])

    def test_request_with_the_token_passes(self) -> None:
        client = _bearer_client("t0ken")
        response = client.get("/", headers={"Authorization": "Bearer t0ken"})
        self.assertEqual(response.status_code, 200)

    def test_a_wrong_token_is_challenged(self) -> None:
        client = _bearer_client("t0ken")
        response = client.get("/", headers={"Authorization": "Bearer nope"})
        self.assertEqual(response.status_code, 401)

    def test_basic_credentials_do_not_satisfy_a_bearer_policy(self) -> None:
        client = _bearer_client("t0ken")
        response = client.get("/", headers=_header("admin", "t0ken"))
        self.assertEqual(response.status_code, 401)


class AuthStrategyTests(unittest.TestCase):
    def test_basic_auth_from_env_returns_a_strategy(self) -> None:
        saved = {name: os.environ.pop(name, None)
                 for name in (USER_ENV, PASSWORD_ENV, TOKEN_ENV)}
        self.addCleanup(self._restore, saved)
        os.environ[USER_ENV] = "jun"
        os.environ[PASSWORD_ENV] = "secret"
        strategy = BasicAuth.from_env()
        self.assertIsNotNone(strategy)
        self.assertEqual(strategy.credentials,
                         Credentials(username="jun", password="secret"))

    def test_bearer_token_from_env_returns_a_strategy(self) -> None:
        saved = {name: os.environ.pop(name, None)
                 for name in (USER_ENV, PASSWORD_ENV, TOKEN_ENV)}
        self.addCleanup(self._restore, saved)
        os.environ[TOKEN_ENV] = "t0ken"
        strategy = BearerToken.from_env()
        self.assertIsNotNone(strategy)
        self.assertEqual(strategy.token, "t0ken")

    @staticmethod
    def _restore(saved: dict[str, str | None]) -> None:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class CredentialsFromEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {name: os.environ.pop(name, None)
                       for name in (USER_ENV, PASSWORD_ENV, TOKEN_ENV,
                                    "AGENT_RUNTIME_WEBUI_AUTH_USER",
                                    "AGENT_RUNTIME_WEBUI_AUTH_PASSWORD")}
        self.addCleanup(self._restore, self._saved)

    @staticmethod
    def _restore(saved: dict[str, str | None]) -> None:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def test_nothing_configured_means_no_credentials(self) -> None:
        self.assertIsNone(credentials_from_env())

    def test_password_alone_does_not_enable_authentication(self) -> None:
        os.environ[PASSWORD_ENV] = "secret"
        self.assertIsNone(credentials_from_env())

    def test_user_name_alone_does_not_enable_authentication(self) -> None:
        os.environ[USER_ENV] = "admin"
        self.assertIsNone(credentials_from_env())

    def test_user_name_and_password_enable_authentication(self) -> None:
        os.environ[USER_ENV] = "jun"
        os.environ[PASSWORD_ENV] = "secret"
        credentials = credentials_from_env()
        self.assertIsNotNone(credentials)
        self.assertEqual(credentials.username, "jun")
        self.assertEqual(credentials.password, "secret")

    def test_the_legacy_webui_variables_still_work(self) -> None:
        os.environ["AGENT_RUNTIME_WEBUI_AUTH_USER"] = "jun"
        os.environ["AGENT_RUNTIME_WEBUI_AUTH_PASSWORD"] = "secret"
        credentials = credentials_from_env()
        self.assertIsNotNone(credentials)
        self.assertEqual(credentials.username, "jun")

    def test_no_warning_when_authentication_is_on(self) -> None:
        os.environ[USER_ENV] = "jun"
        os.environ[PASSWORD_ENV] = "secret"
        self.assertIsNone(auth_warning())

    def test_no_warning_when_a_token_is_set(self) -> None:
        os.environ[TOKEN_ENV] = "t0ken"
        self.assertIsNone(auth_warning())

    def test_warning_when_nothing_is_configured(self) -> None:
        warning = auth_warning()
        self.assertIsNotNone(warning)
        self.assertIn("neither", warning)

    def test_warning_names_the_missing_password(self) -> None:
        os.environ[USER_ENV] = "jun"
        warning = auth_warning()
        self.assertIsNotNone(warning)
        self.assertIn(PASSWORD_ENV, warning)

    def test_warning_names_the_missing_user_name(self) -> None:
        os.environ[PASSWORD_ENV] = "secret"
        warning = auth_warning()
        self.assertIsNotNone(warning)
        self.assertIn(USER_ENV, warning)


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
