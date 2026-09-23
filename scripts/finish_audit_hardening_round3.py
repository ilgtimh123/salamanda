from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def replace_between(path: str, start_marker: str, end_marker: str, replacement: str) -> None:
    p = ROOT / path
    text = p.read_text(encoding="utf-8")
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    p.write_text(text[:start] + replacement + text[end:], encoding="utf-8")


# Verify the earlier round3 edits did actually run before continuing.
state = (ROOT / "src/salamanda/state.py").read_text(encoding="utf-8")
if "quarantine_repo_nonrunning_work" not in state or "key='scheduler_paused' AND value='1'" not in state:
    raise RuntimeError("round3 prerequisite state hardening did not apply")
repo_manager = (ROOT / "src/salamanda/repository_manager.py").read_text(encoding="utf-8")
if "def _registry_locked" not in repo_manager or "destructive_words = (" not in repo_manager:
    raise RuntimeError("round3 prerequisite repository hardening did not apply")

stop_replacement = '''        self._stop.set()
        sampling_stopped = True
        if self._thread is not None:
            self._thread.join(timeout=max(5.0, self.spec.poll_seconds + 2.0))
            if self._thread.is_alive():
                sampling_stopped = False
                self.attempt_root.mkdir(parents=True, exist_ok=True)
                (self.attempt_root / "health_monitor_error.txt").write_text(
                    "health sampling thread did not stop before deadline\\n",
                    encoding="utf-8",
                )
        if sampling_stopped:
            try:
                self.poll_once(force_publish=True)
            except Exception as exc:
                self.attempt_root.mkdir(parents=True, exist_ok=True)
                (self.attempt_root / "health_monitor_error.txt").write_text(
                    f"{type(exc).__name__}: {exc}\\n",
                    encoding="utf-8",
                )
        self._publisher_stop.set()
'''
replace_between(
    "src/salamanda/health.py",
    "        self._stop.set()\n",
    "        if self._publisher_thread is not None:\n",
    stop_replacement,
)

init = ROOT / "src/salamanda/__init__.py"
init_text = init.read_text(encoding="utf-8")
if '__version__ = "0.1.0"' in init_text:
    init.write_text(init_text.replace('__version__ = "0.1.0"', '__version__ = "0.6.0"'), encoding="utf-8")
elif '__version__ = "0.6.0"' not in init_text:
    raise RuntimeError("unexpected package version declaration")

# Append tests that the original round3 script had not reached.
tests = ROOT / "tests/test_audit_hardening.py"
t = tests.read_text(encoding="utf-8")
if "test_shell_destructive_detection_catches_attached_separators_and_wrappers" not in t:
    insert = r'''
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
'''
    marker = '\n\nif __name__ == "__main__":\n'
    if marker not in t:
        raise RuntimeError("audit test insertion marker missing")
    t = t.replace(marker, insert + marker, 1)
    tests.write_text(t, encoding="utf-8")

# Normalize only files touched by this patch.
for rel in (
    "src/salamanda/health.py",
    "src/salamanda/state.py",
    "src/salamanda/managed_controller.py",
    "src/salamanda/repository_manager.py",
    "src/salamanda/__init__.py",
    "tests/test_audit_hardening.py",
):
    p = ROOT / rel
    p.write_text(p.read_text(encoding="utf-8").rstrip() + "\n", encoding="utf-8")

print("Round 3 recovery/finalization applied")
