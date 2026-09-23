from __future__ import annotations

from pathlib import Path
import json
import subprocess
import tempfile
import unittest
from unittest import mock

from salamanda.config import Config, ControllerConfig, AgentConfig, ExecutionConfig, RepoConfig
from salamanda.controller import Controller
from salamanda.dashboard import DashboardData
from salamanda.evaluation import run_evaluators
from salamanda.gitops import GitRepo
from salamanda.health import sample_health
from salamanda.repository_manager import RepositoryRegistry, GPT_POLICY_TEXT, POLICY_RELATIVE_PATH
from salamanda.state import StateDB
from salamanda.task import EvaluatorSpec, HealthSpec, parse_task


class AuditHardeningTests(unittest.TestCase):
    def test_idempotent_requires_toml_boolean(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "task.md"
            path.write_text(
                '''+++\nid = "TASK-BOOL"\nstatus = "pending"\n[[steps]]\nid = "x"\nargv = ["true"]\nidempotent = "false"\n+++\nbody\n''',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "idempotent must be a TOML boolean"):
                parse_task(path)

    def test_changed_paths_keeps_rename_source_and_destination(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
            (root / "src").mkdir()
            (root / "src" / "a").write_text("x", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
            (root / "secret").mkdir()
            subprocess.run(["git", "mv", "src/a", "secret/a"], cwd=root, check=True)
            changed = GitRepo.changed_paths(root)
            self.assertIn("src/a", changed)
            self.assertIn("secret/a", changed)
            self.assertEqual(GitRepo.validate_paths(changed, ("src/**",)), ["secret/a"])

    def test_existing_clone_origin_is_reconfigured(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "clone"
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "remote", "add", "origin", "https://github.com/old/old.git"], cwd=root, check=True)
            repo = GitRepo(root, "https://github.com/new/new.git", "main")
            repo.ensure_clone()
            value = subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=root, text=True).strip()
            self.assertEqual(value, "https://github.com/new/new.git")

    def test_registry_preserves_bootstrap_agent_command(self):
        with tempfile.TemporaryDirectory() as td:
            bootstrap = (RepoConfig(id="demo", url="https://github.com/o/r.git", agent_command=("custom-agent", "--x")),)
            registry = RepositoryRegistry(Path(td), bootstrap)
            self.assertEqual(registry.effective_configs()[0].agent_command, ("custom-agent", "--x"))
            registry.upsert(repo_id="demo", url="https://github.com/o/r.git", branch="main")
            self.assertEqual(registry.effective_configs()[0].agent_command, ("custom-agent", "--x"))

    def test_destructive_variants_are_detected(self):
        yes = [
            ("rm", "-r", "-f", "cache"),
            ("git", "clean", "--force", "-d"),
            ("git", "reset", "--hard=HEAD"),
            ("bash", "-c", "rm -r -f cache"),
            ("mkfs.ext4", "/dev/example"),
        ]
        for argv in yes:
            with self.subTest(argv=argv):
                self.assertTrue(RepositoryRegistry._argv_is_destructive(argv))
        self.assertFalse(RepositoryRegistry._argv_is_destructive(("rm", "-r", "cache")))


    def test_managed_policy_path_rejects_agent_symlink_escape(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "repo"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            (root / ".agent").symlink_to(outside, target_is_directory=True)

            with self.assertRaisesRegex(ValueError, "symlink"):
                RepositoryRegistry._managed_write_path(root, POLICY_RELATIVE_PATH)
            self.assertFalse((outside / "policy" / "GPT_MUST_READ_BEFORE_DOING.md").exists())

    def test_managed_policy_path_rejects_root_policy_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "repo"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            victim = outside / "victim.txt"
            victim.write_text("unchanged", encoding="utf-8")
            (root / "GPT_MUST_READ_BEFORE_DOING.md").symlink_to(victim)

            with self.assertRaisesRegex(ValueError, "symlink"):
                RepositoryRegistry._managed_write_path(root, "GPT_MUST_READ_BEFORE_DOING.md")
            self.assertEqual(victim.read_text(encoding="utf-8"), "unchanged")

    def test_atomic_claim_respects_pause(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.sqlite3")
            try:
                db.upsert_discovered("r", "TASK-PAUSE", "h", "agent/TASK-PAUSE")
                db.set_scheduler_paused(True)
                self.assertIsNone(db.claim_task("r", "TASK-PAUSE", 3, respect_scheduler_pause=True))
                self.assertEqual(db.get_task("r", "TASK-PAUSE").status, "pending")
                db.set_scheduler_paused(False)
                self.assertEqual(db.claim_task("r", "TASK-PAUSE", 3, respect_scheduler_pause=True), 1)
            finally:
                db.close()

    def test_managed_controller_can_be_empty_after_all_removed(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Config(
                controller=ControllerConfig(workspace_root=Path(td) / "ws"),
                agent=AgentConfig(command=("true",)),
                execution=ExecutionConfig(),
                repos=(RepoConfig(id="demo", url="https://github.com/o/r.git"),),
            )
            registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)
            registry.remove("demo")
            from salamanda.managed_controller import ManagedController
            controller = ManagedController(cfg)
            try:
                self.assertEqual(controller.repos, {})
            finally:
                controller.close()

    def test_glob_evaluator_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            work = base / "work"
            outside = base / "outside"
            work.mkdir(); outside.mkdir()
            (outside / "proof.txt").write_text("secret", encoding="utf-8")
            (work / "reports").mkdir()
            (work / "reports" / "ext").symlink_to(outside, target_is_directory=True)
            spec = EvaluatorSpec("g", "glob_count", "error", {"pattern":"reports/ext/*.txt", "min_count":1})
            report = run_evaluators(work, (spec,))
            self.assertEqual(report.verdict, "FAIL")
            self.assertEqual(report.results[0].status, "UNKNOWN")

    def test_sha_read_error_becomes_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "proof.bin"
            path.write_bytes(b"abc")
            spec = EvaluatorSpec("s", "sha256", "error", {"path":"proof.bin", "expected":"x"})
            original_open = Path.open
            def broken_open(self, *args, **kwargs):
                if self.name == "proof.bin":
                    raise OSError("synthetic read failure")
                return original_open(self, *args, **kwargs)
            with mock.patch("pathlib.Path.open", broken_open):
                report = run_evaluators(root, (spec,))
            self.assertEqual(report.results[0].status, "UNKNOWN")
            self.assertEqual(report.verdict, "FAIL")

    def test_progress_regression_keeps_high_water(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            health_file = root / "health.json"
            spec = HealthSpec(
                path="health.json", stale_after_seconds=100, startup_grace_seconds=0,
                poll_seconds=1.0, progress_key="progress", total_key=None, phase_key=None,
                progress_stale_after_seconds=None, status_publish_seconds=30,
            )
            health_file.write_text(json.dumps({"progress":10}), encoding="utf-8")
            first = sample_health(worktree=root, spec=spec, started_at=1, now=10)
            health_file.write_text(json.dumps({"progress":5}), encoding="utf-8")
            second = sample_health(worktree=root, spec=spec, started_at=1, previous_json=json.dumps(first.to_dict()), now=11)
            self.assertEqual(second.progress_status, "REGRESSED")
            health_file.write_text(json.dumps({"progress":6}), encoding="utf-8")
            third = sample_health(worktree=root, spec=spec, started_at=1, previous_json=json.dumps(second.to_dict()), now=12)
            self.assertEqual(third.progress_status, "REGRESSED")
            self.assertEqual(third.progress_high_water, 10)

    def test_completed_stale_health_is_not_attention(self):
        task = {"status":"completed", "steps":[{"status":"succeeded", "health_status":"STALLED", "progress_status":"REGRESSED"}]}
        self.assertFalse(DashboardData._is_attention(task))

    def test_health_sampling_not_blocked_by_slow_status_publish(self):
        import threading
        import time
        from salamanda.health import HealthMonitor

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"; work.mkdir()
            attempt = root / "attempt"; attempt.mkdir()
            (work / "health.json").write_text(json.dumps({"progress": 1}), encoding="utf-8")
            db = StateDB(root / "state.sqlite3")
            try:
                db.upsert_discovered("r", "T", "h", "agent/T")
                db.sync_steps("r", "T", ("s",))
                db.mark_step_running("r", "T", "s", "unit")
                spec = HealthSpec(
                    path="health.json", stale_after_seconds=30,
                    startup_grace_seconds=0, poll_seconds=0.05,
                    progress_key="progress", total_key=None, phase_key=None,
                    progress_stale_after_seconds=None, status_publish_seconds=1,
                )
                entered = threading.Event()
                release = threading.Event()
                def slow_publish(snapshot):
                    entered.set()
                    release.wait(2)
                monitor = HealthMonitor(
                    worktree=work, spec=spec, state=db, repo_id="r", task_id="T",
                    step_id="s", attempt_root=attempt, started_at=time.time(),
                    publish_callback=slow_publish,
                )
                monitor.start()
                self.assertTrue(entered.wait(1))
                first = json.loads(db.get_step("r", "T", "s").progress_json)["observed_at"]
                time.sleep(0.18)
                second = json.loads(db.get_step("r", "T", "s").progress_json)["observed_at"]
                self.assertGreater(second, first)
                release.set()
                monitor.stop()
            finally:
                db.close()

    def test_shell_destructive_detection_catches_attached_separators_and_wrappers(self):
        cases = [
            ("bash", "-c", "true; rm -rf cache"),
            ("sh", "-c", "true\ncommand rm -rf cache"),
            ("sudo", "rm", "-rf", "cache"),
            ("command", "rm", "-r", "-f", "cache"),
            ("env", "X=1", "rm", "-rf", "cache"),
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self.assertTrue(RepositoryRegistry._argv_is_destructive(argv))

    def test_pause_visibility_across_separate_state_connections(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.sqlite3"
            scheduler = StateDB(path)
            dashboard = StateDB(path)
            try:
                scheduler.upsert_discovered("r", "TASK-XDB", "h", "agent/TASK-XDB")
                dashboard.set_scheduler_paused(True)
                self.assertIsNone(
                    scheduler.claim_task(
                        "r", "TASK-XDB", 3, respect_scheduler_pause=True
                    )
                )
                self.assertEqual(scheduler.get_task("r", "TASK-XDB").status, "pending")
            finally:
                scheduler.close()
                dashboard.close()

    def test_identity_change_quarantines_old_queued_work(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = Config(
                controller=ControllerConfig(workspace_root=root / "ws"),
                agent=AgentConfig(command=("true",)),
                execution=ExecutionConfig(),
                repos=(RepoConfig(id="demo", url="https://github.com/o/old.git", branch="main"),),
            )
            controller = Controller(cfg)
            try:
                controller.state.upsert_discovered("demo", "OLD-TASK", "h", "agent/OLD-TASK")
                ids = controller.state.quarantine_repo_nonrunning_work(
                    "demo", "identity changed"
                )
                self.assertEqual(ids, ["OLD-TASK"])
                self.assertEqual(controller.state.get_task("demo", "OLD-TASK").status, "needs_gpt")
            finally:
                controller.close()

    def test_final_health_publish_is_not_lost_on_stop(self):
        import time
        from salamanda.health import HealthMonitor

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"; work.mkdir()
            attempt = root / "attempt"; attempt.mkdir()
            (work / "health.json").write_text(json.dumps({"progress": 1}), encoding="utf-8")
            db = StateDB(root / "state.sqlite3")
            seen = []
            try:
                db.upsert_discovered("r", "T-FINAL", "h", "agent/T-FINAL")
                db.sync_steps("r", "T-FINAL", ("s",))
                db.mark_step_running("r", "T-FINAL", "s", "unit")
                spec = HealthSpec(
                    path="health.json", stale_after_seconds=30,
                    startup_grace_seconds=0, poll_seconds=0.05,
                    progress_key="progress", total_key=None, phase_key=None,
                    progress_stale_after_seconds=None, status_publish_seconds=100,
                )
                monitor = HealthMonitor(
                    worktree=work, spec=spec, state=db, repo_id="r", task_id="T-FINAL",
                    step_id="s", attempt_root=attempt, started_at=time.time(),
                    publish_callback=lambda snapshot: seen.append(snapshot.observed_at),
                )
                monitor.start()
                time.sleep(0.12)
                before = len(seen)
                monitor.stop()
                self.assertGreaterEqual(len(seen), before + 1)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
