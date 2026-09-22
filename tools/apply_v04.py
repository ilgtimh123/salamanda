from __future__ import annotations

from pathlib import Path
import textwrap

ROOT = Path(__file__).resolve().parents[1]


def replace_once(path: str, old: str, new: str) -> None:
    p = ROOT / path
    text = p.read_text(encoding="utf-8")
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{path}: expected exactly one anchor, found {count}: {old[:80]!r}")
    p.write_text(text.replace(old, new, 1), encoding="utf-8")


def insert_before(path: str, marker: str, content: str) -> None:
    replace_once(path, marker, content + marker)


def write(path: str, content: str) -> None:
    p = ROOT / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")


# ---------------------------------------------------------------------------
# Task contract: declarative heartbeat/progress specification.
# ---------------------------------------------------------------------------
insert_before(
    "src/salamanda/task.py",
    "@dataclass(frozen=True)\nclass StepSpec:\n",
    '''@dataclass(frozen=True)\nclass HealthSpec:\n    path: str\n    stale_after_seconds: int\n    startup_grace_seconds: int\n    poll_seconds: float\n    progress_key: str | None\n    total_key: str | None\n    phase_key: str | None\n    progress_stale_after_seconds: int | None\n    status_publish_seconds: int\n\n\n''',
)
replace_once(
    "src/salamanda/task.py",
    "    success_exit_codes: tuple[int, ...]\n    when_step: str | None = None\n",
    "    success_exit_codes: tuple[int, ...]\n    health: HealthSpec | None = None\n    when_step: str | None = None\n",
)
insert_before(
    "src/salamanda/task.py",
    "def _parse_steps(path: Path, raw: Any) -> tuple[StepSpec, ...]:\n",
    '''def _parse_health(path: Path, step_id: str, raw: Any) -> HealthSpec | None:\n    if raw is None:\n        return None\n    if not isinstance(raw, dict):\n        raise ValueError(f"{path}: step {step_id!r} health must be a table")\n\n    health_type = str(raw.get("type", "json_file")).strip()\n    if health_type != "json_file":\n        raise ValueError(\n            f"{path}: step {step_id!r} health.type currently supports only 'json_file'"\n        )\n\n    health_path = str(raw.get("path", "")).strip()\n    candidate = Path(health_path)\n    if not health_path or candidate.is_absolute() or ".." in candidate.parts:\n        raise ValueError(\n            f"{path}: step {step_id!r} health.path must be a safe relative path"\n        )\n\n    stale_after = int(raw.get("stale_after_seconds", 0))\n    if stale_after < 1 or stale_after > 7 * 24 * 3600:\n        raise ValueError(\n            f"{path}: step {step_id!r} health.stale_after_seconds must be 1..604800"\n        )\n\n    startup_grace = int(raw.get("startup_grace_seconds", min(60, stale_after)))\n    if startup_grace < 0 or startup_grace > 7 * 24 * 3600:\n        raise ValueError(\n            f"{path}: step {step_id!r} health.startup_grace_seconds must be 0..604800"\n        )\n\n    poll_seconds = float(raw.get("poll_seconds", 5.0))\n    if poll_seconds < 0.5 or poll_seconds > 300:\n        raise ValueError(\n            f"{path}: step {step_id!r} health.poll_seconds must be 0.5..300"\n        )\n\n    progress_stale_raw = raw.get("progress_stale_after_seconds")\n    progress_stale = (\n        int(progress_stale_raw) if progress_stale_raw is not None else None\n    )\n    if progress_stale is not None and (progress_stale < 1 or progress_stale > 7 * 24 * 3600):\n        raise ValueError(\n            f"{path}: step {step_id!r} health.progress_stale_after_seconds must be 1..604800"\n        )\n\n    status_publish = int(raw.get("status_publish_seconds", 300))\n    if status_publish < 30 or status_publish > 3600:\n        raise ValueError(\n            f"{path}: step {step_id!r} health.status_publish_seconds must be 30..3600"\n        )\n\n    def optional_key(name: str) -> str | None:\n        value = raw.get(name)\n        if value is None:\n            return None\n        value = str(value).strip()\n        if not value:\n            raise ValueError(\n                f"{path}: step {step_id!r} health.{name} cannot be empty"\n            )\n        return value\n\n    return HealthSpec(\n        path=health_path,\n        stale_after_seconds=stale_after,\n        startup_grace_seconds=startup_grace,\n        poll_seconds=poll_seconds,\n        progress_key=optional_key("progress_key"),\n        total_key=optional_key("total_key"),\n        phase_key=optional_key("phase_key"),\n        progress_stale_after_seconds=progress_stale,\n        status_publish_seconds=status_publish,\n    )\n\n\n''',
)
replace_once(
    "src/salamanda/task.py",
    '''        profile = str(item.get("profile", "default")).strip()\n        if not RESOURCE_GROUP_RE.match(profile):\n            raise ValueError(f"{path}: invalid profile {profile!r}")\n\n        timeout = item.get("timeout_minutes")\n''',
    '''        profile = str(item.get("profile", "default")).strip()\n        if not RESOURCE_GROUP_RE.match(profile):\n            raise ValueError(f"{path}: invalid profile {profile!r}")\n\n        health = _parse_health(path, step_id, item.get("health"))\n\n        timeout = item.get("timeout_minutes")\n''',
)
replace_once(
    "src/salamanda/task.py",
    '''                retry_delay_seconds=retry_delay_seconds,\n                success_exit_codes=success_exit_codes,\n                when_step=when_step,\n''',
    '''                retry_delay_seconds=retry_delay_seconds,\n                success_exit_codes=success_exit_codes,\n                health=health,\n                when_step=when_step,\n''',
)

