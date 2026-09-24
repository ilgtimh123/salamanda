from __future__ import annotations

import logging

from .environment_audit import audit_notice, audit_repository, write_audit
from .managed_controller import ManagedController as _ManagedController
from .repository_manager_v061 import RepositoryRegistry


log = logging.getLogger("salamanda")


class ManagedController(_ManagedController):
    """Managed controller with repository-level environment auditing.

    The v0.6.1 controller remains the execution core. This layer audits local
    runtime prerequisites after every repository fetch/scan and writes a
    separate atomic claim control when deterministic execution inputs are
    missing. Warnings never expose environment values.
    """

    registry_class = RepositoryRegistry

    def __init__(self, cfg):
        super().__init__(cfg)
        # Keep the registry implementation swappable without duplicating the
        # hardened controller. Policy v2 replaces this class in the next commit.
        if self.registry.__class__ is not self.registry_class:
            self.registry = self.registry_class(
                cfg.controller.workspace_root,
                cfg.repos,
            )
            self._registry_revision = self.registry.revision()
            self._scan_requests = {
                repo_id: repo.scan_requested_at
                for repo_id, repo in self.registry.effective().items()
            }

    def _repo_state_row(self, repo_id: str) -> dict:
        return next(
            (
                row
                for row in self.state.snapshot().get("repos", [])
                if row.get("repo_id") == repo_id
            ),
            {},
        )

    def _record_environment_audit(self, rr) -> None:
        self._assert_workspace_mount()
        try:
            if not rr.git.root.is_dir():
                raise FileNotFoundError(
                    f"repository clone is unavailable for environment audit: {rr.git.root}"
                )
            audit = audit_repository(
                rr.git.root,
                repo_id=rr.cfg.id,
                task_glob=rr.cfg.task_glob,
                cfg=self.base_cfg,
            )
            write_audit(self.cfg.controller.workspace_root, audit)
            self.state.set_repo_environment_blocked(rr.cfg.id, audit.blocking)
            notice = audit_notice(audit)
            if audit.blocking:
                log.warning(
                    "environment audit blocked dispatch repo=%s issues=%d",
                    rr.cfg.id,
                    len(audit.issues),
                )
            elif notice:
                log.info(
                    "environment audit warning repo=%s issues=%d",
                    rr.cfg.id,
                    len(audit.issues),
                )
        except Exception as exc:
            # Audit failure is itself an inability to prove the runtime inputs.
            # Fail closed at claim time, but preserve the original clone/scan
            # error as the primary repository evidence.
            self.state.set_repo_environment_blocked(rr.cfg.id, True)
            notice = f"ENVIRONMENT AUDIT ERROR: {type(exc).__name__}: {exc}"
            log.exception("environment audit failed repo=%s", rr.cfg.id)

        row = self._repo_state_row(rr.cfg.id)
        current_error = str(row.get("last_error") or "").strip()
        # super().scan_repo() refreshes last_error on every scan, so any
        # environment notice present here belongs to this generation only.
        if notice:
            combined = f"{current_error}\n{notice}".strip() if current_error else notice
        else:
            combined = current_error or None
        self._assert_workspace_mount()
        self.state.update_repo(
            rr.cfg.id,
            row.get("last_sha"),
            combined,
        )

    def scan_repo(self, rr) -> None:
        super().scan_repo(rr)
        self._record_environment_audit(rr)
