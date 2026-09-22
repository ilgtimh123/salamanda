from __future__ import annotations

from contextlib import contextmanager
import threading

from .config import ExecutionConfig


class ResourceManager:
    def __init__(self, config: ExecutionConfig):
        self.config = config
        self._condition = threading.Condition()
        self._owners: dict[str, set[str]] = {}

    @staticmethod
    def owner(
        repo_id: str,
        task_id: str,
        step_id: str,
        attempt: int,
    ) -> str:
        return f"{repo_id}/{task_id}/{step_id}/a{attempt}"

    def reserve(self, group: str, owner: str) -> None:
        """Rebuild an already-running allocation after controller restart."""
        with self._condition:
            self._owners.setdefault(group, set()).add(owner)
            self._condition.notify_all()

    def try_acquire(self, group: str, owner: str) -> bool:
        """Reserve a slot without blocking a controller worker thread."""
        limit = self.config.limit_for(group)
        with self._condition:
            owners = self._owners.setdefault(group, set())
            if owner in owners:
                return True
            if len(owners) >= limit:
                if not owners:
                    self._owners.pop(group, None)
                return False
            owners.add(owner)
            return True

    @contextmanager
    def acquire(self, group: str, owner: str):
        limit = self.config.limit_for(group)
        with self._condition:
            owners = self._owners.setdefault(group, set())
            if owner not in owners:
                while len(owners) >= limit:
                    self._condition.wait()
                    owners = self._owners.setdefault(group, set())
                owners.add(owner)
        try:
            yield
        finally:
            with self._condition:
                owners = self._owners.get(group)
                if owners is not None:
                    owners.discard(owner)
                    if not owners:
                        self._owners.pop(group, None)
                self._condition.notify_all()

    def release(self, group: str, owner: str) -> None:
        """Release a recovered reservation when its execution handle is abandoned."""
        with self._condition:
            owners = self._owners.get(group)
            if owners is None:
                return
            owners.discard(owner)
            if not owners:
                self._owners.pop(group, None)
            self._condition.notify_all()

    def snapshot(self) -> dict[str, int]:
        with self._condition:
            return {
                group: len(owners)
                for group, owners in self._owners.items()
                if owners
            }

    def owner_snapshot(self) -> dict[str, tuple[str, ...]]:
        with self._condition:
            return {
                group: tuple(sorted(owners))
                for group, owners in self._owners.items()
                if owners
            }
