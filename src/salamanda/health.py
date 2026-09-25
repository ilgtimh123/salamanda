from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable
import json
import os
import threading
import time

from .state import StateDB
from .task import HealthSpec


class StaleHealthMonitor(RuntimeError):
    """A health monitor belongs to an execution attempt that is no longer current."""


@dataclass(frozen=True)
class HealthSnapshot:
    health_status: str
    heartbeat_status: str
    progress_status: str
    observed_at: float
    path: str
    heartbeat_at: float | None
    heartbeat_age_seconds: float | None
    progress: float | int | None
    total: float | int | None
    percent: float | None
    phase: str | None
    last_progress_change_at: float | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _lookup(value: Any, key: str | None) -> Any:
    if key is None:
        return None
    current = value
    if key in {"", "$"}:
        return current
    for part in key.removeprefix("$.").split("."):
        if isinstance(current, dict):
            if part not in current:
                raise KeyError(part)
            current = current[part]
        elif isinstance(current, list):
            current = current[int(part)]
        else:
            raise KeyError(part)
    return current


def _safe_health_path(worktree: Path, relative: str) -> Path:
    root = worktree.resolve()
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"unsafe health path: {relative!r}")
    resolved = (worktree / candidate).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"health path escapes worktree: {relative!r}")
    return resolved