# ---------------------------------------------------------------------------
# SQLite: health is orthogonal to execution status and survives controller restarts.
# ---------------------------------------------------------------------------
replace_once(
    "src/salamanda/state.py",
    '''    started_at: float | None\n    finished_at: float | None\n\n\nclass StateDB:\n''',
    '''    started_at: float | None\n    finished_at: float | None\n    health_status: str | None\n    heartbeat_at: float | None\n    progress_json: str | None\n    health_updated_at: float | None\n\n\nclass StateDB:\n''',
)
replace_once(
    "src/salamanda/state.py",
    '''                    started_at REAL,\n                    finished_at REAL,\n                    updated_at REAL NOT NULL,\n''',
    '''                    started_at REAL,\n                    finished_at REAL,\n                    health_status TEXT,\n                    heartbeat_at REAL,\n                    progress_json TEXT,\n                    health_updated_at REAL,\n                    updated_at REAL NOT NULL,\n''',
)
replace_once(
    "src/salamanda/state.py",
    '''            if "source_sha" not in columns:\n                self._conn.execute(\n                    "ALTER TABLE task_state ADD COLUMN source_sha TEXT"\n                )\n\n    def close(self) -> None:\n''',
    '''            if "source_sha" not in columns:\n                self._conn.execute(\n                    "ALTER TABLE task_state ADD COLUMN source_sha TEXT"\n                )\n            step_columns = {\n                row["name"]\n                for row in self._conn.execute("PRAGMA table_info(step_state)")\n            }\n            for name, sql_type in (\n                ("health_status", "TEXT"),\n                ("heartbeat_at", "REAL"),\n                ("progress_json", "TEXT"),\n                ("health_updated_at", "REAL"),\n            ):\n                if name not in step_columns:\n                    self._conn.execute(\n                        f"ALTER TABLE step_state ADD COLUMN {name} {sql_type}"\n                    )\n\n    def close(self) -> None:\n''',
)
replace_once(
    "src/salamanda/state.py",
    '''                SELECT repo_id,task_id,step_id,status,attempts,unit_name,exit_code,\n                       last_error,started_at,finished_at\n                FROM step_state\n''',
    '''                SELECT repo_id,task_id,step_id,status,attempts,unit_name,exit_code,\n                       last_error,started_at,finished_at,health_status,heartbeat_at,\n                       progress_json,health_updated_at\n                FROM step_state\n''',
)
replace_once(
    "src/salamanda/state.py",
    '''                SELECT repo_id,task_id,step_id,status,attempts,unit_name,exit_code,\n                       last_error,started_at,finished_at\n                FROM step_state\n                WHERE repo_id=? AND task_id=?\n''',
    '''                SELECT repo_id,task_id,step_id,status,attempts,unit_name,exit_code,\n                       last_error,started_at,finished_at,health_status,heartbeat_at,\n                       progress_json,health_updated_at\n                FROM step_state\n                WHERE repo_id=? AND task_id=?\n''',
)
replace_once(
    "src/salamanda/state.py",
    '''                SET status='running',attempts=?,unit_name=?,exit_code=NULL,last_error=NULL,\n                    started_at=?,finished_at=NULL,updated_at=?\n''',
    '''                SET status='running',attempts=?,unit_name=?,exit_code=NULL,last_error=NULL,\n                    started_at=?,finished_at=NULL,health_status=NULL,heartbeat_at=NULL,\n                    progress_json=NULL,health_updated_at=NULL,updated_at=?\n''',
)
replace_once(
    "src/salamanda/state.py",
    '''                SET status='pending',unit_name=NULL,exit_code=NULL,last_error=?,\n                    started_at=NULL,finished_at=NULL,updated_at=?\n''',
    '''                SET status='pending',unit_name=NULL,exit_code=NULL,last_error=?,\n                    started_at=NULL,finished_at=NULL,health_status=NULL,heartbeat_at=NULL,\n                    progress_json=NULL,health_updated_at=NULL,updated_at=?\n''',
)
insert_before(
    "src/salamanda/state.py",
    "    def mark_step_skipped(\n",
    '''    def update_step_health(\n        self,\n        repo_id: str,\n        task_id: str,\n        step_id: str,\n        health_status: str,\n        heartbeat_at: float | None,\n        progress_json: str,\n    ) -> None:\n        now = time.time()\n        with self._lock, self._conn:\n            self._conn.execute(\n                """\n                UPDATE step_state\n                SET health_status=?,heartbeat_at=?,progress_json=?,\n                    health_updated_at=?,updated_at=?\n                WHERE repo_id=? AND task_id=? AND step_id=?\n                """,\n                (\n                    health_status,\n                    heartbeat_at,\n                    progress_json,\n                    now,\n                    now,\n                    repo_id,\n                    task_id,\n                    step_id,\n                ),\n            )\n\n''',
)

