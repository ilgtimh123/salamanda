from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def edit(path: str, old: str, new: str, *, count: int = 1) -> None:
    target = ROOT / path
    text = target.read_text(encoding="utf-8")
    actual = text.count(old)
    if actual != count:
        raise RuntimeError(f"{path}: expected {count}, found {actual}: {old[:140]!r}")
    target.write_text(text.replace(old, new, count), encoding="utf-8")


# ---------------------------------------------------------------------------
# P1: scheduler pause must be enforced by the claim UPDATE itself, not merely a
# SELECT on one StateDB connection. This closes the cross-connection race with
# the dashboard's pause request.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/state.py",
    '''                UPDATE task_state
                SET status='running',attempts=?,updated_at=?
                WHERE repo_id=? AND task_id=? AND status=?
                ''',
    '''                UPDATE task_state
                SET status='running',attempts=?,updated_at=?
                WHERE repo_id=? AND task_id=? AND status=?
                  AND (
                      ? = 0
                      OR NOT EXISTS (
                          SELECT 1 FROM control_state
                          WHERE key='scheduler_paused' AND value='1'
                      )
                  )
                ''',
)
edit(
    "src/salamanda/state.py",
    '''                    row["status"],
                ),
            )
''',
    '''                    row["status"],
                    1 if respect_scheduler_pause else 0,
                ),
            )
''',
)

# Repository identity changes must quarantine queued/publication work discovered
# under the old URL/branch before the clone is repointed.
insert_before = '''    def has_running_step(self, repo_id: str, task_id: str) -> bool:
'''
state_methods = '''    def repo_has_running_task(self, repo_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM task_state WHERE repo_id=? AND status='running' LIMIT 1",
                (repo_id,),
            ).fetchone()
            return row is not None

    def quarantine_repo_nonrunning_work(self, repo_id: str, reason: str) -> list[str]:
        """Move old-identity runnable/publication rows to NEEDS_GPT atomically."""
        now = time.time()
        with self._lock, self._conn:
            rows = self._conn.execute(
                """
                SELECT task_id FROM task_state
                WHERE repo_id=? AND status IN ('pending','retry','publish_pending')
                """,
                (repo_id,),
            ).fetchall()
            task_ids = [str(row["task_id"]) for row in rows]
            if task_ids:
                self._conn.execute(
                    """
                    UPDATE task_state
                    SET status='needs_gpt',last_error=?,updated_at=?
                    WHERE repo_id=? AND status IN ('pending','retry','publish_pending')
                    """,
                    (reason, now, repo_id),
                )
            return task_ids

'''
edit("src/salamanda/state.py", insert_before, state_methods + insert_before)

# ---------------------------------------------------------------------------
# P1: changing URL/branch for an ID cannot execute old queued specs in the new
# repository. Running work is allowed to finish on the old runtime; the update
# remains deferred and is retried afterwards.
# ---------------------------------------------------------------------------
old_update = '''            elif not self._same_repo_config(current.cfg, rc):
                if repo_id in self.active_repos:
                    log.info("deferring repository update while task is active repo=%s", repo_id)
                    self._deferred_registry_sync = True
                else:
                    git = GitRepo(
                        self.cfg.controller.workspace_root / "repos" / rc.id,
                        rc.url,
                        rc.branch,
                        self.cfg.controller.git_fetch_timeout_seconds,
                    )
                    git.reconfigure_origin()
                    self.repos[repo_id] = RepoRuntime(rc, git, now)
                    log.info("repository hot-updated repo=%s branch=%s", repo_id, rc.branch)
'''
new_update = '''            elif not self._same_repo_config(current.cfg, rc):
                identity_changed = (
                    current.cfg.url != rc.url or current.cfg.branch != rc.branch
                )
                running_old_identity = (
                    identity_changed and self.state.repo_has_running_task(repo_id)
                )
                if repo_id in self.active_repos or running_old_identity:
                    log.info(
                        "deferring repository update while old-identity task is active repo=%s",
                        repo_id,
                    )
                    self._deferred_registry_sync = True
                else:
                    if identity_changed:
                        reason = (
                            "repository identity changed; queued work discovered under "
                            "the previous URL/branch requires GPT review"
                        )
                        quarantined = self.state.quarantine_repo_nonrunning_work(
                            repo_id, reason
                        )
                        for task_id in quarantined:
                            self._task_specs.pop((repo_id, task_id), None)
                        if quarantined:
                            log.warning(
                                "quarantined old-identity work repo=%s tasks=%s",
                                repo_id,
                                ",".join(quarantined),
                            )
                    git = GitRepo(
                        self.cfg.controller.workspace_root / "repos" / rc.id,
                        rc.url,
                        rc.branch,
                        self.cfg.controller.git_fetch_timeout_seconds,
                    )
                    git.reconfigure_origin()
                    self.repos[repo_id] = RepoRuntime(rc, git, now)
                    log.info("repository hot-updated repo=%s branch=%s", repo_id, rc.branch)
'''
edit("src/salamanda/managed_controller.py", old_update, new_update)

