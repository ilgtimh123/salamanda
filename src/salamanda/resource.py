from __future__ import annotations

from contextlib import contextmanager
import threading

from .config import ExecutionConfig


class ResourceManager:
    def __init__(self, config: ExecutionConfig):
        self.config = config
        self._condition = threading.Condition()
        self._active: dict[str, int] = {}

    @contextmanager
    def acquire(self, group: str):
        limit = self.config.limit_for(group)
        with self._condition:
            while self._active.get(group, 0) >= limit:
                self._condition.wait()
            self._active[group] = self._active.get(group, 0) + 1
        try:
            yield
        finally:
            with self._condition:
                current = self._active.get(group, 1) - 1
                if current <= 0:
                    self._active.pop(group, None)
                else:
                    self._active[group] = current
                self._condition.notify_all()

    def snapshot(self) -> dict[str, int]:
        with self._condition:
            return dict(self._active)
