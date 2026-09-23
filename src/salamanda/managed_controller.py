from __future__ import annotations

from dataclasses import replace
import logging
import time

from .controller import Controller, RepoRuntime
from .gitops import GitRepo
from .repository_manager import RepositoryRegistry
from .task import parse_task


log = logging.getLogger("salamanda")


class ManagedController(Controller):
    """Controller with a persistent hot-reloadable repository registry."""

    def __init__(self, cfg):
        self.base_cfg = cfg
        self.registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)
        merged = replace(cfg, repos=self.registry.effective_configs())
        super().__init__(merged, allow_empty_repos=True)
        self._registry_revision = self.registry.revision()
        self._deferred_registry_sync = False
        self._scan_requests: dict[str, float] = {
            repo_id: repo.scan_requested_at
            for repo_id, repo in self.registry.effective().items()
        }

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

    def _quarantine_cached_nonrunning_work(self, repo_id: str, reason: str) -> list[str]:
        quarantined = self.state.quarantine_repo_nonrunning_work(repo_id, reason)
        for task_id in quarantined:
            self._task_specs.pop((repo_id, task_id), None)
        if quarantined:
            log.warning(
                "quarantined stale work repo=%s tasks=%s",
                repo_id,
                ",".join(quarantined),
            )
        return quarantined

    def _sync_managed_repositories(self) -> None:
        revision = self.registry.revision()
        if revision == self._registry_revision and not self._deferred_registry_sync:
            return
        self._registry_revision = revision
        self._deferred_registry_sync = False
        effective = self.registry.effective()
        desired = {
            repo_id: repo.to_repo_config()
            for repo_id, repo in effective.items()
            if repo.enabled
        }
        now = time.monotonic()

        for repo_id in list(self.repos):
            if repo_id in desired:
                continue
            if repo_id in self.active_repos or self.state.repo_has_running_task(repo_id):
                log.info("deferring repository removal while task is active repo=%s", repo_id)
                self._deferred_registry_sync = True
                continue
            # Disabled repositories remain in the effective registry and retain
            # their queued task state so a later Enable resumes them. A true
            # Remove creates a tombstone, so the ID disappears from effective();
            # quarantine queued/cached work before forgetting the runtime. This
            # prevents Remove -> re-Add from dispatching a task specification
            # discovered before the removal.
            if repo_id not in effective:
                self._quarantine_cached_nonrunning_work(
                    repo_id,
                    "repository removed from Salamanda; queued work requires GPT review before reactivation",
                )
                self._scan_requests.pop(repo_id, None)
            self.repos.pop(repo_id, None)
            log.info("repository disabled/removed repo=%s", repo_id)

        for repo_id, rc in desired.items():
            current = self.repos.get(repo_id)
            if current is None:
                git = GitRepo(
                    self.cfg.controller.workspace_root / "repos" / rc.id,
                    rc.url,
                    rc.branch,
                    self.cfg.controller.git_fetch_timeout_seconds,
                )
                self.repos[repo_id] = RepoRuntime(rc, git, now)
                log.info("repository hot-added repo=%s branch=%s", repo_id, rc.branch)
            elif not self._same_repo_config(current.cfg, rc):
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
                        self._quarantine_cached_nonrunning_work(
                            repo_id,
                            "repository identity changed; queued work discovered under the previous URL/branch requires GPT review",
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

            requested = effective[repo_id].scan_requested_at
            previous = self._scan_requests.get(repo_id, 0.0)
            if requested > previous and repo_id in self.repos:
                self.repos[repo_id].next_poll = now
            self._scan_requests[repo_id] = requested

    def scan_repo(self, rr: RepoRuntime) -> None:
        try:
            sha = rr.git.fetch_and_ff()
            self.state.update_repo(rr.cfg.id, sha)
            files = sorted(rr.git.root.glob(rr.cfg.task_glob))
            accepted = 0
            rejected = 0
            for path in files:
                task = None
                try:
                    task = parse_task(path)
                    if not task.is_pending:
                        continue
                    self.registry.validate_task_policy(rr.cfg.id, rr.git.root, path, task)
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
                    accepted += 1
                except Exception as exc:
                    rejected += 1
                    # If policy enforcement was enabled after this task had
                    # already been discovered, quarantine the old runnable row
                    # and cached specification so dispatch cannot bypass policy.
                    try:
                        task_id = task.id  # type: ignore[union-attr]
                    except Exception:
                        task_id = None
                    if task_id and self.registry.policy_required(rr.cfg.id):
                        try:
                            row = self.state.get_task(rr.cfg.id, task_id)
                            if row.status in {"pending", "retry"}:
                                self.state.mark_needs_gpt(
                                    rr.cfg.id,
                                    task_id,
                                    f"policy validation rejected queued task: {exc}",
                                )
                        except KeyError:
                            pass
                        self._task_specs.pop((rr.cfg.id, task_id), None)
                    log.error("%s: rejected task %s: %s", rr.cfg.id, path, exc)
            log.info(
                "scan repo=%s sha=%s tasks=%d accepted=%d rejected=%d",
                rr.cfg.id,
                sha[:12],
                len(files),
                accepted,
                rejected,
            )
        except Exception as exc:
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
                self._sync_managed_repositories()
                now = time.monotonic()
                for rr in list(self.repos.values()):
                    if now >= rr.next_poll:
                        self.scan_repo(rr)
                        rr.next_poll = now + (
                            rr.cfg.poll_seconds or self.cfg.controller.poll_seconds
                        )
                self._reap()
                # A disable/remove/identity update may have been deferred only
                # because a task was active at the start of this loop. Re-sync
                # immediately after reaping before dispatching anything else;
                # otherwise one more queued task from the old/disabled runtime
                # could start in this same loop iteration.
                if self._deferred_registry_sync:
                    self._sync_managed_repositories()
                self._dispatch()
                time.sleep(self.cfg.controller.scan_tick_seconds)
        finally:
            self.close()

    def run_once(self) -> None:
        self._sync_managed_repositories()
        super().run_once()
