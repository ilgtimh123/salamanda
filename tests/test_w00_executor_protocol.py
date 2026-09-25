from __future__ import annotations

from pathlib import Path

import pytest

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


def _running_step(tmp_path: Path) -> tuple[StateDB, Path]:
    state = StateDB(tmp_path / "state.sqlite3")
    state.upsert_discovered("repo", "task", "task-hash", "result/task")
    state.sync_steps("repo", "task", ("step",))
    state.mark_step_running("repo", "task", "step", "unit-a1")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "health.json").write_text(
        '{"progress": 1, "total": 10}\n',
        encoding="utf-8",
    )
    return state, worktree


def test_health_monitor_updates_only_its_captured_attempt(tmp_path: Path) -> None:
    state, worktree = _running_step(tmp_path)
    try:
        monitor = HealthMonitor(
            worktree=worktree,
            spec=_health_spec(),
            state=state,
            repo_id="repo",
            task_id="task",
            step_id="step",
            attempt_root=tmp_path / "attempt-1",
            started_at=state.get_step("repo", "task", "step").started_at or 0.0,
        )
        snapshot = monitor.poll_once()
        assert snapshot.health_status == "HEALTHY"
        assert state.get_step("repo", "task", "step").health_status == "HEALTHY"
    finally:
        state.close()


def test_stale_health_monitor_cannot_overwrite_retry_attempt(tmp_path: Path) -> None:
    state, worktree = _running_step(tmp_path)
    try:
        monitor = HealthMonitor(
            worktree=worktree,
            spec=_health_spec(),
            state=state,
            repo_id="repo",
            task_id="task",
            step_id="step",
            attempt_root=tmp_path / "attempt-1",
            started_at=state.get_step("repo", "task", "step").started_at or 0.0,
        )
        assert monitor.expected_attempt == 1

        state.mark_step_pending("repo", "task", "step", "retry")
        state.mark_step_running("repo", "task", "step", "unit-a2")
        assert state.get_step("repo", "task", "step").attempts == 2

        with pytest.raises(StaleHealthMonitor):
            monitor.poll_once()

        current = state.get_step("repo", "task", "step")
        assert current.attempts == 2
        assert current.health_status is None
        assert current.progress_json is None
    finally:
        state.close()


def test_effect_key_is_stable_for_logical_step() -> None:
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
    assert first == second
    assert first.startswith("salamanda-effect-v1:")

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
    assert identity["effect_key"] == first
    assert identity["step_attempt"] == 3


def test_environment_fingerprint_changes_when_runtime_inputs_change(tmp_path: Path) -> None:
    executable = tmp_path / "runner"
    executable.write_bytes(b"version-one")
    env_file = tmp_path / "runtime.env"
    env_file.write_text("TOKEN=one\n", encoding="utf-8")

    first = environment_fingerprint(
        executable=executable,
        cwd=tmp_path,
        argv=("runner", "--mode", "test"),
        profile_name="default",
        profile_environment={"MODE": "one"},
        env_file=env_file,
    )
    same = environment_fingerprint(
        executable=executable,
        cwd=tmp_path,
        argv=("runner", "--mode", "test"),
        profile_name="default",
        profile_environment={"MODE": "one"},
        env_file=env_file,
    )
    assert first == same

    env_file.write_text("TOKEN=two\n", encoding="utf-8")
    changed = environment_fingerprint(
        executable=executable,
        cwd=tmp_path,
        argv=("runner", "--mode", "test"),
        profile_name="default",
        profile_environment={"MODE": "one"},
        env_file=env_file,
    )
    assert changed != first


def test_artifact_manifest_is_content_addressed(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    (root / "a.txt").write_text("alpha", encoding="utf-8")
    (root / "b.bin").write_bytes(b"beta")

    manifest = artifact_manifest(root)
    assert [row["path"] for row in manifest] == ["a.txt", "b.bin"]
    assert all(row["sha256"] for row in manifest)
    assert [row["size"] for row in manifest] == [5, 4]


def test_retry_policy_requires_both_transient_class_and_idempotency() -> None:
    assert auto_retry_allowed("TRANSIENT_INFRA", idempotent=True)
    assert not auto_retry_allowed("TRANSIENT_INFRA", idempotent=False)
    assert not auto_retry_allowed("TASK_FAILURE", idempotent=True)
