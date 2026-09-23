from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from salamanda.config import ExecutionConfig, RuntimeProfile
from salamanda.executor import SystemdUserExecutor, build_environment
from salamanda.resource import ResourceManager
from salamanda.task import StepSpec


class ExecutionTests(unittest.TestCase):
    def test_runtime_profile_builds_environment_without_git_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / "runtime.env"
            env_file.write_text(
                "TOKEN=local-only\nexport MODE=prod\n",
                encoding="utf-8",
            )
            profile = RuntimeProfile(
                name="demo",
                path_prepend=("/opt/demo/bin",),
                environment=(("STATIC", "yes"),),
                env_file=env_file,
            )
            env = build_environment(
                profile,
                {"SALAMANDA_TASK_ID": "TASK-1"},
                base={"PATH": "/usr/bin"},
            )
            self.assertEqual(env["PATH"], "/opt/demo/bin:/usr/bin")
            self.assertEqual(env["TOKEN"], "local-only")
            self.assertEqual(env["MODE"], "prod")
            self.assertEqual(env["STATIC"], "yes")
            self.assertEqual(env["SALAMANDA_TASK_ID"], "TASK-1")

    def test_systemd_unit_name_is_deterministic_and_safe(self):
        one = SystemdUserExecutor.make_unit_name(
            "AI-comment",
            "TASK/unsafe chars",
            "step:1",
            2,
        )
        two = SystemdUserExecutor.make_unit_name(
            "AI-comment",
            "TASK/unsafe chars",
            "step:1",
            2,
        )
        self.assertEqual(one, two)
        self.assertTrue(one.startswith("salamanda-"))
        self.assertTrue(one.endswith(".service"))
        self.assertNotIn("/", one)
        self.assertNotIn(":", one)
        self.assertLess(len(one), 220)

    def test_systemd_executor_recovers_from_durable_runner_marker(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log_path = root / "attempt-1" / "stdout.log"
            log_path.parent.mkdir(parents=True)
            marker = log_path.parent / "runner-result.json"
            marker.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "returncode": 0,
                        "started_at": "x",
                        "finished_at": "y",
                    }
                ),
                encoding="utf-8",
            )
            executor = SystemdUserExecutor(
                ExecutionConfig(backend="systemd-user")
            )
            step = StepSpec(
                id="one",
                argv=("/bin/true",),
                cwd=".",
                depends_on=(),
                resource_group="default",
                profile="default",
                timeout_minutes=1,
                idempotent=True,
                max_attempts=2,
                retry_delay_seconds=0,
                success_exit_codes=(0,),
            )
            with patch.object(executor, "_journal_tail", return_value=""):
                result = executor.run_or_resume(
                    worktree=root,
                    step=step,
                    timeout_seconds=60,
                    log_path=log_path,
                    env_extra={},
                    profile=RuntimeProfile(name="default"),
                    unit_name="salamanda-test.service",
                    resume=True,
                )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.result, "success")

    @unittest.skipUnless(
        shutil.which("systemd-run")
        and Path(f"/run/user/{os.getuid()}/bus").is_socket(),
        "systemd user manager required",
    )
    def test_systemd_user_executor_runs_real_transient_step(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            step = StepSpec(
                id="real",
                argv=(
                    sys.executable,
                    "-c",
                    "from pathlib import Path; "
                    "Path('systemd-output.txt').write_text('ok')",
                ),
                cwd=".",
                depends_on=(),
                resource_group="default",
                profile="default",
                timeout_minutes=1,
                idempotent=True,
                max_attempts=2,
                retry_delay_seconds=0,
                success_exit_codes=(0,),
            )
            executor = SystemdUserExecutor(
                ExecutionConfig(
                    backend="systemd-user",
                    poll_seconds=0.1,
                    max_log_tail_bytes=10000,
                )
            )
            unit = executor.make_unit_name(
                "test",
                f"TASK-{root.name}",
                "real",
                1,
            )
            log_path = root / "attempt-1" / "stdout.log"
            try:
                result = executor.run_or_resume(
                    worktree=root,
                    step=step,
                    timeout_seconds=60,
                    log_path=log_path,
                    env_extra={},
                    profile=RuntimeProfile(name="default"),
                    unit_name=unit,
                    resume=False,
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.result, "success")
                self.assertEqual(
                    (root / "systemd-output.txt").read_text(),
                    "ok",
                )
                self.assertTrue(
                    (log_path.parent / "runner-result.json").exists()
                )
            finally:
                executor.cleanup(unit)

    def test_resource_manager_enforces_named_group_count(self):
        cfg = ExecutionConfig(
            backend="direct",
            resource_groups=(("default", 2), ("cpu-heavy", 1)),
        )
        manager = ResourceManager(cfg)
        self.assertEqual(manager.snapshot(), {})
        self.assertTrue(manager.try_acquire("cpu-heavy", "owner-1"))
        self.assertFalse(manager.try_acquire("cpu-heavy", "owner-2"))
        self.assertEqual(manager.snapshot(), {"cpu-heavy": 1})
        manager.release("cpu-heavy", "owner-1")
        self.assertTrue(manager.try_acquire("cpu-heavy", "owner-2"))
        manager.release("cpu-heavy", "owner-2")
        self.assertEqual(manager.snapshot(), {})

    def test_resource_manager_can_restore_existing_owner(self):
        cfg = ExecutionConfig(
            backend="direct",
            resource_groups=(("default", 2), ("cpu-heavy", 1)),
        )
        manager = ResourceManager(cfg)
        owner = manager.owner("repo", "TASK-1", "long", 1)
        manager.reserve("cpu-heavy", owner)
        self.assertEqual(manager.snapshot(), {"cpu-heavy": 1})
        self.assertEqual(
            manager.owner_snapshot(),
            {"cpu-heavy": (owner,)},
        )
        with manager.acquire("cpu-heavy", owner):
            self.assertEqual(manager.snapshot(), {"cpu-heavy": 1})
        self.assertEqual(manager.snapshot(), {})
        with manager.acquire("cpu-heavy", "owner-1"):
            self.assertEqual(manager.snapshot(), {"cpu-heavy": 1})
        self.assertEqual(manager.snapshot(), {})

    @unittest.skipUnless(
        sys.platform.startswith("linux")
        and shutil.which("systemd-run")
        and shutil.which("systemctl"),
        "systemd user services require Linux systemd",
    )
    def test_systemd_user_backend_executes_real_transient_step(self):
        probe = SystemdUserExecutor._run(
            ["systemctl", "--user", "is-system-running"],
            timeout=10,
        )
        if (
            probe.returncode not in {0, 1}
            or "Failed to connect to bus" in probe.stdout
            or "No such file or directory" in probe.stdout
        ):
            self.skipTest("systemd user manager unavailable")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worktree = root / "worktree"
            worktree.mkdir()
            artifacts = root / "artifacts"
            output = worktree / "result.txt"
            code = (
                "from pathlib import Path; "
                "Path('result.txt').write_text('systemd-ok\\n')"
            )
            step = StepSpec(
                id="systemd-real",
                argv=(sys.executable, "-c", code),
                cwd=".",
                depends_on=(),
                resource_group="default",
                profile="default",
                timeout_minutes=1,
                idempotent=True,
                max_attempts=1,
                retry_delay_seconds=0,
                success_exit_codes=(0,),
            )
            cfg = ExecutionConfig(
                backend="systemd-user",
                poll_seconds=0.1,
                max_log_tail_bytes=100_000,
            )
            executor = SystemdUserExecutor(cfg)
            unit = executor.make_unit_name(
                "testrepo",
                "SYSTEMD-INTEGRATION",
                step.id,
                1,
            )
            try:
                result = executor.run_or_resume(
                    worktree=worktree,
                    step=step,
                    timeout_seconds=30,
                    log_path=artifacts / "stdout.log",
                    env_extra={},
                    profile=RuntimeProfile(name="default"),
                    unit_name=unit,
                    resume=False,
                )
                self.assertEqual(result.returncode, 0)
                self.assertFalse(result.timed_out)
                self.assertEqual(output.read_text(), "systemd-ok\n")
                self.assertTrue(
                    (artifacts / "runner-result.json").is_file()
                )
            finally:
                executor.cleanup(unit)

    @unittest.skipUnless(
        sys.platform.startswith("linux")
        and shutil.which("systemd-run")
        and shutil.which("systemctl"),
        "systemd user services require Linux systemd",
    )
    def test_systemd_step_survives_launcher_death_and_reattaches(self):
        probe = SystemdUserExecutor._run(
            ["systemctl", "--user", "is-system-running"],
            timeout=10,
        )
        if (
            probe.returncode not in {0, 1}
            or "Failed to connect to bus" in probe.stdout
            or "No such file or directory" in probe.stdout
        ):
            self.skipTest("systemd user manager unavailable")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worktree = root / "worktree"
            worktree.mkdir()
            artifacts = root / "artifacts"
            output = worktree / "reattached.txt"
            code = (
                "import time; from pathlib import Path; "
                "time.sleep(1.2); "
                "Path('reattached.txt').write_text('survived\\n')"
            )
            step = StepSpec(
                id="survive-launcher",
                argv=(sys.executable, "-c", code),
                cwd=".",
                depends_on=(),
                resource_group="default",
                profile="default",
                timeout_minutes=1,
                idempotent=False,
                max_attempts=1,
                retry_delay_seconds=0,
                success_exit_codes=(0,),
            )
            cfg = ExecutionConfig(
                backend="systemd-user",
                poll_seconds=0.1,
                max_log_tail_bytes=100_000,
            )
            executor = SystemdUserExecutor(cfg)
            unit = executor.make_unit_name(
                "testrepo",
                "REATTACH-INTEGRATION",
                step.id,
                1,
            )
            helper_code = (
                "from pathlib import Path; "
                "from salamanda.config import ExecutionConfig, RuntimeProfile; "
                "from salamanda.executor import SystemdUserExecutor; "
                "from salamanda.task import StepSpec; "
                f"step=StepSpec(id='survive-launcher', argv={step.argv!r}, cwd='.', "
                "depends_on=(), resource_group='default', profile='default', "
                "timeout_minutes=1, idempotent=False, max_attempts=1, "
                "retry_delay_seconds=0, success_exit_codes=(0,)); "
                "cfg=ExecutionConfig(backend='systemd-user', poll_seconds=0.1, "
                "max_log_tail_bytes=100000); "
                "ex=SystemdUserExecutor(cfg); "
                f"ex.run_or_resume(worktree=Path({str(worktree)!r}), step=step, "
                "timeout_seconds=30, "
                f"log_path=Path({str(artifacts / 'stdout.log')!r}), "
                "env_extra={}, profile=RuntimeProfile(name='default'), "
                f"unit_name={unit!r}, resume=False)"
            )
            env = os.environ.copy()
            helper = subprocess.Popen(
                [sys.executable, "-c", helper_code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                deadline = time.time() + 5
                while time.time() < deadline:
                    try:
                        status = executor._show(unit)
                        if status.get("LoadState") == "loaded":
                            break
                    except Exception:
                        pass
                    time.sleep(0.05)
                else:
                    helper_output = helper.communicate(timeout=1)[0]
                    self.fail(
                        "transient unit never became visible; "
                        f"helper output={helper_output}"
                    )

                helper.terminate()
                helper.wait(timeout=5)
                if helper.stdout is not None:
                    helper.stdout.close()

                result = executor.run_or_resume(
                    worktree=worktree,
                    step=step,
                    timeout_seconds=30,
                    log_path=artifacts / "stdout.log",
                    env_extra={},
                    profile=RuntimeProfile(name="default"),
                    unit_name=unit,
                    resume=True,
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(output.read_text(), "survived\n")
                self.assertTrue(
                    (artifacts / "runner-result.json").is_file()
                )
            finally:
                if helper.poll() is None:
                    helper.kill()
                    helper.wait(timeout=5)
                if helper.stdout is not None and not helper.stdout.closed:
                    helper.stdout.close()
                executor.cleanup(unit)

    def test_recovered_resource_reservation_can_be_released(self):
        cfg = ExecutionConfig(
            backend="direct",
            resource_groups=(("default", 2), ("cpu-heavy", 1)),
        )
        manager = ResourceManager(cfg)
        owner = manager.owner("repo", "task", "step", 1)
        manager.reserve("cpu-heavy", owner)
        self.assertEqual(manager.snapshot(), {"cpu-heavy": 1})
        manager.release("cpu-heavy", owner)
        self.assertEqual(manager.snapshot(), {})


if __name__ == "__main__":
    unittest.main()
