from pathlib import Path
import tempfile
import unittest
from unittest import mock

from salamanda.config import AgentConfig, Config, ControllerConfig, ExecutionConfig, RepoConfig
from salamanda.webapp_v06 import create_app


class WebAppV06RouteTests(unittest.TestCase):
    def _config(self, workspace: Path) -> Config:
        return Config(
            controller=ControllerConfig(workspace_root=workspace),
            agent=AgentConfig(command=("python3", "-m", "salamanda.stub_agent")),
            execution=ExecutionConfig(),
            repos=(
                RepoConfig(
                    id="demo",
                    url="https://github.com/example/demo.git",
                    branch="main",
                ),
            ),
        )

    def test_repository_page_injects_request_object(self):
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(self._config(Path(tmp)))
            client = TestClient(app)
            response = client.get("/repositories", headers={"host": "127.0.0.1"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("Repository", response.text)

    def test_repository_mutation_receives_request_and_reaches_control_guard(self):
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(self._config(Path(tmp)))
            client = TestClient(app)
            response = client.post(
                "/api/repositories/validate",
                headers={"host": "127.0.0.1"},
                json={"url": "owner/project"},
            )
            self.assertEqual(response.status_code, 403)
            self.assertNotIn('"loc":["query","request"]', response.text)

    def test_repository_invalid_json_returns_400(self):
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(self._config(Path(tmp)))
            client = TestClient(app)
            response = client.post(
                "/api/repositories/validate",
                headers={
                    "host": "127.0.0.1",
                    "x-salamanda-control": "1",
                    "content-type": "application/json",
                },
                content="{not-json",
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn("valid JSON", response.text)

    def test_unsafe_custom_repo_id_is_rejected_before_policy_install(self):
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(self._config(Path(tmp)))
            client = TestClient(app)
            with mock.patch(
                "salamanda.repository_manager.RepositoryRegistry.validate_remote",
                return_value={
                    "url": "https://github.com/owner/project.git",
                    "id": "project",
                    "branch": "main",
                    "head_sha": "abc",
                },
            ), mock.patch(
                "salamanda.repository_manager.RepositoryRegistry.install_policy_to_remote"
            ) as install:
                response = client.post(
                    "/api/repositories/activate",
                    headers={
                        "host": "127.0.0.1",
                        "x-salamanda-control": "1",
                    },
                    json={
                        "url": "owner/project",
                        "id": "../unsafe",
                        "install_policy": True,
                        "enforce_policy": True,
                    },
                )
                self.assertEqual(response.status_code, 400)
                install.assert_not_called()

    def test_validate_remote_runs_off_event_loop_thread(self):
        from fastapi.testclient import TestClient
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(self._config(Path(tmp)))
            client = TestClient(app)
            caller_thread = None

            def fake_validate(*args, **kwargs):
                nonlocal caller_thread
                caller_thread = threading.current_thread().name
                return {
                    "url": "https://github.com/owner/project.git",
                    "id": "project",
                    "branch": "main",
                    "head_sha": "abc",
                }

            with mock.patch(
                "salamanda.repository_manager.RepositoryRegistry.validate_remote",
                side_effect=fake_validate,
            ):
                response = client.post(
                    "/api/repositories/validate",
                    headers={
                        "host": "127.0.0.1",
                        "x-salamanda-control": "1",
                    },
                    json={"url": "owner/project"},
                )
            self.assertEqual(response.status_code, 200)
            self.assertIsNotNone(caller_thread)
            self.assertIn("worker", caller_thread.lower())


if __name__ == "__main__":
    unittest.main()
