from pathlib import Path
import textwrap

ROOT = Path(__file__).resolve().parents[1]


def replace_once(path: str, old: str, new: str) -> None:
    p = ROOT / path
    text = p.read_text(encoding="utf-8")
    if old not in text:
        raise RuntimeError(f"{path}: anchor missing: {old[:100]!r}")
    p.write_text(text.replace(old, new, 1), encoding="utf-8")


def write(path: str, content: str) -> None:
    p = ROOT / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")


# ---------------------------------------------------------------------------
# Progress regression is not forward progress.
# ---------------------------------------------------------------------------
replace_once(
    "src/salamanda/health.py",
    '''            elif progress != previous_progress:\n                progress_status = "ADVANCING"\n                last_change = now\n            else:\n''',
    '''            elif (\n                isinstance(previous_progress, (int, float))\n                and progress < previous_progress\n            ):\n                progress_status = "REGRESSED"\n            elif progress != previous_progress:\n                progress_status = "ADVANCING"\n                last_change = now\n            else:\n''',
)
replace_once(
    "src/salamanda/health.py",
    '''        elif parse_error is not None:\n            health_status = "UNKNOWN"\n            reason = f"health JSON unreadable: {parse_error}"\n        else:\n''',
    '''        elif parse_error is not None:\n            health_status = "UNKNOWN"\n            reason = f"health JSON unreadable: {parse_error}"\n        elif progress_status == "REGRESSED":\n            health_status = "UNKNOWN"\n            reason = (\n                f"progress regressed from {previous_progress!r} "\n                f"to {progress!r}"\n            )\n        else:\n''',
)

# Monitor must never block process start on Git network work, and stop must not
# race a still-running publisher with a second publisher.
replace_once(
    "src/salamanda/health.py",
    '''    def start(self) -> None:\n        if self._thread is not None:\n            raise RuntimeError("health monitor already started")\n        self.poll_once(force_publish=True)\n        self._thread = threading.Thread(\n            target=self._run,\n            name=f"health-{self.task_id}-{self.step_id}",\n            daemon=True,\n        )\n        self._thread.start()\n\n    def stop(self) -> None:\n        self._stop.set()\n        if self._thread is not None:\n            self._thread.join(timeout=max(2.0, self.spec.poll_seconds + 1.0))\n        try:\n            self.poll_once(force_publish=True)\n        except Exception as exc:\n            (self.attempt_root / "health_monitor_error.txt").write_text(\n                f"{type(exc).__name__}: {exc}\\n",\n                encoding="utf-8",\n            )\n''',
    '''    def start(self) -> None:\n        if self._thread is not None:\n            raise RuntimeError("health monitor already started")\n        self._thread = threading.Thread(\n            target=self._run,\n            name=f"health-{self.task_id}-{self.step_id}",\n            daemon=True,\n        )\n        self._thread.start()\n\n    def stop(self) -> None:\n        self._stop.set()\n        if self._thread is not None:\n            self._thread.join(timeout=max(5.0, self.spec.poll_seconds + 2.0))\n            if self._thread.is_alive():\n                (self.attempt_root / "health_monitor_error.txt").write_text(\n                    "health monitor did not stop before deadline; "\n                    "skipping final poll to avoid concurrent status publishers\\n",\n                    encoding="utf-8",\n                )\n                return\n        try:\n            self.poll_once(force_publish=True)\n        except Exception as exc:\n            (self.attempt_root / "health_monitor_error.txt").write_text(\n                f"{type(exc).__name__}: {exc}\\n",\n                encoding="utf-8",\n            )\n''',
)

# ---------------------------------------------------------------------------
# .agent/local is operational state: never include it in task diffs or result
# commits. Target projects do not need to modify their .gitignore.
# ---------------------------------------------------------------------------
replace_once(
    "src/salamanda/gitops.py",
    '''            paths.append(path)\n            i += 1\n        return sorted(set(paths))\n''',
    '''            if not (path == ".agent/local" or path.startswith(".agent/local/")):\n                paths.append(path)\n            i += 1\n        return sorted(set(paths))\n''',
)
replace_once(
    "src/salamanda/gitops.py",
    '''    def commit_and_push(worktree: Path, branch: str, message: str) -> str:\n        run(["git", "add", "-A"], cwd=worktree)\n''',
    '''    def commit_and_push(worktree: Path, branch: str, message: str) -> str:\n        run(\n            ["git", "add", "-A", "--", ".", ":(exclude).agent/local/**"],\n            cwd=worktree,\n        )\n''',
)