# ---------------------------------------------------------------------------
# Dedicated status branch publisher. It uses its own clone to avoid racing the
# controller's main clone/worktrees.
# ---------------------------------------------------------------------------
insert_before(
    "src/salamanda/gitops.py",
    "    @staticmethod\n    def write_result(worktree: Path, task_id: str, payload: dict) -> Path:\n",
    '''    def publish_status(\n        self,\n        task_id: str,\n        payload: dict,\n        base_ref: str,\n        status_root: Path,\n    ) -> str:\n        branch = f"status/{task_id}"\n        clone = status_root / task_id\n        status_root.mkdir(parents=True, exist_ok=True)\n\n        if not (clone / ".git").exists():\n            if clone.exists():\n                shutil.rmtree(clone)\n            run(\n                [\n                    "git",\n                    "clone",\n                    "--filter=blob:none",\n                    "--no-tags",\n                    self.url,\n                    str(clone),\n                ],\n                timeout=max(self.fetch_timeout, 600),\n            )\n            self._ensure_identity(clone)\n\n        run(\n            ["git", "fetch", "--quiet", "--prune", "--no-tags", "origin"],\n            cwd=clone,\n            timeout=self.fetch_timeout,\n        )\n        remote_exists = subprocess.run(\n            ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],\n            cwd=clone,\n        ).returncode == 0\n        local_exists = subprocess.run(\n            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],\n            cwd=clone,\n        ).returncode == 0\n\n        if remote_exists:\n            run(["git", "checkout", "--quiet", "-B", branch, f"origin/{branch}"], cwd=clone)\n        elif local_exists:\n            run(["git", "checkout", "--quiet", branch], cwd=clone)\n        else:\n            base_exists = subprocess.run(\n                ["git", "cat-file", "-e", f"{base_ref}^{{commit}}"],\n                cwd=clone,\n                stdout=subprocess.DEVNULL,\n                stderr=subprocess.DEVNULL,\n            ).returncode == 0\n            start_ref = base_ref if base_exists else f"origin/{self.branch}"\n            run(["git", "checkout", "--quiet", "-B", branch, start_ref], cwd=clone)\n\n        run(["git", "reset", "--hard", "HEAD"], cwd=clone)\n        run(["git", "clean", "-fd"], cwd=clone)\n        path = clone / ".agent" / "status" / f"{task_id}.json"\n        path.parent.mkdir(parents=True, exist_ok=True)\n        path.write_text(\n            json.dumps(payload, ensure_ascii=False, indent=2) + "\\n",\n            encoding="utf-8",\n        )\n        relative = path.relative_to(clone).as_posix()\n        run(["git", "add", "--", relative], cwd=clone)\n        staged = subprocess.run(\n            ["git", "diff", "--cached", "--quiet"], cwd=clone\n        ).returncode != 0\n        if staged:\n            health = str(payload.get("health", {}).get("health_status") or "UNKNOWN")\n            run(\n                ["git", "commit", "-m", f"status({task_id}): {health}"],\n                cwd=clone,\n                timeout=180,\n            )\n        run(\n            ["git", "push", "--set-upstream", "origin", f"HEAD:{branch}"],\n            cwd=clone,\n            timeout=90,\n        )\n        return branch\n\n''',
)

