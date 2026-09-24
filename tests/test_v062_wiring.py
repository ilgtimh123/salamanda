from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from salamanda.config import AgentConfig, Config, ControllerConfig, ExecutionConfig
from salamanda.managed_controller_v062 import ManagedController
from salamanda.policy_v2 import POLICY_VERSION, SALAMANDA_DETAIL_SHA256
from salamanda.repository_manager_v062 import RepositoryRegistry
from salamanda.webapp_v062 import create_app


class V062WiringTests(unittest.TestCase):
    def _config(self, root: Path) -> Config:
        return Config(
            controller=ControllerConfig(workspace_root=root / "workspace"),
            agent=AgentConfig(command=("python3", "-m", "salamanda.stub_agent")),
            execution=ExecutionConfig(),
            repos=(),
        )

    def test_controller_uses_policy_v2_registry_without_replacing_environment_audit_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            controller = ManagedController(cfg)
            try:
                self.assertIs(controller.registry.__class__, RepositoryRegistry)
                self.assertEqual(controller.registry.policy_version, POLICY_VERSION)
                self.assertEqual(controller.registry.detail_hash, SALAMANDA_DETAIL_SHA256)
            finally:
                controller.close()

    def test_dashboard_reports_policy_v2_and_manual_hash(self):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("dashboard dependencies are not installed")
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            app = create_app(cfg)
            # The production dashboard intentionally rejects untrusted Host
            # headers. TestClient defaults to "testserver", which is not a
            # production allow-list entry, so exercise the route using the same
            # trusted localhost origin that real deployments use.
            with TestClient(app, base_url="http://localhost") as client:
                response = client.get("/api/repositories")
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["policy"]["version"], POLICY_VERSION)
            self.assertEqual(
                payload["policy"]["salamanda_detail_sha256"],
                SALAMANDA_DETAIL_SHA256,
            )


if __name__ == "__main__":
    unittest.main()