# Keep only current live status in the status branch history. Local SQLite and
# attempt artifacts remain the durable history.
replace_once(
    "src/salamanda/gitops.py",
    '''        if remote_exists:\n            run(["git", "checkout", "--quiet", "-B", branch, f"origin/{branch}"], cwd=clone)\n        elif local_exists:\n            run(["git", "checkout", "--quiet", branch], cwd=clone)\n        else:\n            base_exists = subprocess.run(\n                ["git", "cat-file", "-e", f"{base_ref}^{{commit}}"],\n                cwd=clone,\n                stdout=subprocess.DEVNULL,\n                stderr=subprocess.DEVNULL,\n            ).returncode == 0\n            start_ref = base_ref if base_exists else f"origin/{self.branch}"\n            run(["git", "checkout", "--quiet", "-B", branch, start_ref], cwd=clone)\n\n        run(["git", "reset", "--hard", "HEAD"], cwd=clone)\n        run(["git", "clean", "-fd"], cwd=clone)\n''',
    '''        remote_sha = None\n        if remote_exists:\n            remote_sha = run(\n                ["git", "rev-parse", f"origin/{branch}"],\n                cwd=clone,\n            ).strip()\n\n        base_exists = subprocess.run(\n            ["git", "cat-file", "-e", f"{base_ref}^{{commit}}"],\n            cwd=clone,\n            stdout=subprocess.DEVNULL,\n            stderr=subprocess.DEVNULL,\n        ).returncode == 0\n        start_ref = base_ref if base_exists else f"origin/{self.branch}"\n        run(["git", "checkout", "--quiet", "-B", branch, start_ref], cwd=clone)\n        run(["git", "clean", "-fd"], cwd=clone)\n''',
)
replace_once(
    "src/salamanda/gitops.py",
    '''        run(\n            ["git", "push", "--set-upstream", "origin", f"HEAD:{branch}"],\n            cwd=clone,\n            timeout=90,\n        )\n        return branch\n''',
    '''        push = ["git", "push", "--set-upstream"]\n        if remote_sha is not None:\n            push.append(f"--force-with-lease=refs/heads/{branch}:{remote_sha}")\n        push.extend(["origin", f"HEAD:{branch}"])\n        run(push, cwd=clone, timeout=90)\n        return branch\n''',
)

# ---------------------------------------------------------------------------
# Terminal state must supersede the last live "running" snapshot.
# ---------------------------------------------------------------------------
anchor = '''def _failure_report() -> EvaluationReport:\n    return EvaluationReport(verdict="FAIL", results=())\n\n\n'''
terminal_helper = '''def _publish_terminal_live_status(\n    *,\n    cfg: Config,\n    repo_cfg: RepoConfig,\n    repo: GitRepo,\n    task: TaskSpec,\n    state: StateDB,\n    final_status: str,\n    result_branch: str,\n) -> None:\n    if not any(step.health is not None for step in task.steps):\n        return\n    steps = _step_payload(state, repo_cfg.id, task.id)\n    health_rows = [row for row in steps if row.get("health") is not None]\n    health = health_rows[-1]["health"] if health_rows else None\n    task_row = state.get_task(repo_cfg.id, task.id)\n    payload = {\n        "schema": 1,\n        "task_id": task.id,\n        "task_hash": task.spec_hash,\n        "repo_id": repo_cfg.id,\n        "task_status": final_status,\n        "execution_backend": cfg.execution.backend,\n        "result_branch": result_branch,\n        "status_branch": f"status/{task.id}",\n        "source_sha": task_row.source_sha,\n        "health": health,\n        "steps": steps,\n        "updated_at": _utcnow(),\n    }\n    error_path = (\n        cfg.controller.workspace_root\n        / "artifacts"\n        / repo_cfg.id\n        / task.id\n        / "terminal_status_publish_error.txt"\n    )\n    try:\n        repo.publish_status(\n            task.id,\n            payload,\n            task_row.source_sha or task.base_branch or repo_cfg.branch,\n            cfg.controller.workspace_root / "status" / repo_cfg.id,\n        )\n        error_path.unlink(missing_ok=True)\n    except Exception as exc:\n        error_path.parent.mkdir(parents=True, exist_ok=True)\n        error_path.write_text(\n            f"{type(exc).__name__}: {exc}\\n",\n            encoding="utf-8",\n        )\n\n\n'''
replace_once("src/salamanda/plan_worker.py", anchor, anchor + terminal_helper)

replace_once(
    "src/salamanda/plan_worker.py",
    '''        outbox.remove(repo_cfg.id, task.id)\n        return WorkResult(\n''',
    '''        _publish_terminal_live_status(\n            cfg=cfg,\n            repo_cfg=repo_cfg,\n            repo=repo,\n            task=task,\n            state=state,\n            final_status=publication.final_status,\n            result_branch=branch,\n        )\n        outbox.remove(repo_cfg.id, task.id)\n        return WorkResult(\n''',
)

