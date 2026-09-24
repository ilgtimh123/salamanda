from pathlib import Path
import tempfile
import unittest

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
            with TestClient(app) as client:
                response = client.get("/repositories", headers={"host": "127.0.0.1"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("Repository", response.text)

    def test_repository_mutation_receives_request_and_reaches_control_guard(self):
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(self._config(Path(tmp)))
            with TestClient(app) as client:
                response = client.post(
                    "/api/repositories/validate",
                    headers={"host": "127.0.0.1"},
                    json={"url": "owner/project"},
                )
            self.assertEqual(response.status_code, 403)
            self.assertNotIn('"loc":["query","request"]', response.text)

    def test_dashboard_fails_closed_after_workspace_mount_loss(self):
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(self._config(root))
            fake_mount = root / "not-a-real-mount"
            fake_mount.mkdir()
            app.state.workspace_mountpoint = fake_mount

            with TestClient(app) as client:
                response = client.get(
                    "/api/repositories",
                    headers={"host": "127.0.0.1"},
                )
            self.assertEqual(response.status_code, 503)
            self.assertIn("workspace mount disappeared", response.text)


if __name__ == "__main__":
    unittest.main()
