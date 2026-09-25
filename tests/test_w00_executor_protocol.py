from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest

from salamanda.health import HealthMonitor, StaleHealthMonitor
from salamanda.protocol import (
    artifact_manifest,
    auto_retry_allowed,
    environment_fingerprint,
    execution_identity,
    logical_effect_key,
)
from salamanda.state import StateDB
from salamanda.task import HealthSpec


def _health_spec() -> HealthSpec:
    return HealthSpec(
        path="health.json",
        stale_after_seconds=60,
        startup_grace_seconds=0,
        poll_seconds=0.5,
        progress_key="progress",
        total_key="total",
        phase_key=None,
        progress_stale_after_seconds=None,
        status_publish_seconds=30,
    )


def _running_step(root: Path) -> tuple[StateDB, Path]:
    state = StateDB(root / "state.sqlite3")
    state.upsert_discovered("repo", "task", "task-hash", "result/task")
    state.sync_steps("repo", "task", ("step",))
    state.mark_step_running("repo", "task", "step", "unit-a1")
    worktree = root / "worktree"
    worktree.mkdir()
    (worktree / "health.json").write_text(
        '{"progress": 1, "total": 10}\n',
        encoding="utf-8",
    )
    return state, worktree


class W00AttemptFenceTests(unittest.TestCase):
    def test_health_monitor_updates_only_its_captured_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, worktree = _running_step(root)
            try:
                monitor = HealthMonitor(
                    worktree=worktree,
                    spec=_health_spec(),
                    state=state,
                    repo_id="repo",
                    task_id="task",
                    step_id="step",
                    attempt_root=root / "attempt-1",
                    started_at=state.get_step("repo", "task", "step").started_at or 0.0,
                )
                snapshot = monitor.poll_once()
                self.assertEqual(snapshot.health_status, "HEALTHY")
                self.assertEqual(
                    state.get_step("repo", "task", "step").health_status,
                    "HEALTHY",
                )
            finally:
                state.close()

    def test_stale_health_monitor_cannot_overwrite_retry_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, worktree = _running_step(root)
            try:
                monitor = HealthMonitor(
                    worktree=worktree,
                    spec=_health_spec(),
                    state=state,
                    repo_id="repo",
                    task_id="task",
                    step_id="step",
                    attempt_root=root / "attempt-1",
                    started_at=state.get_step("repo", "task", "step").started_at or 0.0,
                )
                self.assertEqual(monitor.expected_attempt, 1)

                state.mark_step_pending("repo", "task", "step", "retry")
                state.mark_step_running("repo", "task", "step", "unit-a2")
                self.assertEqual(state.get_step("repo", "task", "step").attempts, 2)

                with self.assertRaises(StaleHealthMonitor):
                    monitor.poll_once()

                current = state.get_step("repo", "task", "step")
                self.assertEqual(current.attempts, 2)
                self.assertIsNone(current.health_status)
                self.assertIsNone(current.progress_json)
            finally:
                state.close()

    def test_attempt_transition_waits_for_inflight_status_publication(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, worktree = _running_step(root)
            entered = threading.Event()
            release = threading.Event()
            transitioned = threading.Event()
            errors: list[BaseException] = []

            def publish(_snapshot) -> None:
                entered.set()
                if not release.wait(timeout=3):
                    raise TimeoutError("test publication release timed out")

            try:
                monitor = HealthMonitor(
                    worktree=worktree,
                    spec=_health_spec(),
                    state=state,
                    repo_id="repo",
                    task_id="task",
                    step_id="step",
                    attempt_root=root / "attempt-1",
                    started_at=state.get_step("repo", "task", "step").started_at or 0.0,
                    publish_callback=publish,
                )

                def poll() -> None:
                    try:
                        monitor.poll_once()
                    except BaseException as exc:  # surfaced in the main test thread
                        errors.append(exc)

                def transition() -> None:
                    state.mark_step_pending("repo", "task", "step", "retry")
                    state.mark_step_running("repo", "task", "step", "unit-a2")
                    transitioned.set()

                poll_thread = threading.Thread(target=poll)
                poll_thread.start()
                self.assertTrue(entered.wait(timeout=2))

                transition_thread = threading.Thread(target=transition)
                transition_thread.start()
                time.sleep(0.05)
                self.assertFalse(
                    transitioned.is_set(),
                    "attempt transition raced past in-flight status publication",
                )

                release.set()
                poll_thread.join(timeout=2)
                transition_thread.join(timeout=2)
                self.assertFalse(poll_thread.is_alive())
                self.assertFalse(transition_thread.is_alive())
                self.assertFalse(errors)
                self.assertTrue(transitioned.is_set())
                self.assertEqual(state.get_step("repo", "task", "step").attempts, 2)
            finally:
                release.set()
                state.close()


class W00ProtocolPrimitiveTests(unittest.TestCase):
    def test_effect_key_is_stable_for_logical_step(self) -> None:
        first = logical_effect_key(
            repo_id="repo",
            task_id="task",
            task_hash="abc",
            step_id="upload",
        )
        second = logical_effect_key(
            repo_id="repo",
            task_id="task",
            task_hash="abc",
            step_id="upload",
        )
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("salamanda-effect-v1:"))

        identity = execution_identity(
            repo_id="repo",
            task_id="task",
            task_hash="abc",
            source_sha="0" * 40,
            task_attempt=2,
            step_id="upload",
            step_attempt=3,
            backend="systemd-user",
            unit_name="unit.service",
        )
        self.assertEqual(identity["effect_key"], first)
        self.assertEqual(identity["step_attempt"], 3)

    def test_environment_fingerprint_changes_when_runtime_inputs_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            executable = root / "runner"
            executable.write_bytes(b"version-one")
            env_file = root / "runtime.env"
            env_file.write_text("TOKEN=one\n", encoding="utf-8")

            first = environment_fingerprint(
                executable=executable,
                cwd=root,
                argv=("runner", "--mode", "test"),
                profile_name="default",
                profile_environment={"MODE": "one"},
                env_file=env_file,
            )
            same = environment_fingerprint(
                executable=executable,
                cwd=root,
                argv=("runner", "--mode", "test"),
                profile_name="default",
                profile_environment={"MODE": "one"},
                env_file=env_file,
            )
            self.assertEqual(first, same)

            env_file.write_text("TOKEN=two\n", encoding="utf-8")
            changed = environment_fingerprint(
                executable=executable,
                cwd=root,
                argv=("runner", "--mode", "test"),
                profile_name="default",
                profile_environment={"MODE": "one"},
                env_file=env_file,
            )
            self.assertNotEqual(changed, first)

    def test_artifact_manifest_is_content_addressed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "artifacts"
            root.mkdir()
            (root / "a.txt").write_text("alpha", encoding="utf-8")
            (root / "b.bin").write_bytes(b"beta")

            manifest = artifact_manifest(root)
            self.assertEqual([row["path"] for row in manifest], ["a.txt", "b.bin"])
            self.assertTrue(all(row["sha256"] for row in manifest))
            self.assertEqual([row["size"] for row in manifest], [5, 4])

    def test_retry_policy_requires_transient_class_and_idempotency(self) -> None:
        self.assertTrue(auto_retry_allowed("TRANSIENT_INFRA", idempotent=True))
        self.assertFalse(auto_retry_allowed("TRANSIENT_INFRA", idempotent=False))
        self.assertFalse(auto_retry_allowed("TASK_FAILURE", idempotent=True))


if __name__ == "__main__":
    unittest.main()