# ---------------------------------------------------------------------------
# Tests.
# ---------------------------------------------------------------------------
path = ROOT / "tests/test_health.py"
text = path.read_text(encoding="utf-8")
text = text.replace(
    '''    def test_stale_heartbeat_is_stalled(self):\n''',
    '''    def test_progress_regression_is_unknown_not_advancing(self):\n        with tempfile.TemporaryDirectory() as td:\n            root = Path(td)\n            path = root / "runtime" / "progress.json"\n            path.parent.mkdir()\n            path.write_text('{"processed": 4, "total": 10}', encoding="utf-8")\n            os.utime(path, (200, 200))\n            previous = json.dumps(\n                {"progress": 5, "last_progress_change_at": 190}\n            )\n            health = sample_health(\n                worktree=root,\n                spec=spec(),\n                started_at=100,\n                previous_json=previous,\n                now=205,\n            )\n            self.assertEqual(health.progress_status, "REGRESSED")\n            self.assertEqual(health.health_status, "UNKNOWN")\n            self.assertIn("regressed", health.reason)\n\n    def test_stale_heartbeat_is_stalled(self):\n''',
    1,
)
text = text.replace(
    '''    class HealthStateTests(unittest.TestCase):\n''',
    '''    class HealthStateTests(unittest.TestCase):\n''',
    1,
)
# Insert restart/no-policy tests before status publication class.
marker = '''\n\n    @unittest.skipUnless(subprocess.run(["which", "git"], stdout=subprocess.DEVNULL).returncode == 0, "git required")\n    class StatusPublicationTests(unittest.TestCase):\n'''
addition = r'''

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
'''
if marker not in text:
    raise RuntimeError("test_health status publication marker missing")
text = text.replace(marker, addition + marker, 1)
# Strengthen status branch test: republish and ensure history does not accumulate.
text = text.replace(
    '''                self.assertEqual(stored["health"]["health_status"], "STALLED")\n''',
    '''                self.assertEqual(stored["health"]["health_status"], "STALLED")\n\n                payload["health"] = {"health_status": "HEALTHY", "percent": 90.0}\n                repo.publish_status(\n                    "TASK-LIVE",\n                    payload,\n                    "main",\n                    root / "status-clones",\n                )\n                git("fetch", "origin", branch, cwd=verify)\n                git("reset", "--hard", f"origin/{branch}", cwd=verify)\n                updated = json.loads(\n                    (verify / ".agent" / "status" / "TASK-LIVE.json").read_text(\n                        encoding="utf-8"\n                    )\n                )\n                self.assertEqual(updated["health"]["health_status"], "HEALTHY")\n                main_sha = git("rev-parse", "origin/main", cwd=verify).strip()\n                status_sha = git("rev-parse", f"origin/{branch}", cwd=verify).strip()\n                self.assertEqual(\n                    git("rev-list", "--count", f"{main_sha}..{status_sha}", cwd=verify).strip(),\n                    "1",\n                )\n''',
    1,
)
path.write_text(text, encoding="utf-8")

# End-to-end controller integration with health file in reserved local namespace.
path = ROOT / "tests/test_integration.py"
text = path.read_text(encoding="utf-8")
marker = '''    def test_step_plan_runs_without_agent_and_pushes_schema3_result(self):\n'''
integration = r'''    def test_health_enabled_task_publishes_live_and_terminal_status(self):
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
                f"""\\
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
                    f"""\\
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

'''
if marker not in text:
    raise RuntimeError("integration marker missing")
text = text.replace(marker, integration + marker, 1)
path.write_text(text, encoding="utf-8")

# Documentation refinements.
for path, replacements in {
    "README.md": [
        (
            "  path = \"runtime/progress.json\",",
            "  path = \".agent/local/health.json\",",
        ),
        (
            "- fresh heartbeat + moving progress → `HEALTHY`;",
            "- fresh heartbeat + moving progress → `HEALTHY`;\n- a numeric progress counter moving backwards → `UNKNOWN` (`REGRESSED`);",
        ),
    ],
    "docs/TASK_FORMAT.md": [
        (
            "  \"processed\": 58213,",
            "  \"processed\": 58213,",
        ),
        (
            "Salamanda uses the file modification time as the heartbeat timestamp.",
            "Salamanda uses the file modification time as the heartbeat timestamp. The recommended location is `.agent/local/...`; this namespace is excluded from result diffs/commits so health/control-plane files do not become deliverables.",
        ),
    ],
    "docs/ARCHITECTURE.md": [
        (
            "The derived health state is `STARTING`, `HEALTHY`, `STALLED`, or `UNKNOWN`.",
            "The derived health state is `STARTING`, `HEALTHY`, `STALLED`, or `UNKNOWN`. A monotonic numeric progress counter moving backwards is `REGRESSED` and produces `UNKNOWN`, never `ADVANCING`.",
        ),
    ],
}.items():
    p = ROOT / path
    text = p.read_text(encoding="utf-8")
    for old, new in replacements:
        if old not in text:
            if old == new:
                continue
            raise RuntimeError(f"{path}: docs anchor missing: {old!r}")
        text = text.replace(old, new, 1)
    p.write_text(text, encoding="utf-8")

# Remove refinement machinery from the resulting verified commit.
(ROOT / "tools" / "refine_v04.py").unlink(missing_ok=True)
(ROOT / ".github" / "workflows" / "refine-v04.yml").unlink(missing_ok=True)
