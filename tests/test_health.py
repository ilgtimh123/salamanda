from pathlib import Path
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from salamanda.gitops import GitRepo
from salamanda.health import HealthMonitor, sample_health
from salamanda.state import StateDB
from salamanda.task import HealthSpec, parse_task


def git(*args, cwd=None):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=True,
    ).stdout


def spec(**overrides):
    values = dict(
        path="runtime/progress.json",
        stale_after_seconds=30,
        startup_grace_seconds=10,
        poll_seconds=1.0,
        progress_key="processed",
        total_key="total",
        phase_key="phase",
        progress_stale_after_seconds=60,
        status_publish_seconds=300,
    )
    values.update(overrides)
    return HealthSpec(**values)


class HealthSamplingTests(unittest.TestCase):
    def test_missing_file_transitions_from_starting_to_stalled(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            starting = sample_health(
                worktree=root,
                spec=spec(),
                started_at=100,
                now=105,
            )
            self.assertEqual(starting.health_status, "STARTING")
            stalled = sample_health(
                worktree=root,
                spec=spec(),
                started_at=100,
                now=111,
            )
            self.assertEqual(stalled.health_status, "STALLED")
            self.assertEqual(stalled.heartbeat_status, "MISSING")

    def test_fresh_json_reports_progress_and_percent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "runtime" / "progress.json"
            path.parent.mkdir()
            path.write_text(
                json.dumps({"processed": 25, "total": 100, "phase": "scan"}),
                encoding="utf-8",
            )
            os.utime(path, (200, 200))
            health = sample_health(
                worktree=root,
                spec=spec(),
                started_at=100,
                now=205,
            )
            self.assertEqual(health.health_status, "HEALTHY")
            self.assertEqual(health.heartbeat_status, "FRESH")
            self.assertEqual(health.progress, 25)
            self.assertEqual(health.percent, 25.0)
            self.assertEqual(health.phase, "scan")

    def test_progress_regression_is_unknown_not_advancing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "runtime" / "progress.json"
            path.parent.mkdir()
            path.write_text('{"processed": 4, "total": 10}', encoding="utf-8")
            os.utime(path, (200, 200))
            previous = json.dumps(
                {"progress": 5, "last_progress_change_at": 190}
            )
            health = sample_health(
                worktree=root,
                spec=spec(),
                started_at=100,
                previous_json=previous,
                now=205,
            )
            self.assertEqual(health.progress_status, "REGRESSED")
            self.assertEqual(health.health_status, "UNKNOWN")
            self.assertIn("regressed", health.reason)

    def test_stale_heartbeat_is_stalled(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "runtime" / "progress.json"
            path.parent.mkdir()
            path.write_text('{"processed": 1, "total": 10}', encoding="utf-8")
            os.utime(path, (100, 100))
            health = sample_health(
                worktree=root,
                spec=spec(stale_after_seconds=20),
                started_at=50,
                now=130,
            )
            self.assertEqual(health.health_status, "STALLED")
            self.assertEqual(health.heartbeat_status, "STALE")

    def test_fresh_heartbeat_but_unchanged_progress_can_stall(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "runtime" / "progress.json"
            path.parent.mkdir()
            path.write_text('{"processed": 5, "total": 10}', encoding="utf-8")
            os.utime(path, (200, 200))
            previous = json.dumps(
                {
                    "progress": 5,
                    "last_progress_change_at": 100,
                }
            )
            health = sample_health(
                worktree=root,
                spec=spec(
                    stale_after_seconds=30,
                    progress_stale_after_seconds=50,
                ),
                started_at=50,
                previous_json=previous,
                now=205,
            )
            self.assertEqual(health.heartbeat_status, "FRESH")
            self.assertEqual(health.progress_status, "UNCHANGED")
            self.assertEqual(health.health_status, "STALLED")
            self.assertIn("progress unchanged", health.reason)

    def test_parser_accepts_health_and_rejects_unsafe_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good = root / "good.md"
            good.write_text(
                """+++
id = "HEALTH-001"
allowed_paths = ["**"]

[[steps]]
id = "scan"
argv = ["true"]
health = { path = "runtime/progress.json", stale_after_seconds = 60, progress_key = "processed", total_key = "total" }
+++
body
""",
                encoding="utf-8",
            )
            task = parse_task(good)
            self.assertIsNotNone(task.steps[0].health)
            self.assertEqual(task.steps[0].health.path, "runtime/progress.json")

            bad = root / "bad.md"
            bad.write_text(
                """+++
id = "HEALTH-002"
allowed_paths = ["**"]

[[steps]]
id = "scan"
argv = ["true"]
health = { path = "../secret.json", stale_after_seconds = 60 }
+++
body
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "safe relative path"):
                parse_task(bad)


class HealthStateTests(unittest.TestCase):
    def test_monitor_persists_health_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worktree = root / "worktree"
            worktree.mkdir()
            progress = worktree / "runtime" / "progress.json"
            progress.parent.mkdir()
            progress.write_text(
                json.dumps({"processed": 10, "total": 20}),
                encoding="utf-8",
            )

            state = StateDB(root / "state.sqlite3")
            try:
                state.upsert_discovered("r", "TASK-H", "hash", "agent/TASK-H")
                state.sync_steps("r", "TASK-H", ("scan",))
                state.claim_task("r", "TASK-H", 2)
                state.mark_step_running("r", "TASK-H", "scan")
                row = state.get_step("r", "TASK-H", "scan")
                monitor = HealthMonitor(
                    worktree=worktree,
                    spec=spec(stale_after_seconds=300),
                    state=state,
                    repo_id="r",
                    task_id="TASK-H",
                    step_id="scan",
                    attempt_root=root / "artifacts",
                    started_at=row.started_at or 0,
                )
                snapshot = monitor.poll_once()
                persisted = state.get_step("r", "TASK-H", "scan")
                self.assertEqual(persisted.health_status, "HEALTHY")
                self.assertIsNotNone(persisted.progress_json)
                self.assertEqual(json.loads(persisted.progress_json)["progress"], 10)
                self.assertTrue((root / "artifacts" / "health.json").is_file())
                self.assertEqual(snapshot.percent, 50.0)
            finally:
                state.close()

    def test_monitor_prefers_remote_health_mirror_for_remote_jobs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worktree = root / "worktree"
            worktree.mkdir()
            attempt = root / "artifacts"
            remote_health = attempt / "remote-health-worktree" / "runtime" / "progress.json"
            remote_health.parent.mkdir(parents=True)
            remote_health.write_text(
                json.dumps({"processed": 4, "total": 74, "phase": "running"}),
                encoding="utf-8",
            )

            state = StateDB(root / "state.sqlite3")
            try:
                state.upsert_discovered("r", "TASK-REMOTE-H", "hash", "agent/TASK-REMOTE-H")
                state.sync_steps("r", "TASK-REMOTE-H", ("scan",))
                state.claim_task("r", "TASK-REMOTE-H", 2)
                state.mark_step_running("r", "TASK-REMOTE-H", "scan")
                row = state.get_step("r", "TASK-REMOTE-H", "scan")
                monitor = HealthMonitor(
                    worktree=worktree,
                    spec=spec(stale_after_seconds=300),
                    state=state,
                    repo_id="r",
                    task_id="TASK-REMOTE-H",
                    step_id="scan",
                    attempt_root=attempt,
                    started_at=row.started_at or 0,
                )

                snapshot = monitor.poll_once()

                self.assertEqual(snapshot.health_status, "HEALTHY")
                self.assertEqual(snapshot.progress, 4)
                self.assertEqual(snapshot.total, 74)
                self.assertEqual(snapshot.phase, "running")
                persisted = state.get_step("r", "TASK-REMOTE-H", "scan")
                self.assertEqual(persisted.health_status, "HEALTHY")
                self.assertEqual(json.loads(persisted.progress_json)["progress"], 4)
            finally:
                state.close()

    def test_monitor_persists_status_publication_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worktree = root / "worktree"
            worktree.mkdir()
            progress = worktree / "runtime" / "progress.json"
            progress.parent.mkdir()
            progress.write_text(
                json.dumps({"processed": 1, "total": 2}),
                encoding="utf-8",
            )

            state = StateDB(root / "state.sqlite3")
            try:
                state.upsert_discovered("r", "TASK-PUBFAIL", "hash", "agent/TASK-PUBFAIL")
                state.sync_steps("r", "TASK-PUBFAIL", ("scan",))
                state.claim_task("r", "TASK-PUBFAIL", 2)
                state.mark_step_running("r", "TASK-PUBFAIL", "scan")
                row = state.get_step("r", "TASK-PUBFAIL", "scan")

                def fail_publish(_snapshot):
                    raise RuntimeError("status branch push failed")

                monitor = HealthMonitor(
                    worktree=worktree,
                    spec=spec(stale_after_seconds=300),
                    state=state,
                    repo_id="r",
                    task_id="TASK-PUBFAIL",
                    step_id="scan",
                    attempt_root=root / "artifacts",
                    started_at=row.started_at or 0,
                    publish_callback=fail_publish,
                )
                monitor.poll_once()

                lifecycle = state.get_lifecycle("r", "TASK-PUBFAIL")
                self.assertEqual(lifecycle["status_publication_status"], "failed")
                self.assertEqual(lifecycle["status_publication_error_class"], "RuntimeError")
                self.assertIn("status branch push failed", lifecycle["status_publication_error"])
                self.assertIn(
                    "RuntimeError",
                    (root / "artifacts" / "status_publish_error.txt").read_text(
                        encoding="utf-8"
                    ),
                )
            finally:
                state.close()


    def test_restart_preserves_progress_stale_timer_and_does_not_change_execution_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worktree = root / "worktree"
            worktree.mkdir()
            progress = worktree / "runtime" / "progress.json"
            progress.parent.mkdir()
            progress.write_text('{"processed": 5, "total": 10}', encoding="utf-8")

            db_path = root / "state.sqlite3"
            state = StateDB(db_path)
            state.upsert_discovered("r", "TASK-R", "hash", "agent/TASK-R")
            state.sync_steps("r", "TASK-R", ("scan",))
            state.claim_task("r", "TASK-R", 2)
            state.mark_step_running("r", "TASK-R", "scan")
            state.update_step_health(
                "r",
                "TASK-R",
                "scan",
                "HEALTHY",
                100,
                json.dumps(
                    {
                        "progress": 5,
                        "last_progress_change_at": 100,
                    }
                ),
            )
            state.close()

            os.utime(progress, (200, 200))
            reopened = StateDB(db_path)
            try:
                row = reopened.get_step("r", "TASK-R", "scan")
                snapshot = sample_health(
                    worktree=worktree,
                    spec=spec(
                        stale_after_seconds=30,
                        progress_stale_after_seconds=50,
                    ),
                    started_at=row.started_at or 0,
                    previous_json=row.progress_json,
                    now=205,
                )
                reopened.update_step_health(
                    "r",
                    "TASK-R",
                    "scan",
                    snapshot.health_status,
                    snapshot.heartbeat_at,
                    json.dumps(snapshot.to_dict()),
                )
                after = reopened.get_step("r", "TASK-R", "scan")
                self.assertEqual(snapshot.health_status, "STALLED")
                self.assertEqual(after.status, "running")
                self.assertEqual(after.health_status, "STALLED")
            finally:
                reopened.close()


@unittest.skipUnless(shutil.which("git") is not None, "git required")
class StatusPublicationTests(unittest.TestCase):
    def test_status_is_published_to_dedicated_branch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            remote = root / "remote.git"
            seed = root / "seed"
            git("init", "--bare", str(remote))
            git("init", "-b", "main", str(seed))
            git("config", "user.name", "Test", cwd=seed)
            git("config", "user.email", "test@example.invalid", cwd=seed)
            (seed / "README.md").write_text("seed\n", encoding="utf-8")
            git("add", "README.md", cwd=seed)
            git("commit", "-m", "seed", cwd=seed)
            git("remote", "add", "origin", str(remote), cwd=seed)
            git("push", "-u", "origin", "main", cwd=seed)
            git("symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)

            repo = GitRepo(root / "repo", str(remote), "main")
            payload = {
                "schema": 1,
                "task_id": "TASK-LIVE",
                "health": {"health_status": "STALLED", "percent": 42.0},
            }
            branch = repo.publish_status(
                "TASK-LIVE",
                payload,
                "main",
                root / "status-clones",
            )
            self.assertEqual(branch, "status/TASK-LIVE")

            verify = root / "verify"
            git("clone", "--branch", branch, str(remote), str(verify))
            stored = json.loads(
                (verify / ".agent" / "status" / "TASK-LIVE.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(stored["health"]["health_status"], "STALLED")


if __name__ == "__main__":
    unittest.main()