def _numeric(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _previous_dict(previous_json: str | None) -> dict[str, Any]:
    if not previous_json:
        return {}
    try:
        value = json.loads(previous_json)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def sample_health(
    *,
    worktree: Path,
    spec: HealthSpec,
    started_at: float,
    previous_json: str | None = None,
    now: float | None = None,
) -> HealthSnapshot:
    now = time.time() if now is None else float(now)
    path = _safe_health_path(worktree, spec.path)
    previous = _previous_dict(previous_json)
    previous_progress = previous.get("progress")
    previous_change = previous.get("last_progress_change_at")

    if not path.is_file():
        age = max(0.0, now - started_at)
        starting = age <= spec.startup_grace_seconds
        return HealthSnapshot(
            health_status="STARTING" if starting else "STALLED",
            heartbeat_status="MISSING",
            progress_status="UNKNOWN" if spec.progress_key else "NOT_CONFIGURED",
            observed_at=now,
            path=spec.path,
            heartbeat_at=None,
            heartbeat_age_seconds=None,
            progress=None,
            total=None,
            percent=None,
            phase=None,
            last_progress_change_at=(
                float(previous_change) if isinstance(previous_change, (int, float)) else None
            ),
            reason=(
                "health file not created yet"
                if starting
                else "health file missing beyond startup grace"
            ),
        )

    stat = path.stat()
    heartbeat_at = float(stat.st_mtime)
    heartbeat_age = max(0.0, now - heartbeat_at)
    heartbeat_status = (
        "FRESH" if heartbeat_age <= spec.stale_after_seconds else "STALE"
    )

    payload: Any = None
    parse_error: str | None = None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        parse_error = f"{type(exc).__name__}: {exc}"

    progress: float | int | None = None
    total: float | int | None = None
    phase: str | None = None
    progress_status = "NOT_CONFIGURED" if spec.progress_key is None else "UNKNOWN"
    last_change: float | None = (
        float(previous_change) if isinstance(previous_change, (int, float)) else None
    )

    if parse_error is None:
        try:
            progress = _numeric(_lookup(payload, spec.progress_key))
        except (KeyError, IndexError, TypeError, ValueError):
            progress = None
        try:
            total = _numeric(_lookup(payload, spec.total_key))
        except (KeyError, IndexError, TypeError, ValueError):
            total = None
        if spec.phase_key is not None:
            try:
                raw_phase = _lookup(payload, spec.phase_key)
                if isinstance(raw_phase, str):
                    phase = raw_phase.replace("\x00", "")[:200]
            except (KeyError, IndexError, TypeError, ValueError):
                phase = None

        if spec.progress_key is not None:
            if progress is None:
                progress_status = "UNKNOWN"
            elif previous_progress is None:
                progress_status = "OBSERVED"
                last_change = now
            elif (
                isinstance(previous_progress, (int, float))
                and progress < previous_progress
            ):
                progress_status = "REGRESSED"
            elif progress != previous_progress:
                progress_status = "ADVANCING"
                last_change = now
            else:
                progress_status = "UNCHANGED"
                if last_change is None:
                    last_change = started_at

    percent: float | None = None
    if progress is not None and total is not None and total > 0:
        percent = max(0.0, min(100.0, float(progress) / float(total) * 100.0))

    progress_stalled = (
        spec.progress_stale_after_seconds is not None
        and spec.progress_key is not None
        and progress is not None
        and last_change is not None
        and now - last_change > spec.progress_stale_after_seconds
    )

    if heartbeat_status == "STALE":
        health_status = "STALLED"
        reason = (
            f"heartbeat stale for {heartbeat_age:.1f}s "
            f"(limit={spec.stale_after_seconds}s)"
        )
    elif parse_error is not None:
        health_status = "UNKNOWN"
        reason = f"health JSON unreadable: {parse_error}"
    elif progress_status == "REGRESSED":
        health_status = "UNKNOWN"
        reason = (
            f"progress regressed from {previous_progress!r} "
            f"to {progress!r}"
        )
    elif progress_stalled:
        health_status = "STALLED"
        reason = (
            f"progress unchanged for {now - last_change:.1f}s "
            f"(limit={spec.progress_stale_after_seconds}s)"
        )
    else:
        health_status = "HEALTHY"
        reason = "heartbeat fresh"
        if spec.progress_key is not None:
            reason += f"; progress={progress_status.lower()}"

    return HealthSnapshot(
        health_status=health_status,
        heartbeat_status=heartbeat_status,
        progress_status=progress_status,
        observed_at=now,
        path=spec.path,
        heartbeat_at=heartbeat_at,
        heartbeat_age_seconds=heartbeat_age,
        progress=progress,
        total=total,
        percent=percent,
        phase=phase,
        last_progress_change_at=last_change,
        reason=reason,
    )


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


class HealthMonitor:
    def __init__(
        self,
        *,
        worktree: Path,
        spec: HealthSpec,
        state: StateDB,
        repo_id: str,
        task_id: str,
        step_id: str,
        attempt_root: Path,
        started_at: float,
        publish_callback: Callable[[HealthSnapshot], None] | None = None,
    ):
        self.worktree = worktree
        self.spec = spec
        self.state = state
        self.repo_id = repo_id
        self.task_id = task_id
        self.step_id = step_id
        self.attempt_root = attempt_root
        self.started_at = started_at
        self.publish_callback = publish_callback
        initial = self.state.get_step(repo_id, task_id, step_id)
        if initial.status != "running" or initial.attempts < 1:
            raise RuntimeError(
                "health monitor requires a running step attempt; "
                f"status={initial.status!r} attempts={initial.attempts}"
            )
        self.expected_attempt = initial.attempts
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_publish_monotonic: float | None = None
        self._last_published_health: str | None = None

    def _current_row(self):
        row = self.state.get_step(self.repo_id, self.task_id, self.step_id)
        if row.status != "running" or row.attempts != self.expected_attempt:
            self._stop.set()
            raise StaleHealthMonitor(
                "health monitor fenced from a newer/non-running attempt: "
                f"expected_attempt={self.expected_attempt} "
                f"current_attempt={row.attempts} status={row.status}"
            )
        return row

    def poll_once(self, *, force_publish: bool = False) -> HealthSnapshot:
        row = self._current_row()
        snapshot = sample_health(
            worktree=self.worktree,
            spec=self.spec,
            started_at=self.started_at,
            previous_json=row.progress_json,
        )
        payload = snapshot.to_dict()
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)

        # The attempt check and state write must be one critical section. Without
        # this fence, a delayed monitor from attempt N can overwrite attempt N+1
        # after a retry/recovery transition.
        with self.state._lock:
            self._current_row()
            self.state.update_step_health(
                self.repo_id,
                self.task_id,
                self.step_id,
                snapshot.health_status,
                snapshot.heartbeat_at,
                serialized,
            )
        _atomic_json(self.attempt_root / "health.json", payload)

        now_mono = time.monotonic()
        status_changed = snapshot.health_status != self._last_published_health
        due = (
            self._last_publish_monotonic is None
            or now_mono - self._last_publish_monotonic >= self.spec.status_publish_seconds
        )
        if self.publish_callback is not None and (force_publish or status_changed or due):
            try:
                # Keep the attempt fence held across publication. This is
                # intentionally conservative: a retry/success transition must
                # not race past an already-started status publication and allow
                # the older attempt to become the newest remote status.
                with self.state._lock:
                    self._current_row()
                    self.publish_callback(snapshot)
                self._last_publish_monotonic = now_mono
                self._last_published_health = snapshot.health_status
                (self.attempt_root / "status_publish_error.txt").unlink(missing_ok=True)
            except StaleHealthMonitor:
                raise
            except Exception as exc:
                (self.attempt_root / "status_publish_error.txt").write_text(
                    f"{type(exc).__name__}: {exc}\n",
                    encoding="utf-8",
                )
        return snapshot

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except StaleHealthMonitor:
                return
            except Exception as exc:
                (self.attempt_root / "health_monitor_error.txt").write_text(
                    f"{type(exc).__name__}: {exc}\n",
                    encoding="utf-8",
                )
            self._stop.wait(self.spec.poll_seconds)

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("health monitor already started")
        self._thread = threading.Thread(
            target=self._run,
            name=f"health-{self.task_id}-{self.step_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(5.0, self.spec.poll_seconds + 2.0))
            if self._thread.is_alive():
                (self.attempt_root / "health_monitor_error.txt").write_text(
                    "health monitor did not stop before deadline; "
                    "skipping final poll to avoid concurrent status publishers\n",
                    encoding="utf-8",
                )
                return
        try:
            self.poll_once(force_publish=True)
        except StaleHealthMonitor:
            # Expected if the step transitioned while the monitor was stopping.
            return
        except Exception as exc:
            (self.attempt_root / "health_monitor_error.txt").write_text(
                f"{type(exc).__name__}: {exc}\n",
                encoding="utf-8",
            )
