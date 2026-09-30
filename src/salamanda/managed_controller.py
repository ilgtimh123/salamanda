from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import logging
import time

from .controller import Controller, RepoRuntime
from .environment_audit import audit_task_environment
from .lifecycle import publish_task_lifecycle_status
from .managed_state import ManagedStateDB
from .repository_manager_v061 import RepositoryRegistry, SafeGitRepo
from .task import parse_task


log = logging.getLogger("salamanda")


class ManagedController(Controller):
    """Controller with a persistent hot-reloadable repository registry."""

    def __init__(self, cfg):
        self.base_cfg = cfg
        self.registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)
        merged = replace(cfg, repos=self.registry.effective_configs())
        super().__init__(merged)

        # Capture the filesystem that actually owns the workspace. The server
        # also has an ExecStartPre mount guard, but that only protects startup.
        # This runtime guard prevents a later unmount from redirecting writes
        # into the underlying root filesystem at the same path.
        self._workspace_mountpoint = self._find_mountpoint(
            self.cfg.controller.workspace_root
        )
        self._workspace_mount_device = self._workspace_mountpoint.stat().st_dev

        # Use managed-state claims after base recovery has loaded immutable task
        # snapshots and reserved any persisted running-step resources.
        self.state.close()
        self.state = ManagedStateDB(cfg.controller.workspace_root / "state.sqlite3")

        # Base Controller deliberately knows nothing about registry identity
        # checks. Replace its lazy Git handles before the first scan.
        for repo_id, rr in list(self.repos.items()):
            rr.git = SafeGitRepo(
                self.cfg.controller.workspace_root / "repos" / rr.cfg.id,
                rr.cfg.url,
                rr.cfg.branch,
                self.cfg.controller.git_fetch_timeout_seconds,
            )
        self._registry_revision = self.registry.revision()
        self._scan_requests: dict[str, float] = {
            repo_id: repo.scan_requested_at
            for repo_id, repo in self.registry.effective().items()
        }

    @staticmethod
    def _find_mountpoint(path):
        current = path.resolve()
        while True:
            try:
                if current.is_mount():
                    break
            except NotImplementedError:
                return Path(current.anchor or current)
            parent = current.parent
            if parent == current:
                break
            current = parent
        return current

    def _assert_workspace_mount(self) -> None:
        mountpoint = self._workspace_mountpoint
        try:
            try:
                mounted = mountpoint.is_mount()
            except NotImplementedError:
                mounted = mountpoint == Path(mountpoint.anchor or mountpoint)
            if not mounted:
                raise RuntimeError(
                    f"workspace mount disappeared: {mountpoint}; refusing filesystem/state writes"
                )
            current_device = mountpoint.stat().st_dev
        except OSError as exc:
            raise RuntimeError(
                f"workspace mount is unavailable: {mountpoint}; refusing filesystem/state writes"
            ) from exc
        if current_device != self._workspace_mount_device:
            raise RuntimeError(
                "workspace mount device changed: "
                f"{mountpoint} expected_dev={self._workspace_mount_device} "
                f"current_dev={current_device}; refusing filesystem/state writes"
            )

    def _reap(self) -> None:
        # Base _reap can write failure/recovery state. Guard it as well as the
        # outer managed loop so run_once and future callers cannot bypass the
        # workspace mount fail-closed invariant.
        self._assert_workspace_mount()
        super()._reap()

    def _dispatch(self) -> None:
        # claim_task mutates SQLite before submitting work; never let a direct
        # call or run_once claim work after the workspace mount has disappeared.
        self._assert_workspace_mount()
        super()._dispatch()

    @staticmethod
    def _same_repo_config(a, b) -> bool:
        return (
            a.url == b.url
            and a.branch == b.branch
            and a.enabled == b.enabled
            and a.poll_seconds == b.poll_seconds
            and a.task_glob == b.task_glob
            and a.agent_command == b.agent_command
        )

    @staticmethod
    def _execution_context_changes(a, b) -> tuple[str, ...]:
        """Return fields whose change can make an already-queued task stale."""
        fields = ("url", "branch", "task_glob", "agent_command")
        return tuple(field for field in fields if getattr(a, field) != getattr(b, field))

    def _invalidate_stale_queued_tasks(self, repo_id: str, previous, current) -> int:
        """Fail closed when queued work was discovered under another repo context.

        A pending/retry row is tied to the immutable TaskSpec snapshot that was
        discovered under the old URL/branch/task glob. Reusing that snapshot
        after one of those fields changes can execute work that is no longer
        present on the configured branch. Move such rows to ``needs_gpt`` and
        discard the in-memory snapshot before the new runtime can dispatch.
        """
        changes = self._execution_context_changes(previous, current)
        if not changes:
            return 0

        reason = (
            "repository execution context changed while task was queued "
            f"({', '.join(changes)}); stale task snapshot invalidated. "
            "Re-scan the configured branch and create a new task ID if the work is still required."
        )
        invalidated = 0
        for row in self.state.snapshot().get("tasks", []):
            if row.get("repo_id") != repo_id or row.get("status") not in {"pending", "retry", "waiting_input"}:
                continue
            task_id = str(row["task_id"])
            self._task_specs.pop((repo_id, task_id), None)
            self.state.mark_needs_gpt(repo_id, task_id, reason)
            invalidated += 1

        if invalidated:
            log.warning(
                "invalidated %d stale queued task(s) after repository context change repo=%s fields=%s",
                invalidated,
                repo_id,
                ",".join(changes),
            )
        return invalidated

    def _sync_managed_repositories(self) -> None:
        revision = self.registry.revision()
        if revision == self._registry_revision:
            return

        effective = self.registry.effective()
        desired = {
            repo_id: repo.to_repo_config()
            for repo_id, repo in effective.items()
            if repo.enabled
        }
        now = time.monotonic()
        deferred = False

        for repo_id in list(self.repos):
            if repo_id in desired:
                continue
            if repo_id in self.active_repos:
                deferred = True
                log.info("deferring repository removal while task is active repo=%s", repo_id)
                continue
            self.repos.pop(repo_id, None)
            self._scan_requests.pop(repo_id, None)
            for key in [key for key in self._task_specs if key[0] == repo_id]:
                self._task_specs.pop(key, None)
            log.info("repository disabled/removed repo=%s", repo_id)

        for repo_id, rc in desired.items():
            current = self.repos.get(repo_id)
            if current is None:
                git = SafeGitRepo(
                    self.cfg.controller.workspace_root / "repos" / rc.id,
                    rc.url,
                    rc.branch,
                    self.cfg.controller.git_fetch_timeout_seconds,
                )
                self.repos[repo_id] = RepoRuntime(rc, git, now)
                log.info("repository hot-added repo=%s branch=%s", repo_id, rc.branch)
            elif not self._same_repo_config(current.cfg, rc):
                if repo_id in self.active_repos:
                    deferred = True
                    log.info("deferring repository update while task is active repo=%s", repo_id)
                else:
                    self._invalidate_stale_queued_tasks(repo_id, current.cfg, rc)
                    git = SafeGitRepo(
                        self.cfg.controller.workspace_root / "repos" / rc.id,
                        rc.url,
                        rc.branch,
                        self.cfg.controller.git_fetch_timeout_seconds,
                    )
                    self.repos[repo_id] = RepoRuntime(rc, git, now)
                    log.info("repository hot-updated repo=%s branch=%s", repo_id, rc.branch)

            requested = effective[repo_id].scan_requested_at
            previous = self._scan_requests.get(repo_id, 0.0)
            if requested > previous and repo_id in self.repos:
                self.repos[repo_id].next_poll = now
            self._scan_requests[repo_id] = requested

        # Do not acknowledge the registry generation while a change is deferred.
        # Otherwise the controller never retries it after the active task exits.
        if not deferred:
            self._registry_revision = revision

    @staticmethod
    def _environment_reason(audit: dict) -> str:
        lines = ["waiting for local environment input before dispatch"]
        for item in audit.get("blockers", []):
            message = str(item.get("message") or item.get("name") or "missing input")
            lines.append(f"- {message}")
        return "\n".join(lines)

    def _reconcile_task_environment(self, rr: RepoRuntime, task) -> dict:
        audit = audit_task_environment(self.base_cfg, rr.git.root, task)
        if audit.get("blockers"):
            reason = self._environment_reason(audit)
            changed = self.state.mark_waiting_input(rr.cfg.id, task.id, reason)
            if changed:
                log.warning(
                    "task waiting for environment input repo=%s task=%s blockers=%d",
                    rr.cfg.id,
                    task.id,
                    int(audit.get("blocking_count", 0)),
                )
        else:
            if self.state.mark_input_ready(rr.cfg.id, task.id):
                log.info(
                    "environment input ready; task returned to pending repo=%s task=%s",
                    rr.cfg.id,
                    task.id,
                )
        return audit

    def scan_repo(self, rr: RepoRuntime) -> None:
        self._assert_workspace_mount()
        try:
            sha = rr.git.fetch_and_ff()
            files = sorted(rr.git.root.glob(rr.cfg.task_glob))
            accepted = 0
            rejected = 0
            waiting_input = 0
            warning_count = 0
            rejected_messages: list[str] = []
            for path in files:
                self._assert_workspace_mount()
                task = None
                try:
                    task = self.registry.validate_task_preflight(
                        rr.cfg.id,
                        rr.git.root,
                        path,
                    )
                    if not task.is_pending:
                        continue
                    row = self.state.upsert_discovered(
                        rr.cfg.id,
                        task.id,
                        task.spec_hash,
                        task.result_branch,
                        task.priority,
                        sha,
                        str(path.relative_to(rr.git.root)).replace("\\", "/"),
                    )
                    if row.spec_hash != task.spec_hash:
                        message = (
                            f"task id conflict task={task.id} original_hash={row.spec_hash} "
                            f"new_hash={task.spec_hash}"
                        )
                        rejected_messages.append(message)
                        log.error("%s: %s", rr.cfg.id, message)
                        rejected += 1
                        continue
                    self.task_store.persist(rr.cfg.id, task)
                    if task.steps:
                        self.state.sync_steps(
                            rr.cfg.id,
                            task.id,
                            tuple(step.id for step in task.steps),
                        )
                    audit = self._reconcile_task_environment(rr, task)
                    waiting_input += int(bool(audit.get("blockers")))
                    warning_count += int(audit.get("warning_count", 0))
                    self._task_specs[(rr.cfg.id, task.id)] = task
                    publish_task_lifecycle_status(
                        cfg=self.cfg,
                        repo_cfg=rr.cfg,
                        repo=rr.git,
                        task=task,
                        state=self.state,
                        stage="VALIDATED",
                        detail="managed task parsed and policy preflight accepted",
                    )
                    accepted += 1
                except Exception as exc:
                    if task is None:
                        try:
                            parsed = parse_task(path)
                            if parsed.is_pending:
                                task = parsed
                        except Exception:
                            task = None
                    rejected += 1
                    message = f"rejected task {path.name}: {type(exc).__name__}: {exc}"
                    rejected_messages.append(message)
                    log.error("%s: %s", rr.cfg.id, message)

                    # If the task identity parsed, persist the rejection as a
                    # terminal discovery state. Downstream automation can then
                    # distinguish NEVER_DISPATCHED_REJECTED from a real
                    # execution that is still waiting for results.
                    if task is not None:
                        key = (rr.cfg.id, task.id)
                        self._task_specs.pop(key, None)
                        try:
                            relative = str(path.relative_to(rr.git.root)).replace("\\", "/")
                        except ValueError:
                            relative = str(path)
                        self.state.mark_discovery_rejected(
                            rr.cfg.id,
                            task.id,
                            task.spec_hash,
                            source_sha=sha,
                            source_path=relative,
                            branch=task.result_branch,
                            priority=task.priority,
                            stage="policy_validation"
                            if self.registry.policy_required(rr.cfg.id)
                            else "discovery",
                            error_class=type(exc).__name__,
                            error_message=str(exc),
                            retriable=False,
                        )

            repo_error = None
            if rejected_messages:
                repo_error = "\n".join(rejected_messages[-10:])[-20000:]
            self._assert_workspace_mount()
            self.state.update_repo(rr.cfg.id, sha, repo_error)
            log.info(
                "scan repo=%s sha=%s tasks=%d accepted=%d rejected=%d waiting_input=%d env_warnings=%d",
                rr.cfg.id,
                sha[:12],
                len(files),
                accepted,
                rejected,
                waiting_input,
                warning_count,
            )
        except Exception as exc:
            # If the filesystem disappeared during a scan, fail closed instead
            # of attempting to record the error on the wrong backing device.
            self._assert_workspace_mount()
            self.state.update_repo(rr.cfg.id, None, str(exc))
            log.exception("scan failed repo=%s: %s", rr.cfg.id, exc)

    def run_forever(self) -> None:
        log.info(
            "starting managed controller repos=%d poll=%ss parallel=%d",
            len(self.repos),
            self.cfg.controller.poll_seconds,
            self.cfg.controller.max_parallel_tasks,
        )
        try:
            while True:
                self._assert_workspace_mount()
                self._sync_managed_repositories()
                now = time.monotonic()
                for rr in list(self.repos.values()):
                    if now >= rr.next_poll:
                        self.scan_repo(rr)
                        rr.next_poll = now + (
                            rr.cfg.poll_seconds or self.cfg.controller.poll_seconds
                        )
                self._reap()
                # A dashboard mutation can arrive during a slow network scan.
                # Re-sync immediately before dispatch so removed/disabled repos
                # are not given fresh work from stale runtime state.
                self._assert_workspace_mount()
                self._sync_managed_repositories()
                self._assert_workspace_mount()
                self._dispatch()
                time.sleep(self.cfg.controller.scan_tick_seconds)
        finally:
            self.close()

    def run_once(self) -> None:
        self._assert_workspace_mount()
        self._sync_managed_repositories()
        self._assert_workspace_mount()
        super().run_once()
