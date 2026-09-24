from __future__ import annotations

from .managed_controller import ManagedController as _ManagedController
from .repository_manager_v062 import RepositoryRegistry


class ManagedController(_ManagedController):
    """v0.6.2 controller wiring policy-v2 into the hardened managed controller."""

    registry_class = RepositoryRegistry

    def __init__(self, cfg):
        super().__init__(cfg)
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