# ---------------------------------------------------------------------------
# P1: managed destructive detection. Shell -c input is deliberately treated
# conservatively: if it contains a destructive command family anywhere, it
# requires explicit authorization. Common command wrappers recurse structurally.
# ---------------------------------------------------------------------------
old_shell = '''        if exe.startswith("mkfs"):
            return True
        if exe in {"bash", "sh", "zsh", "dash"}:
            for i, value in enumerate(lower):
                if value in {"-c", "--command"} and i + 1 < len(args):
                    try:
                        tokens = shlex.split(args[i + 1])
                    except ValueError:
                        return True
                    # Shell compound syntax is intentionally conservative: any
                    # destructive token sequence requires explicit authorization.
                    for separator in ("&&", ";", "||", "|"):
                        if separator in tokens:
                            chunks: list[list[str]] = []
                            current: list[str] = []
                            for token in tokens:
                                if token == separator:
                                    if current:
                                        chunks.append(current)
                                    current = []
                                else:
                                    current.append(token)
                            if current:
                                chunks.append(current)
                            return any(RepositoryRegistry._argv_is_destructive(chunk) for chunk in chunks)
                    return RepositoryRegistry._argv_is_destructive(tokens)
        joined = " ".join([exe, *lower])
        return "drop database" in joined or "truncate table" in joined
'''
new_shell = '''        if exe.startswith("mkfs"):
            return True
        if exe in {"command", "sudo", "doas", "nohup", "nice"}:
            rest = list(args)
            while rest and rest[0].startswith("-"):
                rest.pop(0)
            return RepositoryRegistry._argv_is_destructive(rest)
        if exe == "env":
            rest = list(args)
            while rest and (rest[0].startswith("-") or "=" in rest[0]):
                rest.pop(0)
            return RepositoryRegistry._argv_is_destructive(rest)
        if exe in {"bash", "sh", "zsh", "dash"}:
            for i, value in enumerate(lower):
                if value in {"-c", "--command"} and i + 1 < len(args):
                    script = args[i + 1]
                    # Shell syntax is too rich to safely normalize with shlex
                    # alone (`true; rm -rf`, newlines, command wrappers, eval,
                    # substitutions, etc.). Managed shell scripts that mention
                    # a destructive command family therefore require explicit
                    # destructive authorization. This intentionally favors a
                    # safe false-positive over an authorization bypass.
                    lowered_script = script.lower()
                    destructive_words = (
                        "rm ", "rm\t", "rm\n", "git clean", "git reset",
                        "mkfs", "drop database", "truncate table",
                    )
                    if any(word in lowered_script for word in destructive_words):
                        return True
                    try:
                        lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
                        lexer.whitespace_split = True
                        tokens = list(lexer)
                    except ValueError:
                        return True
                    return any(
                        RepositoryRegistry._argv_is_destructive([token])
                        for token in tokens
                        if token not in {"&&", ";", "||", "|", "&", "(" , ")"}
                    )
        joined = " ".join([exe, *lower])
        return "drop database" in joined or "truncate table" in joined
'''
edit("src/salamanda/repository_manager.py", old_shell, new_shell)

# Registry read-modify-write operations are serialized within the web process.
# RLock is required because set_enabled calls upsert.
for signature in (
    "    def upsert(\n",
    "    def set_enabled(self, repo_id: str, enabled: bool) -> ManagedRepo:\n",
    "    def request_scan(self, repo_id: str) -> ManagedRepo:\n",
    "    def remove(self, repo_id: str) -> None:\n",
):
    edit("src/salamanda/repository_manager.py", signature, "    @_registry_locked\n" + signature)
edit(
    "src/salamanda/repository_manager.py",
    '''PROJECT_CONTEXT_TEMPLATE = """# PROJECT CONTEXT
''',
    '''def _registry_locked(method):
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapped


PROJECT_CONTEXT_TEMPLATE = """# PROJECT CONTEXT
''',
)

# ---------------------------------------------------------------------------
# Health publisher shutdown uses a dedicated stop event. This closes the race
# where the publisher observed sampling-stop+empty and exited immediately before
# the final forced snapshot was enqueued.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/health.py",
    '''        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._publisher_thread: threading.Thread | None = None
''',
    '''        self._stop = threading.Event()
        self._publisher_stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._publisher_thread: threading.Thread | None = None
''',
)
edit(
    "src/salamanda/health.py",
    '''        while not self._stop.is_set() or not self._publish_queue.empty():
''',
    '''        while not self._publisher_stop.is_set() or not self._publish_queue.empty():
''',
)
old_stop = '''        self._stop.set()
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
'''
new_stop = '''        self._stop.set()
        sampling_stopped = True
        if self._thread is not None:
            self._thread.join(timeout=max(5.0, self.spec.poll_seconds + 2.0))
            if self._thread.is_alive():
                sampling_stopped = False
                self.attempt_root.mkdir(parents=True, exist_ok=True)
                (self.attempt_root / "health_monitor_error.txt").write_text(
                    "health sampling thread did not stop before deadline\n",
                    encoding="utf-8",
                )
        if sampling_stopped:
            try:
                self.poll_once(force_publish=True)
            except Exception as exc:
                self.attempt_root.mkdir(parents=True, exist_ok=True)
                (self.attempt_root / "health_monitor_error.txt").write_text(
                    f"{type(exc).__name__}: {exc}\n",
                    encoding="utf-8",
                )
        self._publisher_stop.set()
        if self._publisher_thread is not None:
            self._publisher_thread.join(timeout=35.0)
'''
edit("src/salamanda/health.py", old_stop, new_stop)

# Stale package-level version confused diagnostics.
edit(
    "src/salamanda/__init__.py",
    '__version__ = "0.1.0"\n',
    '__version__ = "0.6.0"\n',
)

# ---------------------------------------------------------------------------
# Regression coverage for the three P1 Codex findings and publisher shutdown.
# ---------------------------------------------------------------------------
tests = ROOT / "tests/test_audit_hardening.py"
t = tests.read_text(encoding="utf-8")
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
        import threading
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

print("Round 3 hardening applied")
