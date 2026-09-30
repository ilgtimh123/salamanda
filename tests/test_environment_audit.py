from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from salamanda.config import (
    AgentConfig,
    Config,
    ControllerConfig,
    ExecutionConfig,
    RepoConfig,
    RuntimeProfile,
)
from salamanda.environment_audit import (
    audit_repository_environment,
    audit_task_environment,
)
from salamanda.managed_state import ManagedStateDB
from salamanda.task import parse_task


TASK_TEXT = '''+++
id = "ENV-AUDIT-001"
status = "pending"
result_branch = "agent/ENV-AUDIT-001"
allowed_paths = ["reports/**"]

[[steps]]
id = "corpus-test"
argv = ["python", "scripts/run.py"]
profile = "vietsubword"
+++

Run corpus test.
'''


def make_cfg(root: Path, profiles: tuple[RuntimeProfile, ...]) -> Config:
    return Config(
        controller=ControllerConfig(workspace_root=root / "workspace"),
        agent=AgentConfig(command=("python3", "-m", "salamanda.stub_agent")),
        execution=ExecutionConfig(),
        profiles=profiles,
        repos=(
            RepoConfig(
                id="demo",
                url="https://github.com/example/demo.git",
                branch="main",
            ),
        ),
    )


class EnvironmentAuditTests(unittest.TestCase):
    def _repo(self, root: Path) -> Path:
        repo = root / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / ".agent" / "tasks").mkdir(parents=True)
        (repo / "scripts").mkdir(parents=True)
        (repo / ".agent" / "tasks" / "task.md").write_text(
            TASK_TEXT,
            encoding="utf-8",
        )
        (repo / "scripts" / "run.py").write_text(
            "import os\n"
            "video_dir = os.environ.get('VIETSUBWORD_TEST_VIDEOS')\n"
            "workers = os.environ.get('WORKERS', '2')\n",
            encoding="utf-8",
        )
        (repo / ".env.example").write_text(
            "OPTIONAL_API_KEY=\nVIETSUBWORD_FFMPEG=ffmpeg\n",
            encoding="utf-8",
        )
        return repo

    def test_repository_audit_warns_for_missing_profile_and_global_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._repo(root)
            cfg = make_cfg(root, (RuntimeProfile(name="default"),))

            result = audit_repository_environment(cfg, repo)

            self.assertEqual(result["status"], "warning")
            self.assertIn("vietsubword", result["missing_profiles"])
            self.assertIn("VIETSUBWORD_TEST_VIDEOS", result["missing_variables"])
            self.assertIn("OPTIONAL_API_KEY", result["missing_variables"])
            required = {
                item["name"]
                for item in result["warnings"]
                if item.get("required")
            }
            self.assertIn("VIETSUBWORD_TEST_VIDEOS", required)

    def test_task_audit_blocks_before_dispatch_then_clears_when_profile_env_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._repo(root)
            task = parse_task(repo / ".agent" / "tasks" / "task.md")

            missing_cfg = make_cfg(root, (RuntimeProfile(name="default"),))
            missing = audit_task_environment(missing_cfg, repo, task)
            self.assertFalse(missing["ok"])
            self.assertTrue(
                any(item["type"] == "missing_profile" for item in missing["blockers"])
            )

            ready_cfg = make_cfg(
                root,
                (
                    RuntimeProfile(name="default"),
                    RuntimeProfile(
                        name="vietsubword",
                        environment=(("VIETSUBWORD_TEST_VIDEOS", "/data/videos"),),
                    ),
                ),
            )
            ready = audit_task_environment(ready_cfg, repo, task)
            self.assertTrue(ready["ok"])
            self.assertEqual(ready["blocking_count"], 0)

    def test_python_getenv_reference_warns_but_does_not_block_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._repo(root)
            task = parse_task(repo / ".agent" / "tasks" / "task.md")
            cfg = make_cfg(
                root,
                (
                    RuntimeProfile(name="default"),
                    RuntimeProfile(name="vietsubword"),
                ),
            )

            audit = audit_task_environment(cfg, repo, task)

            self.assertTrue(audit["ok"])
            self.assertEqual(audit["blocking_count"], 0)
            warnings = {(item["type"], item["name"]) for item in audit["warnings"]}
            self.assertIn(("unset_env", "VIETSUBWORD_TEST_VIDEOS"), warnings)

    def test_python_environ_index_still_blocks_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._repo(root)
            (repo / "scripts" / "run.py").write_text(
                "import os\nvideo_dir = os.environ['VIETSUBWORD_TEST_VIDEOS']\n",
                encoding="utf-8",
            )
            task = parse_task(repo / ".agent" / "tasks" / "task.md")
            cfg = make_cfg(
                root,
                (
                    RuntimeProfile(name="default"),
                    RuntimeProfile(name="vietsubword"),
                ),
            )

            audit = audit_task_environment(cfg, repo, task)

            self.assertFalse(audit["ok"])
            self.assertEqual(audit["blocking_count"], 1)
            self.assertEqual(audit["blockers"][0]["name"], "VIETSUBWORD_TEST_VIDEOS")

    def test_python_env_with_default_is_warning_not_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._repo(root)
            task = parse_task(repo / ".agent" / "tasks" / "task.md")
            cfg = make_cfg(
                root,
                (
                    RuntimeProfile(name="default"),
                    RuntimeProfile(
                        name="vietsubword",
                        environment=(("VIETSUBWORD_TEST_VIDEOS", "/data/videos"),),
                    ),
                ),
            )

            audit = audit_task_environment(cfg, repo, task)
            names = {item["name"] for item in audit["warnings"]}
            self.assertIn("WORKERS", names)
            self.assertNotIn("WORKERS", {item["name"] for item in audit["blockers"]})