# ---------------------------------------------------------------------------
# Health sampler/monitor.
# ---------------------------------------------------------------------------
write(
    "src/salamanda/health.py",
    r'''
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
        elif progress_stalled:
            health_status = "STALLED"
            reason = (
                f"progress unchanged for {now - last_change:.1f}s "
                f"(limit={spec.progress_stale_after_seconds}s)"
            )
        elif parse_error is not None:
            health_status = "UNKNOWN"
            reason = f"health JSON unreadable: {parse_error}"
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
            self._stop = threading.Event()
            self._thread: threading.Thread | None = None
            self._last_publish_monotonic: float | None = None
            self._last_published_health: str | None = None

        def poll_once(self, *, force_publish: bool = False) -> HealthSnapshot:
            row = self.state.get_step(self.repo_id, self.task_id, self.step_id)
            snapshot = sample_health(
                worktree=self.worktree,
                spec=self.spec,
                started_at=self.started_at,
                previous_json=row.progress_json,
            )
            payload = snapshot.to_dict()
            serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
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
                    self.publish_callback(snapshot)
                    self._last_publish_monotonic = now_mono
                    self._last_published_health = snapshot.health_status
                    (self.attempt_root / "status_publish_error.txt").unlink(missing_ok=True)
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
                except Exception as exc:
                    (self.attempt_root / "health_monitor_error.txt").write_text(
                        f"{type(exc).__name__}: {exc}\n",
                        encoding="utf-8",
                    )
                self._stop.wait(self.spec.poll_seconds)

        def start(self) -> None:
            if self._thread is not None:
                raise RuntimeError("health monitor already started")
            self.poll_once(force_publish=True)
            self._thread = threading.Thread(
                target=self._run,
                name=f"health-{self.task_id}-{self.step_id}",
                daemon=True,
            )
            self._thread.start()

        def stop(self) -> None:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=max(2.0, self.spec.poll_seconds + 1.0))
            try:
                self.poll_once(force_publish=True)
            except Exception as exc:
                (self.attempt_root / "health_monitor_error.txt").write_text(
                    f"{type(exc).__name__}: {exc}\n",
                    encoding="utf-8",
                )
    ''',
)

