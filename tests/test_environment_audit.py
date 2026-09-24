from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from salamanda.config import AgentConfig, Config, ControllerConfig, ExecutionConfig, RuntimeProfile
from salamanda.environment_audit import audit_notice, audit_repository
from salamanda.managed_state import ManagedStateDB


class EnvironmentAuditTests(unittest.TestCase):
    def _config(self, root: Path, *profiles: RuntimeProfile) -> Config:
        return Config(
            controller=ControllerConfig(workspace_root=root / "workspace"),
            agent=AgentConfig(command=("python3", "-m", "salamanda.stub_agent")),
            execution=ExecutionConfig(),
            profiles=profiles or (RuntimeProfile(name="default"),),
            repos=(),
        )

    def test_missing_profile_blocks_and_source_reference_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / ".agent" / "tasks").mkdir(parents=True)
            (root / "scripts").mkdir()
            (root / ".env.example").write_text("OPTIONAL_KEY=\n", encoding="utf-8")
            (root / "scripts" / "run.py").write_text(
                "import os\nVIDEOS = os.environ.get('VIETSUBWORD_TEST_VIDEOS')\n",
                encoding="utf-8",
            )
            (root / ".agent" / "tasks" / "TASK-001.md").write_text(
                """+++
id = "TASK-001"
status = "pending"
[[steps]]
id = "run"
argv = ["python", "scripts/run.py"]
profile = "vietsubword"
+++
run
""",
                encoding="utf-8",
            )

            audit = audit_repository(
                root,
                repo_id="demo",
                task_glob=".agent/tasks/*.md",
                cfg=self._config(root),
            )

            self.assertTrue(audit.blocking)
            self.assertIn("VIETSUBWORD_TEST_VIDEOS", audit.referenced_variables)
            self.assertTrue(
                any(issue.kind == "missing_profile" and issue.name == "vietsubword" for issue in audit.issues)
            )
            self.assertTrue(
                any(issue.kind == "unset_referenced" and issue.name == "VIETSUBWORD_TEST_VIDEOS" for issue in audit.issues)
            )
            self.assertTrue(
                any(issue.kind == "unset_template" and issue.name == "OPTIONAL_KEY" for issue in audit.issues)
            )
            notice = audit_notice(audit)
            self.assertIn("ENVIRONMENT BLOCKED", notice or "")
            self.assertIn("ENVIRONMENT WARNING", notice or "")

    def test_required_env_is_checked_against_step_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / ".agent" / "tasks").mkdir(parents=True)
            task = root / ".agent" / "tasks" / "TASK-002.md"
            task.write_text(
                """+++
id = "TASK-002"
status = "pending"
required_env = ["DATASET_ROOT"]
[[steps]]
id = "run"
argv = ["python", "run.py"]
profile = "project"
+++
run
""",
                encoding="utf-8",
            )
            cfg = self._config(root, RuntimeProfile(name="project"))
            audit = audit_repository(
                root,
                repo_id="demo",
                task_glob=".agent/tasks/*.md",
                cfg=cfg,
            )
            self.assertTrue(audit.blocking)
            self.assertTrue(
                any(issue.kind == "missing_required" and issue.name == "DATASET_ROOT" for issue in audit.issues)
            )

            cfg_ready = self._config(
                root,
                RuntimeProfile(
                    name="project",
                    environment=(("DATASET_ROOT", "/srv/data"),),
                ),
            )
            ready = audit_repository(
                root,
                repo_id="demo",
                task_glob=".agent/tasks/*.md",
                cfg=cfg_ready,
            )
            self.assertFalse(ready.blocking)
            self.assertFalse(any(issue.kind == "missing_required" for issue in ready.issues))

    def test_environment_block_prevents_atomic_claim_without_increment(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = ManagedStateDB(Path(tmp) / "state.sqlite3")
            try:
                db.upsert_discovered(
                    "demo",
                    "TASK-003",
                    "abc",
                    "agent/TASK-003",
                    50,
                    "deadbeef",
                )
                db.set_repo_environment_blocked("demo", True)
                self.assertIsNone(db.claim_task("demo", "TASK-003", 3))
                row = db.get_task("demo", "TASK-003")
                self.assertEqual(row.status, "pending")
                self.assertEqual(row.attempts, 0)

                db.set_repo_environment_blocked("demo", False)
                self.assertEqual(db.claim_task("demo", "TASK-003", 3), 1)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
