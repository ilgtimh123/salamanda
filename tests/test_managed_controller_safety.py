from pathlib import Path
import tempfile
import unittest

from salamanda.config import AgentConfig, Config, ControllerConfig, ExecutionConfig, RepoConfig
from salamanda.managed_controller import ManagedController


class ManagedControllerRepositoryLifecycleTests(unittest.TestCase):
    def _config(self, root: Path) -> Config:
        return Config(
            controller=ControllerConfig(workspace_root=root / "workspace"),
            agent=AgentConfig(command=("true",)),
            execution=ExecutionConfig(),
            repos=(
                RepoConfig(
                    id="demo",
                    url="https://github.com/example/demo.git",
                    branch="main",
                ),
            ),
        )

    def test_remove_quarantines_old_pending_work_before_reactivation(self):
        with tempfile.TemporaryDirectory() as td:
            controller = ManagedController(self._config(Path(td)))
            try:
                controller.state.upsert_discovered(
                    "demo", "OLD-TASK", "old-hash", "agent/OLD-TASK"
                )
                controller.registry.remove("demo")
                controller._sync_managed_repositories()

                self.assertNotIn("demo", controller.repos)
                row = controller.state.get_task("demo", "OLD-TASK")
                self.assertEqual(row.status, "needs_gpt")
                self.assertIn("removed from Salamanda", row.last_error or "")
            finally:
                controller.close()

    def test_disable_keeps_pending_work_for_later_enable(self):
        with tempfile.TemporaryDirectory() as td:
            controller = ManagedController(self._config(Path(td)))
            try:
                controller.state.upsert_discovered(
                    "demo", "PAUSED-TASK", "hash", "agent/PAUSED-TASK"
                )
                controller.registry.set_enabled("demo", False)
                controller._sync_managed_repositories()

                self.assertNotIn("demo", controller.repos)
                row = controller.state.get_task("demo", "PAUSED-TASK")
                self.assertEqual(row.status, "pending")
            finally:
                controller.close()

    def test_deferred_disable_is_applied_immediately_after_active_task_clears(self):
        with tempfile.TemporaryDirectory() as td:
            controller = ManagedController(self._config(Path(td)))
            try:
                controller.active_repos.add("demo")
                controller.registry.set_enabled("demo", False)
                controller._sync_managed_repositories()

                self.assertIn("demo", controller.repos)
                self.assertTrue(controller._deferred_registry_sync)

                controller.active_repos.discard("demo")
                controller._sync_managed_repositories()
                self.assertNotIn("demo", controller.repos)
                self.assertFalse(controller._deferred_registry_sync)
            finally:
                controller.close()


if __name__ == "__main__":
    unittest.main()