# ---------------------------------------------------------------------------
# Plan worker: run health monitor beside the blocking executor, persist/publish
# status, and include the last health snapshot in terminal results.
# ---------------------------------------------------------------------------
replace_once(
    "src/salamanda/plan_worker.py",
    "from .gitops import GitRepo\n",
    "from .gitops import GitRepo\nfrom .health import HealthMonitor\n",
)
replace_once(
    "src/salamanda/plan_worker.py",
    '''        "unit_name": unit_name,\n        "started_at": _utcnow(),\n''',
    '''        "unit_name": unit_name,\n        "health": (\n            {\n                "path": step.health.path,\n                "stale_after_seconds": step.health.stale_after_seconds,\n                "startup_grace_seconds": step.health.startup_grace_seconds,\n                "poll_seconds": step.health.poll_seconds,\n                "progress_key": step.health.progress_key,\n                "total_key": step.health.total_key,\n                "phase_key": step.health.phase_key,\n                "progress_stale_after_seconds": step.health.progress_stale_after_seconds,\n                "status_publish_seconds": step.health.status_publish_seconds,\n            }\n            if step.health is not None\n            else None\n        ),\n        "started_at": _utcnow(),\n''',
)
replace_once(
    "src/salamanda/plan_worker.py",
    '''def _step_payload(\n    state: StateDB,\n    repo_id: str,\n    task_id: str,\n) -> list[dict]:\n    rows = state.list_steps(repo_id, task_id)\n    return [\n        {\n            "step_id": row.step_id,\n            "status": row.status,\n            "attempts": row.attempts,\n            "unit_name": row.unit_name,\n            "exit_code": row.exit_code,\n            "last_error": row.last_error,\n        }\n        for row in rows\n    ]\n''',
    '''def _step_payload(\n    state: StateDB,\n    repo_id: str,\n    task_id: str,\n) -> list[dict]:\n    rows = state.list_steps(repo_id, task_id)\n    payload: list[dict] = []\n    for row in rows:\n        health = None\n        if row.progress_json:\n            try:\n                value = json.loads(row.progress_json)\n                health = value if isinstance(value, dict) else None\n            except (TypeError, ValueError, json.JSONDecodeError):\n                health = None\n        payload.append(\n            {\n                "step_id": row.step_id,\n                "status": row.status,\n                "attempts": row.attempts,\n                "unit_name": row.unit_name,\n                "exit_code": row.exit_code,\n                "last_error": row.last_error,\n                "health_status": row.health_status,\n                "heartbeat_at": row.heartbeat_at,\n                "health_updated_at": row.health_updated_at,\n                "health": health,\n            }\n        )\n    return payload\n''',
)

# Add live-status section to summaries.
replace_once(
    "src/salamanda/plan_worker.py",
    '''    if error:\n        clean = error.replace("\\x00", "")[-12000:]\n''',
    '''    health_rows = [row for row in steps if row.get("health") is not None]\n    if health_rows:\n        text += "\\n## Live health\\n\\n"\n        text += f"- Status branch: `status/{task.id}`\\n"\n        for row in health_rows:\n            health = row.get("health") or {}\n            percent = health.get("percent")\n            progress = (\n                f"{percent:.1f}%"\n                if isinstance(percent, (int, float))\n                else health.get("progress_status", "UNKNOWN")\n            )\n            text += (\n                f"- `{row['step_id']}`: **{health.get('health_status', 'UNKNOWN')}** "\n                f"({progress}) - {health.get('reason', '')}\\n"\n            )\n    if error:\n        clean = error.replace("\\x00", "")[-12000:]\n''',
)

