from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def edit(path: str, old: str, new: str, *, count: int = 1) -> None:
    target = ROOT / path
    text = target.read_text(encoding="utf-8")
    actual = text.count(old)
    if actual != count:
        raise RuntimeError(f"{path}: expected {count}, found {actual}: {old[:120]!r}")
    target.write_text(text.replace(old, new, count), encoding="utf-8")


# Health publication must never block the sampling thread. A dedicated publisher
# coalesces updates while local state/artifacts continue to advance on schedule.
edit(
    "src/salamanda/health.py",
    "import os\nimport threading\nimport time\n",
    "import os\nimport queue\nimport threading\nimport time\n",
)
health = ROOT / "src/salamanda/health.py"
text = health.read_text(encoding="utf-8")
start = text.index("class HealthMonitor:")
new_class = r'''class HealthMonitor:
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
        self._publisher_thread: threading.Thread | None = None
        self._publish_queue: queue.Queue[HealthSnapshot] = queue.Queue(maxsize=1)
        self._publish_state_lock = threading.Lock()
        self._last_publish_monotonic: float | None = None
        self._last_published_health: str | None = None
        self._last_enqueued_monotonic: float | None = None
        self._last_enqueued_health: str | None = None

    def _record_publish_error(self, exc: BaseException) -> None:
        self.attempt_root.mkdir(parents=True, exist_ok=True)
        (self.attempt_root / "status_publish_error.txt").write_text(
            f"{type(exc).__name__}: {exc}\n",
            encoding="utf-8",
        )

    def _enqueue_publish(self, snapshot: HealthSnapshot, *, force: bool) -> None:
        if self.publish_callback is None:
            return
        now_mono = time.monotonic()
        with self._publish_state_lock:
            reference_health = self._last_enqueued_health or self._last_published_health
            reference_time = self._last_enqueued_monotonic or self._last_publish_monotonic
            changed = snapshot.health_status != reference_health
            due = reference_time is None or now_mono - reference_time >= self.spec.status_publish_seconds
            if not (force or changed or due):
                return
            self._last_enqueued_health = snapshot.health_status
            self._last_enqueued_monotonic = now_mono

        # Keep only the latest status while GitHub is slow/unavailable. Sampling
        # and SQLite persistence never wait for a network operation.
        try:
            self._publish_queue.put_nowait(snapshot)
        except queue.Full:
            try:
                self._publish_queue.get_nowait()
                self._publish_queue.task_done()
            except queue.Empty:
                pass
            try:
                self._publish_queue.put_nowait(snapshot)
            except queue.Full:
                pass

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
        self._enqueue_publish(snapshot, force=force_publish)
        return snapshot

    def _publisher_run(self) -> None:
        while not self._stop.is_set() or not self._publish_queue.empty():
            try:
                snapshot = self._publish_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if self.publish_callback is not None:
                    self.publish_callback(snapshot)
                with self._publish_state_lock:
                    self._last_publish_monotonic = time.monotonic()
                    self._last_published_health = snapshot.health_status
                (self.attempt_root / "status_publish_error.txt").unlink(missing_ok=True)
            except Exception as exc:
                self._record_publish_error(exc)
            finally:
                self._publish_queue.task_done()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                self.attempt_root.mkdir(parents=True, exist_ok=True)
                (self.attempt_root / "health_monitor_error.txt").write_text(
                    f"{type(exc).__name__}: {exc}\n",
                    encoding="utf-8",
                )
            self._stop.wait(self.spec.poll_seconds)

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("health monitor already started")
        if self.publish_callback is not None:
            self._publisher_thread = threading.Thread(
                target=self._publisher_run,
                name=f"health-publisher-{self.task_id}-{self.step_id}",
                daemon=True,
            )
            self._publisher_thread.start()
        self._thread = threading.Thread(
            target=self._run,
            name=f"health-{self.task_id}-{self.step_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        # Stop sampling first, take one final local snapshot, then allow the
        # publisher to drain. Remote status publication is bounded separately
        # in GitRepo.publish_status, so shutdown cannot hang for ten minutes.
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(5.0, self.spec.poll_seconds + 2.0))
            if self._thread.is_alive():
                self.attempt_root.mkdir(parents=True, exist_ok=True)
                (self.attempt_root / "health_monitor_error.txt").write_text(
                    "health sampling thread did not stop before deadline\n",
                    encoding="utf-8",
                )
                return
        try:
            self.poll_once(force_publish=True)
        except Exception as exc:
            self.attempt_root.mkdir(parents=True, exist_ok=True)
            (self.attempt_root / "health_monitor_error.txt").write_text(
                f"{type(exc).__name__}: {exc}\n",
                encoding="utf-8",
            )
        if self._publisher_thread is not None:
            self._publisher_thread.join(timeout=35.0)
            if self._publisher_thread.is_alive():
                self.attempt_root.mkdir(parents=True, exist_ok=True)
                (self.attempt_root / "status_publish_error.txt").write_text(
                    "status publisher did not drain before 35s deadline\n",
                    encoding="utf-8",
                )
'''
health.write_text(text[:start] + new_class + "\n", encoding="utf-8")