class WaitingInputStateTests(unittest.TestCase):
    def test_preflight_only_needs_gpt_migrates_to_waiting_without_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = ManagedStateDB(Path(tmp) / "state.sqlite3")
            try:
                state.upsert_discovered(
                    "demo",
                    "ENV-AUDIT-001",
                    "abc",
                    "agent/ENV-AUDIT-001",
                    50,
                    "a" * 40,
                )
                state.sync_steps("demo", "ENV-AUDIT-001", ("corpus-test",))
                state.mark_needs_gpt(
                    "demo",
                    "ENV-AUDIT-001",
                    "step corpus-test preflight failed: KeyError: 'vietsubword'",
                )
                state.mark_step_failed(
                    "demo",
                    "ENV-AUDIT-001",
                    "corpus-test",
                    None,
                    "step corpus-test preflight failed: KeyError: 'vietsubword'",
                    status="needs_gpt",
                )

                changed = state.mark_waiting_input(
                    "demo",
                    "ENV-AUDIT-001",
                    "waiting for local environment input before dispatch",
                )
                self.assertTrue(changed)
                row = state.get_task("demo", "ENV-AUDIT-001")
                self.assertEqual(row.status, "waiting_input")
                self.assertEqual(row.attempts, 0)
                self.assertEqual(
                    state.get_step("demo", "ENV-AUDIT-001", "corpus-test").status,
                    "pending",
                )

                self.assertTrue(state.mark_input_ready("demo", "ENV-AUDIT-001"))
                self.assertEqual(
                    state.get_task("demo", "ENV-AUDIT-001").status,
                    "pending",
                )
            finally:
                state.close()

    def test_real_step_failure_is_not_reclassified_as_waiting_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = ManagedStateDB(Path(tmp) / "state.sqlite3")
            try:
                state.upsert_discovered(
                    "demo",
                    "ENV-AUDIT-002",
                    "def",
                    "agent/ENV-AUDIT-002",
                    50,
                    "b" * 40,
                )
                state.sync_steps("demo", "ENV-AUDIT-002", ("run",))
                state.mark_step_running("demo", "ENV-AUDIT-002", "run")
                state.mark_step_failed(
                    "demo",
                    "ENV-AUDIT-002",
                    "run",
                    1,
                    "real execution failed",
                    status="needs_gpt",
                )
                state.mark_needs_gpt(
                    "demo",
                    "ENV-AUDIT-002",
                    "step run preflight failed after process already started",
                )

                self.assertFalse(
                    state.mark_waiting_input(
                        "demo",
                        "ENV-AUDIT-002",
                        "waiting for input",
                    )
                )
                self.assertEqual(
                    state.get_task("demo", "ENV-AUDIT-002").status,
                    "needs_gpt",
                )
            finally:
                state.close()


if __name__ == "__main__":
    unittest.main()
