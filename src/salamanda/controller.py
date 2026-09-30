from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import logging
import os
import threading
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .config import Config, RepoConfig
from .gitops import GitRepo
from .lifecycle import publish_task_lifecycle_status
from .plan_worker import execute_plan_task
from .resource import ResourceManager
from .state import StateDB
from .task import TaskSpec, parse_task
from .task_store import TaskStore
from .worker import execute_task


log = logging.getLogger("salamanda")


def _lock_file(fileobj) -> None:
    if os.name == "nt":
        fileobj.seek(0)
        try:
            msvcrt.locking(fileobj.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError(str(exc)) from exc
        return
    fcntl.flock(fileobj.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fileobj) -> None:
    if os.name == "nt":
        fileobj.seek(0)
        try:
            msvcrt.locking(fileobj.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    fcntl.flock(fileobj.fileno(), fcntl.LOCK_UN)


@dataclass
class RepoRuntime:
    cfg: RepoConfig
    git: GitRepo
    next_poll: float


class Controller:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        root = cfg.controller.workspace_root
        root.mkdir(parents=True, exist_ok=True)
        self._process_lock_file = (root / "controller.lock").open("a+")
        try:
            _lock_file(self._process_lock_file)
        except BlockingIOError as exc:
            self._process_lock_file.close()
            raise RuntimeError(
                f"another Salamanda controller already owns workspace {root}"
            ) from exc

        (root / "repos").mkdir(parents=True, exist_ok=True)
        (root / "runs").mkdir(parents=True, exist_ok=True)
        (root / "artifacts").mkdir(parents=True, exist_ok=True)
        self.task_store = TaskStore(root / "task_specs")
        self.state = StateDB(root / "state.sqlite3")
        recovered = self.state.recover_legacy_running()
        if recovered:
            log.warning(
                "recovered %d legacy task(s) left running by a previous controller process",
                recovered,
            )
        self.resources = ResourceManager(cfg.execution)
        self.pool = ThreadPoolExecutor(
            max_workers=cfg.controller.max_parallel_tasks,
            thread_name_prefix="salamanda-worker",
        )
        self.active: dict[tuple[str, str], Future] = {}
        self.active_repos: set[str] = set()
        self._task_specs: dict[tuple[str, str], TaskSpec] = {}
        self._lock = threading.RLock()

        enabled = [r for r in cfg.repos if r.enabled]
        now = time.monotonic()
        interval = cfg.controller.stagger_seconds
        if interval <= 0:
            interval = max(1, cfg.controller.poll_seconds // max(1, len(enabled)))
        self.repos: dict[str, RepoRuntime] = {}
        for i, rc in enumerate(enabled):
            git = GitRepo(
                root / "repos" / rc.id,
                rc.url,
                rc.branch,
                cfg.controller.git_fetch_timeout_seconds,
            )
            self.repos[rc.id] = RepoRuntime(rc, git, now + i * interval)

        self._load_recovery_specs()

    def _load_recovery_specs(self) -> None:
        for row in self.state.list_plan_snapshots_needed():
            try:
                task = self.task_store.load(
                    row.repo_id,
                    row.task_id,
                    row.spec_hash,
                )
                if task is None:
                    log.error(
                        "missing local task snapshot repo=%s task=%s",
                        row.repo_id,
                        row.task_id,
                    )
                    self.state.mark_needs_gpt(
                        row.repo_id,
                        row.task_id,
                        "running task cannot be recovered: immutable local task snapshot is missing",
                    )
                    continue
                if task.steps:
                    self.state.sync_steps(
                        row.repo_id,
                        row.task_id,
                        tuple(step.id for step in task.steps),
                    )
                    by_id = {step.id: step for step in task.steps}
                    for step_row in self.state.list_steps(
                        row.repo_id,
                        row.task_id,
                    ):
                        if (
                            step_row.status == "running"
                            and step_row.step_id in by_id
                        ):
                            step = by_id[step_row.step_id]
                            owner = self.resources.owner(
                                row.repo_id,
                                row.task_id,
                                step_row.step_id,
                                max(1, step_row.attempts),
                            )
                            self.resources.reserve(
                                step.resource_group,
                                owner,
                            )
                self._task_specs[(row.repo_id, row.task_id)] = task
            except Exception as exc:
                log.exception(
                    "failed loading task snapshot repo=%s task=%s",
                    row.repo_id,
                    row.task_id,
                )
                self.state.mark_needs_gpt(
                    row.repo_id,
                    row.task_id,
                    f"task snapshot recovery failed: {type(exc).__name__}: {exc}",
                )

    def close(self) -> None:
        self.pool.shutdown(wait=True, cancel_futures=False)
        self.state.close()
        try:
            _unlock_file(self._process_lock_file)
        finally:
            self._process_lock_file.close()

    def scan_repo(self, rr: RepoRuntime) -> None:
        try:
            sha = rr.git.fetch_and_ff()
            self.state.update_repo(rr.cfg.id, sha)
            files = sorted(rr.git.root.glob(rr.cfg.task_glob))
            for path in files:
                try:
                    task = parse_task(path)
                    if not task.is_pending:
                        continue
                    row = self.state.upsert_discovered(
                        rr.cfg.id,
                        task.id,
                        task.spec_hash,
                        task.result_branch,
                        task.priority,
                        sha,
                    )
                    if row.spec_hash != task.spec_hash:
                        log.error(
                            "%s: task id conflict task=%s original_hash=%s new_hash=%s",
                            rr.cfg.id,
                            task.id,
                            row.spec_hash,
                            task.spec_hash,
                        )
                        continue
                    self.task_store.persist(rr.cfg.id, task)
                    if task.steps:
                        self.state.sync_steps(
                            rr.cfg.id,
                            task.id,
                            tuple(step.id for step in task.steps),
                        )
                    self._task_specs[(rr.cfg.id, task.id)] = task
                except Exception as exc:
                    log.error("%s: invalid task %s: %s", rr.cfg.id, path, exc)
            log.info(
                "scan repo=%s sha=%s tasks=%d", rr.cfg.id, sha[:12], len(files)
            )
        except Exception as exc:
            self.state.update_repo(rr.cfg.id, None, str(exc))
            log.exception("scan failed repo=%s: %s", rr.cfg.id, exc)

    def scan_all(self) -> None:
        for rr in self.repos.values():
            self.scan_repo(rr)
            rr.next_poll = time.monotonic() + (
                rr.cfg.poll_seconds or self.cfg.controller.poll_seconds
            )

    def _reap(self) -> None:
        with self._lock:
            done = [key for key, fut in self.active.items() if fut.done()]
            for key in done:
                fut = self.active.pop(key)
                self.active_repos.discard(key[0])
                try:
                    result = fut.result()
                    if result.completed:
                        log.info(
                            "completed repo=%s task=%s branch=%s commit=%s",
                            key[0],
                            key[1],
                            result.branch,
                            result.commit,
                        )
                    else:
                        log.warning(
                            "task failed repo=%s task=%s error=%s",
                            key[0],
                            key[1],
                            result.error,
                        )
                except Exception as exc:
                    log.exception(
                        "worker crashed repo=%s task=%s", key[0], key[1]
                    )
                    task = self._task_specs.get(key)
                    error = f"worker crashed unexpectedly: {type(exc).__name__}: {exc}"
                    current = self.state.get_task(key[0], key[1])
                    if (
                        task
                        and task.steps
                        and (
                            self.state.has_running_step(*key)
                            or current.status == "publish_pending"
                        )
                    ):
                        log.warning(
                            "preserving recoverable plan repo=%s task=%s status=%s",
                            key[0],
                            key[1],
                            current.status,
                        )
                    else:
                        self.state.mark_needs_gpt(key[0], key[1], error)

    def _dispatch(self) -> None:
        with self._lock:
            capacity = self.cfg.controller.max_parallel_tasks - len(self.active)
            if capacity <= 0:
                return
            running_rows = self.state.list_recoverable_plans()
            rows = list(running_rows)
            seen = {(row.repo_id, row.task_id) for row in rows}
            if not self.state.is_scheduler_paused():
                for ready in self.state.list_ready(self.cfg.controller.max_attempts):
                    key = (ready.repo_id, ready.task_id)
                    if key not in seen:
                        rows.append(ready)
                        seen.add(key)

            for row in rows:
                if capacity <= 0:
                    break
                key = (row.repo_id, row.task_id)
                if key in self.active or row.repo_id in self.active_repos:
                    continue
                task = self._task_specs.get(key)
                rr = self.repos.get(row.repo_id)
                if not task or not rr:
                    continue

                if row.status in {"running", "publish_pending"}:
                    attempt = max(1, row.attempts)
                else:
                    claimed = self.state.claim_task(
                        row.repo_id,
                        row.task_id,
                        self.cfg.controller.max_attempts,
                    )
                    if claimed is None:
                        continue
                    attempt = claimed
                    publish_task_lifecycle_status(
                        cfg=self.cfg,
                        repo_cfg=rr.cfg,
                        repo=rr.git,
                        task=task,
                        state=self.state,
                        stage="QUEUED",
                        detail="task claimed by controller scheduler",
                    )

                try:
                    if task.steps:
                        fut = self.pool.submit(
                            execute_plan_task,
                            self.cfg,
                            rr.cfg,
                            rr.git,
                            task,
                            self.state,
                            attempt,
                            self.resources,
                        )
                    else:
                        fut = self.pool.submit(
                            execute_task,
                            self.cfg,
                            rr.cfg,
                            rr.git,
                            task,
                            self.state,
                            attempt,
                        )
                except Exception as exc:
                    self.state.mark_needs_gpt(
                        row.repo_id,
                        row.task_id,
                        f"worker submission failed: {type(exc).__name__}: {exc}",
                    )
                    log.exception(
                        "worker submission failed repo=%s task=%s",
                        row.repo_id,
                        row.task_id,
                    )
                    continue
                self.active[key] = fut
                self.active_repos.add(row.repo_id)
                capacity -= 1
                publish_task_lifecycle_status(
                    cfg=self.cfg,
                    repo_cfg=rr.cfg,
                    repo=rr.git,
                    task=task,
                    state=self.state,
                    stage="DISPATCHED",
                    detail="task submitted to controller worker pool",
                )
                log.info(
                    "dispatched repo=%s task=%s mode=%s",
                    row.repo_id,
                    row.task_id,
                    task.execution_mode,
                )

    def run_forever(self) -> None:
        log.info(
            "starting controller repos=%d poll=%ss parallel=%d",
            len(self.repos),
            self.cfg.controller.poll_seconds,
            self.cfg.controller.max_parallel_tasks,
        )
        try:
            while True:
                now = time.monotonic()
                for rr in self.repos.values():
                    if now >= rr.next_poll:
                        self.scan_repo(rr)
                        rr.next_poll = now + (
                            rr.cfg.poll_seconds
                            or self.cfg.controller.poll_seconds
                        )
                self._reap()
                self._dispatch()
                time.sleep(self.cfg.controller.scan_tick_seconds)
        finally:
            self.close()

    def run_once(self) -> None:
        try:
            self.scan_all()
            while True:
                self._reap()
                self._dispatch()
                if not self.active:
                    self._dispatch()
                    if not self.active:
                        break
                time.sleep(0.2)
        finally:
            self.close()