# Inject health monitor setup immediately before executor try block.
replace_once(
    "src/salamanda/plan_worker.py",
    '''                timeout_minutes = (\n                    step.timeout_minutes\n                    or task.timeout_minutes\n                    or cfg.agent.timeout_minutes\n                )\n                try:\n                    execution = executor.run_or_resume(\n''',
    '''                timeout_minutes = (\n                    step.timeout_minutes\n                    or task.timeout_minutes\n                    or cfg.agent.timeout_minutes\n                )\n                health_monitor = None\n                if step.health is not None:\n                    def publish_health(snapshot):\n                        status_payload = {\n                            "schema": 1,\n                            "task_id": task.id,\n                            "task_hash": task.spec_hash,\n                            "repo_id": repo_cfg.id,\n                            "task_status": "running",\n                            "execution_backend": cfg.execution.backend,\n                            "result_branch": branch,\n                            "status_branch": f"status/{task.id}",\n                            "source_sha": task_row.source_sha,\n                            "step": {\n                                "id": step.id,\n                                "attempt": step_attempt,\n                                "status": "running",\n                            },\n                            "health": snapshot.to_dict(),\n                            "updated_at": _utcnow(),\n                        }\n                        repo.publish_status(\n                            task.id,\n                            status_payload,\n                            task_row.source_sha or base_ref,\n                            cfg.controller.workspace_root / "status" / repo_cfg.id,\n                        )\n\n                    running_row = state.get_step(\n                        repo_cfg.id, task.id, step.id\n                    )\n                    health_monitor = HealthMonitor(\n                        worktree=worktree,\n                        spec=step.health,\n                        state=state,\n                        repo_id=repo_cfg.id,\n                        task_id=task.id,\n                        step_id=step.id,\n                        attempt_root=attempt_root,\n                        started_at=running_row.started_at or 0.0,\n                        publish_callback=publish_health,\n                    )\n                    health_monitor.start()\n                try:\n                    execution = executor.run_or_resume(\n''',
)

# Add finally to the executor try/except chain before normal resource release.
needle = '''                    return _publish_staged(\n                        cfg=cfg,\n                        repo_cfg=repo_cfg,\n                        repo=repo,\n                        task=task,\n                        state=state,\n                        outbox=outbox,\n                        worktree=worktree,\n                        branch=branch,\n                    )\n\n                resources.release(\n                    step.resource_group,\n                    resource_owner,\n                )\n'''
replacement = '''                    return _publish_staged(\n                        cfg=cfg,\n                        repo_cfg=repo_cfg,\n                        repo=repo,\n                        task=task,\n                        state=state,\n                        outbox=outbox,\n                        worktree=worktree,\n                        branch=branch,\n                    )\n                finally:\n                    if health_monitor is not None:\n                        health_monitor.stop()\n\n                resources.release(\n                    step.resource_group,\n                    resource_owner,\n                )\n'''
# This anchor occurs more than once globally; target the first occurrence after executor block.
p = ROOT / "src/salamanda/plan_worker.py"
text = p.read_text(encoding="utf-8")
executor_pos = text.index("                health_monitor = None\n")
pos = text.find(needle, executor_pos)
if pos < 0:
    raise RuntimeError("plan_worker.py: executor-finally anchor not found")
p.write_text(text[:pos] + replacement + text[pos + len(needle):], encoding="utf-8")

# Add status branch to both failure and success manifests after base/source metadata.
replace_once(
    "src/salamanda/plan_worker.py",
    '''        "source_sha": task_row.source_sha,\n        "error": error[-16000:],\n''',
    '''        "source_sha": task_row.source_sha,\n        "status_branch": (\n            f"status/{task.id}" if any(step.health is not None for step in task.steps) else None\n        ),\n        "error": error[-16000:],\n''',
)
replace_once(
    "src/salamanda/plan_worker.py",
    '''        "source_sha": task_row.source_sha,\n            "changed_paths": changed,\n''',
    '''        "source_sha": task_row.source_sha,\n            "status_branch": (\n                f"status/{task.id}" if any(step.health is not None for step in task.steps) else None\n            ),\n            "changed_paths": changed,\n''',
)

# ---------------------------------------------------------------------------
# Tests: pure health semantics, state durability, parser validation, and real
# Git status branch publication using a local bare remote.
# ---------------------------------------------------------------------------
write(
    "tests/test_health.py",
    r'''
    from pathlib import Path
    import json
    import os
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


    @unittest.skipUnless(subprocess.run(["which", "git"], stdout=subprocess.DEVNULL).returncode == 0, "git required")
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
    ''',
)

