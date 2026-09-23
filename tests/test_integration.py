from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from salamanda.config import load_config
from salamanda.controller import Controller


def git(*args, cwd=None):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=True,
    ).stdout


def seed_remote(root: Path, task_text: str) -> Path:
    remote = root / "remote.git"
    seed = root / "seed"
    git("init", "--bare", str(remote))
    git("init", "-b", "main", str(seed))
    git("config", "user.name", "Test", cwd=seed)
    git("config", "user.email", "test@example.invalid", cwd=seed)
    (seed / ".agent" / "tasks").mkdir(parents=True)
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    (seed / ".agent" / "tasks" / "TEST-001.md").write_text(
        task_text,
        encoding="utf-8",
    )
    git("add", "-A", cwd=seed)
    git("commit", "-m", "seed task", cwd=seed)
    git("remote", "add", "origin", str(remote), cwd=seed)
    git("push", "-u", "origin", "main", cwd=seed)
    git("symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)
    return remote


@unittest.skipUnless(shutil.which("git"), "git required")
class IntegrationTests(unittest.TestCase):
    def test_legacy_agent_task_pushes_evaluated_result_branch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            remote = seed_remote(
                root,
                textwrap.dedent(
                    """\
                    +++
                    id = "TEST-001"
                    status = "pending"
                    timeout_minutes = 2
                    result_branch = "agent/TEST-001"
                    allowed_paths = ["src/**"]
                    test_commands = []
                    commit_message = "agent(TEST-001): finish"

                    [[evaluators]]
                    id = "result-exists"
                    type = "file_exists"
                    severity = "error"
                    path = "src/result.txt"
                    +++
                    # Objective
                    Create src/result.txt.
                    """
                ),
            )

            config = root / "config.toml"
            fake = Path(__file__).with_name("fake_agent.py").resolve()
            workspace = root / "workspace"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    poll_seconds = 300
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [agent]
                    command = ["{sys.executable}", "{fake}"]
                    timeout_minutes = 2

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    branch = "main"
                    """
                ),
                encoding="utf-8",
            )

            Controller(load_config(config)).run_once()

            verify = root / "verify"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["schema"], 2)
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["evaluation"]["verdict"], "PASS")

    def test_task_executes_from_discovery_commit_even_if_main_advances(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code = (
                "from pathlib import Path; "
                "p=Path('src/result.txt'); p.parent.mkdir(parents=True, exist_ok=True); "
                "p.write_text(Path('value.txt').read_text())"
            )
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "copy-value"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(code)}]
                idempotent = true
                max_attempts = 1

                [[evaluators]]
                id = "result-exists"
                type = "file_exists"
                severity = "error"
                path = "src/result.txt"
                +++
                Execute against the commit where this task was discovered.
                """
            )
            remote = seed_remote(root, task)
            seed = root / "seed"
            (seed / "value.txt").write_text("A\n", encoding="utf-8")
            git("add", "value.txt", cwd=seed)
            git("commit", "-m", "value A", cwd=seed)
            git("push", "origin", "main", cwd=seed)
            source_sha = git("rev-parse", "HEAD", cwd=seed).strip()

            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [execution]
                    backend = "direct"

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    branch = "main"
                    """
                ),
                encoding="utf-8",
            )
            controller = Controller(load_config(config))
            controller.scan_all()
            self.assertEqual(
                controller.state.get_task("demo", "TEST-001").source_sha,
                source_sha,
            )

            (seed / "value.txt").write_text("B\n", encoding="utf-8")
            git("add", "value.txt", cwd=seed)
            git("commit", "-m", "value B", cwd=seed)
            git("push", "origin", "main", cwd=seed)

            controller.run_once()

            verify = root / "verify-pinned"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            self.assertEqual(
                (verify / "src" / "result.txt").read_text(encoding="utf-8"),
                "A\n",
            )
            self.assertEqual(
                (verify / "value.txt").read_text(encoding="utf-8"),
                "A\n",
            )
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["source_sha"], source_sha)

    def test_health_enabled_task_publishes_live_and_terminal_status(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code = (
                "from pathlib import Path; import json, time; "
                "h=Path('.agent/local/health.json'); h.parent.mkdir(parents=True, exist_ok=True); "
                "h.write_text(json.dumps({'processed': 1, 'total': 2, 'phase': 'scan'})); "
                "time.sleep(0.7); "
                "h.write_text(json.dumps({'processed': 2, 'total': 2, 'phase': 'done'})); "
                "p=Path('src/result.txt'); p.parent.mkdir(parents=True, exist_ok=True); "
                "p.write_text('done\\n'); time.sleep(0.7)"
            )
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "long-job"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(code)}]
                idempotent = true
                max_attempts = 1
                health = {{ path = ".agent/local/health.json", stale_after_seconds = 10, startup_grace_seconds = 2, poll_seconds = 0.5, progress_key = "processed", total_key = "total", phase_key = "phase", progress_stale_after_seconds = 10, status_publish_seconds = 30 }}

                [[evaluators]]
                id = "result"
                type = "file_exists"
                path = "src/result.txt"
                +++
                Run a health-enabled deterministic step.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [execution]
                    backend = "direct"

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    branch = "main"
                    """
                ),
                encoding="utf-8",
            )

            Controller(load_config(config)).run_once()

            verify = root / "verify-health-result"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["status_branch"], "status/TEST-001")
            health = payload["steps"][0]["health"]
            self.assertIsNotNone(health)
            self.assertEqual(health["progress"], 2)
            self.assertEqual(health["health_status"], "HEALTHY")
            self.assertFalse((verify / ".agent" / "local" / "health.json").exists())

            status_verify = root / "verify-health-status"
            git("clone", "--branch", "status/TEST-001", str(remote), str(status_verify))
            status = json.loads(
                (status_verify / ".agent" / "status" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(status["task_status"], "completed")
            self.assertEqual(status["result_branch"], "agent/TEST-001")
            self.assertEqual(status["health"]["progress"], 2)

    def test_scheduler_pause_blocks_new_dispatch_but_resume_runs_it(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code = (
                "from pathlib import Path; "
                "p=Path('src/result.txt'); p.parent.mkdir(parents=True, exist_ok=True); "
                "p.write_bytes(b'ran')"
            )
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "write"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(code)}]
                idempotent = true
                +++
                Dashboard pause test.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [execution]
                    backend = "direct"

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    """
                ),
                encoding="utf-8",
            )
            cfg = load_config(config)
            from salamanda.state import StateDB
            pre = StateDB(workspace / "state.sqlite3")
            pre.set_scheduler_paused(True)
            pre.close()

            Controller(cfg).run_once()
            state = StateDB(workspace / "state.sqlite3")
            try:
                self.assertEqual(state.get_task("demo", "TEST-001").status, "pending")
                state.set_scheduler_paused(False)
            finally:
                state.close()

            Controller(cfg).run_once()
            verify = root / "verify-dashboard-pause"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            self.assertEqual((verify / "src" / "result.txt").read_bytes(), b"ran")

    def test_step_plan_runs_without_agent_and_pushes_schema3_result(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            python_code = (
                "from pathlib import Path; "
                "p=Path('src/result.txt'); p.parent.mkdir(parents=True, exist_ok=True); "
                "p.write_text('from deterministic step\\n')"
            )
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                timeout_minutes = 2
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]
                test_commands = []
                commit_message = "task(TEST-001): deterministic"

                [[steps]]
                id = "write-result"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(python_code)}]
                cwd = "."
                idempotent = true
                max_attempts = 1

                [[steps]]
                id = "inspect-result"
                argv = [{json.dumps(sys.executable)}, "-c", "from pathlib import Path; assert Path('src/result.txt').exists()"]
                depends_on = ["write-result"]
                idempotent = true
                max_attempts = 1

                [[evaluators]]
                id = "result-exists"
                type = "file_exists"
                severity = "error"
                path = "src/result.txt"
                +++
                # Objective
                Execute the exact deterministic step plan.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    poll_seconds = 300
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    branch = "main"
                    """
                ),
                encoding="utf-8",
            )

            Controller(load_config(config)).run_once()

            verify = root / "verify"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            self.assertEqual(
                (verify / "src" / "result.txt").read_text(encoding="utf-8"),
                "from deterministic step\n",
            )
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["schema"], 3)
            self.assertEqual(payload["execution_mode"], "steps")
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["evaluation"]["verdict"], "PASS")
            self.assertEqual(
                [step["status"] for step in payload["steps"]],
                ["succeeded", "succeeded"],
            )


    def test_failed_step_publishes_needs_gpt_without_raw_stdout(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            failing = (
                "print('SUPER_SECRET_TOKEN_123'); "
                "raise SystemExit(7)"
            )
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "fail"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(failing)}]
                idempotent = false
                max_attempts = 1
                +++
                Run the exact step and report evidence.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [execution]
                    backend = "direct"

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    """
                ),
                encoding="utf-8",
            )

            Controller(load_config(config)).run_once()

            verify = root / "verify-failure"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            summary = (
                verify / ".agent" / "results" / "TEST-001.summary.md"
            ).read_text(encoding="utf-8")
            self.assertEqual(payload["status"], "needs_gpt")
            self.assertIn("exited 7", payload["error"])
            self.assertNotIn("SUPER_SECRET_TOKEN_123", json.dumps(payload))
            self.assertNotIn("SUPER_SECRET_TOKEN_123", summary)

            from salamanda.state import StateDB

            state = StateDB(workspace / "state.sqlite3")
            try:
                self.assertEqual(
                    state.get_task("demo", "TEST-001").status,
                    "needs_gpt",
                )
            finally:
                state.close()

    def test_out_of_scope_step_is_reset_before_failure_publication(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mutate = (
                "from pathlib import Path; "
                "Path('forbidden.txt').write_text('must-not-publish')"
            )
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "mutate"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(mutate)}]
                idempotent = true
                max_attempts = 1
                +++
                This step intentionally violates scope for the test.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [execution]
                    backend = "direct"

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    """
                ),
                encoding="utf-8",
            )

            Controller(load_config(config)).run_once()

            verify = root / "verify-scope"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            self.assertFalse((verify / "forbidden.txt").exists())
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["status"], "needs_gpt")
            self.assertIn("forbidden.txt", payload["changed_paths"])
            self.assertEqual(payload["out_of_scope_paths"], ["forbidden.txt"])


    def test_direct_backend_restart_refuses_duplicate_retry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "uncertain"
                argv = [{json.dumps(sys.executable)}, "-c", "print('should not rerun')"]
                idempotent = true
                max_attempts = 2
                +++
                Simulate a controller restart with an unreattachable direct process.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 2

                    [execution]
                    backend = "direct"

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    """
                ),
                encoding="utf-8",
            )
            cfg = load_config(config)

            first = Controller(cfg)
            try:
                first.scan_all()
                self.assertEqual(
                    first.state.claim_task("demo", "TEST-001", 2),
                    1,
                )
                first.state.mark_step_running(
                    "demo",
                    "TEST-001",
                    "uncertain",
                    None,
                )
            finally:
                first.close()

            Controller(cfg).run_once()

            verify = root / "verify-direct-restart"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["status"], "needs_gpt")
            self.assertIn(
                "prior process may still be running",
                payload["error"],
            )

            from salamanda.state import StateDB

            state = StateDB(workspace / "state.sqlite3")
            try:
                task_row = state.get_task("demo", "TEST-001")
                step_row = state.get_step("demo", "TEST-001", "uncertain")
                self.assertEqual(task_row.attempts, 1)
                self.assertEqual(step_row.attempts, 1)
                self.assertEqual(step_row.status, "needs_gpt")
            finally:
                state.close()

    def test_full_resource_group_defers_without_fake_running_step(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "cpu-job"
                argv = [{json.dumps(sys.executable)}, "-c", "print('must not start yet')"]
                resource_group = "cpu-heavy"
                idempotent = true
                max_attempts = 1
                +++
                Wait until the resource group has capacity.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [execution]
                    backend = "direct"

                    [execution.resource_groups]
                    default = 1
                    cpu-heavy = 1

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    """
                ),
                encoding="utf-8",
            )
            controller = Controller(load_config(config))
            controller.resources.reserve("cpu-heavy", "external-owner")
            controller.run_once()

            from salamanda.state import StateDB

            state = StateDB(workspace / "state.sqlite3")
            try:
                task_row = state.get_task("demo", "TEST-001")
                step_row = state.get_step("demo", "TEST-001", "cpu-job")
                self.assertEqual(task_row.status, "running")
                self.assertGreater(task_row.next_retry_at, 0)
                self.assertEqual(step_row.status, "pending")
                self.assertEqual(step_row.attempts, 0)
                self.assertIsNone(step_row.unit_name)
            finally:
                state.close()

    def test_retry_delay_defers_second_attempt_without_blocking_run_once(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "retry-later"
                argv = [{json.dumps(sys.executable)}, "-c", "raise SystemExit(7)"]
                idempotent = true
                max_attempts = 2
                retry_delay_seconds = 3600
                +++
                Defer the retry rather than sleeping in the worker.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 2

                    [execution]
                    backend = "direct"

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    """
                ),
                encoding="utf-8",
            )

            Controller(load_config(config)).run_once()

            from salamanda.state import StateDB

            state = StateDB(workspace / "state.sqlite3")
            try:
                task_row = state.get_task("demo", "TEST-001")
                step_row = state.get_step(
                    "demo", "TEST-001", "retry-later"
                )
                self.assertEqual(task_row.status, "running")
                self.assertGreater(task_row.next_retry_at, 0)
                self.assertEqual(task_row.attempts, 1)
                self.assertEqual(step_row.status, "pending")
                self.assertEqual(step_row.attempts, 1)
                self.assertEqual(state.list_recoverable_plans(), [])
            finally:
                state.close()

    def test_exit_code_branch_runs_only_matching_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            probe = "raise SystemExit(10)"
            write_zero = (
                "from pathlib import Path; "
                "p=Path('src/zero.txt'); p.parent.mkdir(parents=True, exist_ok=True); "
                "p.write_text('wrong')"
            )
            write_ten = (
                "from pathlib import Path; "
                "p=Path('src/ten.txt'); p.parent.mkdir(parents=True, exist_ok=True); "
                "p.write_text('right')"
            )
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "probe"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(probe)}]
                success_exit_codes = [0, 10]
                idempotent = true
                max_attempts = 1

                [[steps]]
                id = "zero-branch"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(write_zero)}]
                depends_on = ["probe"]
                when = {{ step = "probe", exit_codes = [0] }}
                idempotent = true
                max_attempts = 1

                [[steps]]
                id = "ten-branch"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(write_ten)}]
                depends_on = ["probe"]
                when = {{ step = "probe", exit_codes = [10] }}
                idempotent = true
                max_attempts = 1

                [[evaluators]]
                id = "ten-result"
                type = "file_exists"
                severity = "error"
                path = "src/ten.txt"
                +++
                Follow the predeclared exit-code decision tree.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [execution]
                    backend = "direct"

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    """
                ),
                encoding="utf-8",
            )

            Controller(load_config(config)).run_once()

            verify = root / "verify-branch"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            self.assertFalse((verify / "src" / "zero.txt").exists())
            self.assertEqual(
                (verify / "src" / "ten.txt").read_text(),
                "right",
            )
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["status"], "completed")
            by_id = {step["step_id"]: step for step in payload["steps"]}
            self.assertEqual(by_id["probe"]["exit_code"], 10)
            self.assertEqual(by_id["zero-branch"]["status"], "skipped")
            self.assertEqual(by_id["ten-branch"]["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()