# Health status publication is observational. Keep each network attempt bounded
# so task completion cannot be held hostage by a dead network for 10 minutes.
edit(
    "src/salamanda/gitops.py",
    '''        branch = f"status/{task_id}"\n        clone = status_root / task_id\n        status_root.mkdir(parents=True, exist_ok=True)\n\n        if not (clone / ".git").exists():\n''',
    '''        branch = f"status/{task_id}"\n        clone = status_root / task_id\n        status_root.mkdir(parents=True, exist_ok=True)\n        status_timeout = min(30, max(5, self.fetch_timeout))\n\n        if not (clone / ".git").exists():\n''',
)
edit(
    "src/salamanda/gitops.py",
    '''                timeout=max(self.fetch_timeout, 600),\n''',
    '''                timeout=status_timeout,\n''',
)
edit(
    "src/salamanda/gitops.py",
    '''            timeout=self.fetch_timeout,\n        )\n        remote_exists = subprocess.run(\n''',
    '''            timeout=status_timeout,\n        )\n        remote_exists = subprocess.run(\n''',
)
edit(
    "src/salamanda/gitops.py",
    '''        run(push, cwd=clone, timeout=90)\n        return branch\n''',
    '''        run(push, cwd=clone, timeout=status_timeout)\n        return branch\n''',
)

# Regression reason should cite the high-water threshold, not the immediately
# previous already-regressed value.
edit(
    "src/salamanda/health.py",
    '''            f"progress regressed from {previous_progress!r} "\n            f"to {progress!r}"\n''',
    '''            f"progress below high-water {high_water!r}; "\n            f"current={progress!r}"\n''',
)

# Test infrastructure should only run real-systemd tests when the user bus is
# actually reachable; rc=1 can also mean "Failed to connect to bus".
edit(
    "tests/test_execution.py",
    '''        if probe.returncode not in {0, 1}:\n            self.skipTest("systemd user manager unavailable")\n''',
    '''        if (\n            probe.returncode not in {0, 1}\n            or "Failed to connect to bus" in probe.stdout\n            or "No such file or directory" in probe.stdout\n        ):\n            self.skipTest("systemd user manager unavailable")\n''',
    count=2,
)

# Serialize repository-manager mutations at the web boundary. Reads remain
# lock-free and see atomically replaced registry files.
edit(
    "src/salamanda/webapp_v06.py",
    '''from typing import Any, Mapping\nimport os\nimport time\n''',
    '''from typing import Any, Mapping\nimport os\nimport threading\nimport time\n''',
)
edit(
    "src/salamanda/webapp_v06.py",
    '''    registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)\n    app.state.dashboard.repo_provider = registry.effective_configs\n''',
    '''    registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)\n    mutation_lock = threading.RLock()\n    app.state.dashboard.repo_provider = registry.effective_configs\n''',
)
# Activation is the only multi-step mutation (validate/install/upsert/scan); keep
# it serialized. Single registry mutations are internally atomic file replaces.
edit(
    "src/salamanda/webapp_v06.py",
    '''        try:\n            remote = registry.validate_remote(str(payload.get("url", "")), payload.get("branch"))\n            repo_id = str(payload.get("id") or remote["id"]).strip()\n''',
    '''        try:\n            with mutation_lock:\n                remote = registry.validate_remote(str(payload.get("url", "")), payload.get("branch"))\n                repo_id = str(payload.get("id") or remote["id"]).strip()\n''',
)
# The previous insertion only wraps the first two lines. Rather than re-indent the
# full route, remove it and use an explicit lock around the registry write phase.
edit(
    "src/salamanda/webapp_v06.py",
    '''            with mutation_lock:\n                remote = registry.validate_remote(str(payload.get("url", "")), payload.get("branch"))\n                repo_id = str(payload.get("id") or remote["id"]).strip()\n''',
    '''            remote = registry.validate_remote(str(payload.get("url", "")), payload.get("branch"))\n            repo_id = str(payload.get("id") or remote["id"]).strip()\n''',
)
edit(
    "src/salamanda/webapp_v06.py",
    '''            policy_result = None\n            if install_policy:\n                policy_result = registry.install_policy_to_remote(candidate)\n            repo = registry.upsert(\n''',
    '''            policy_result = None\n            with mutation_lock:\n                if install_policy:\n                    policy_result = registry.install_policy_to_remote(candidate)\n                repo = registry.upsert(\n''',
)
# Re-indent the upsert call plus scan/return block under the lock by replacing the
# exact generated section.
edit(
    "src/salamanda/webapp_v06.py",
    '''                repo_id=candidate.id,\n                url=candidate.url,\n                branch=candidate.branch,\n                enabled=True,\n                poll_seconds=candidate.poll_seconds,\n                task_glob=candidate.task_glob,\n                enforce_policy=candidate.enforce_policy,\n                install_policy=candidate.install_policy,\n            )\n            registry.request_scan(repo.id)\n            return {\n                "ok": True,\n                "repository": repo.__dict__,\n                "policy": policy_result,\n            }\n''',
    '''                    repo_id=candidate.id,\n                    url=candidate.url,\n                    branch=candidate.branch,\n                    enabled=True,\n                    poll_seconds=candidate.poll_seconds,\n                    task_glob=candidate.task_glob,\n                    enforce_policy=candidate.enforce_policy,\n                    install_policy=candidate.install_policy,\n                )\n                registry.request_scan(repo.id)\n            return {\n                "ok": True,\n                "repository": repo.__dict__,\n                "policy": policy_result,\n            }\n''',
)

# Add a focused non-blocking health publisher test to the audit test file.
tests = ROOT / "tests/test_audit_hardening.py"
t = tests.read_text(encoding="utf-8")
insert = r'''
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
'''
marker = '\n\nif __name__ == "__main__":\n'
if marker not in t:
    raise RuntimeError("audit test insertion marker missing")
t = t.replace(marker, insert + marker, 1)
tests.write_text(t, encoding="utf-8")

print("Round 2 hardening applied")