# ---------------------------------------------------------------------------
# Documentation.
# ---------------------------------------------------------------------------
for path, section in {
    "README.md": r'''

## Long-job health supervision

A long-running step can declare a JSON heartbeat/progress file:

```toml
[[steps]]
id = "rescan"
argv = ["python", "scripts/rescan.py", "--all", "--resume"]
idempotent = true
max_attempts = 2

health = {
  path = "runtime/progress.json",
  stale_after_seconds = 1800,
  startup_grace_seconds = 120,
  poll_seconds = 5,
  progress_key = "processed",
  total_key = "total",
  phase_key = "phase",
  progress_stale_after_seconds = 3600,
  status_publish_seconds = 300
}
```

Salamanda treats heartbeat freshness and progress movement as separate signals:

- fresh heartbeat + moving progress → `HEALTHY`;
- missing heartbeat during startup grace → `STARTING`;
- stale/missing heartbeat after the configured limit → `STALLED`;
- fresh heartbeat but unchanged progress beyond its separate limit → `STALLED`;
- unreadable health JSON with a fresh file → `UNKNOWN`.

`STALLED` is observational by default. Salamanda does **not** kill or restart the process merely because health is stale. GPT remains responsible for deciding recovery policy.

Health state is persisted in SQLite and in the local attempt `health.json`. When configured, live snapshots are also published to a dedicated `status/<TASK-ID>` Git branch, so GPT can inspect progress while the result branch is still running.
''',
    "docs/ARCHITECTURE.md": r'''

## Long-job health model

Process liveness is not treated as proof of forward progress. Salamanda therefore tracks three independent concepts for a health-enabled step:

1. execution state (`pending/running/succeeded/...`);
2. heartbeat freshness (`MISSING/FRESH/STALE`);
3. progress movement (`NOT_CONFIGURED/UNKNOWN/OBSERVED/ADVANCING/UNCHANGED`).

The derived health state is `STARTING`, `HEALTHY`, `STALLED`, or `UNKNOWN`.

The monitor runs beside the blocking executor and stores each snapshot in SQLite plus the attempt artifact directory. After controller restart, a reattached systemd job receives a new monitor which starts from the persisted snapshot, so the last progress-change timestamp is not lost.

A stale health observation does not terminate the job. Automatic termination would turn a monitoring heuristic into a reasoning policy, which belongs in the GPT-authored task contract rather than the executor.

### Live Git status

Health-enabled tasks publish a compact sanitized snapshot on `status/<TASK-ID>` under `.agent/status/<TASK-ID>.json`. The status publisher uses a separate clone from execution worktrees, preventing a periodic status commit from racing files modified by the running task.

A health-state transition is published immediately; otherwise updates follow `status_publish_seconds`. Publication failure never stops the underlying job and is recorded locally for retry on the next health observation.
''',
    "docs/TASK_FORMAT.md": r'''

## Long-job health

A step may declare `health` as an inline TOML table. `type` currently defaults to and only supports `json_file`.

Required fields:

- `path`: safe relative path inside the worktree;
- `stale_after_seconds`: heartbeat/file-mtime age after which health becomes `STALLED`.

Optional fields:

- `startup_grace_seconds`: time allowed for the file to appear;
- `poll_seconds`: local sampling interval (0.5–300 seconds);
- `progress_key`: dotted JSON path for a numeric progress counter;
- `total_key`: dotted JSON path for a numeric total;
- `phase_key`: dotted JSON path for an intentionally public phase label;
- `progress_stale_after_seconds`: separate limit for unchanged progress while heartbeat remains fresh;
- `status_publish_seconds`: Git status publication interval, 30–3600 seconds, default 300.

Example health JSON:

```json
{
  "processed": 58213,
  "total": 100000,
  "phase": "classify"
}
```

Salamanda uses the file modification time as the heartbeat timestamp. It publishes only selected numeric progress/total values and the explicitly configured phase label, not the complete JSON file.

`STALLED` means "the declared health evidence is stale". It does not authorize Salamanda to kill, restart, or invent a recovery command.
''',
}.items():
    p = ROOT / path
    text = p.read_text(encoding="utf-8")
    heading = section.strip().splitlines()[0]
    if heading not in text:
        p.write_text(text.rstrip() + "\n" + textwrap.dedent(section).strip() + "\n", encoding="utf-8")

# Remove the one-shot patch machinery from the resulting code commit.
(ROOT / "tools" / "apply_v04.py").unlink(missing_ok=True)
(ROOT / ".github" / "workflows" / "apply-v04.yml").unlink(missing_ok=True)
