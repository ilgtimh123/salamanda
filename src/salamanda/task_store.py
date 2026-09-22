from __future__ import annotations

from pathlib import Path
import os

from .task import TaskSpec, parse_task


class TaskStore:
    """Immutable local copies of task specifications used for crash recovery."""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, repo_id: str, task_id: str) -> Path:
        return self.root / repo_id / f"{task_id}.md"

    def persist(self, repo_id: str, task: TaskSpec) -> Path:
        destination = self._path(repo_id, task.id)
        destination.parent.mkdir(parents=True, exist_ok=True)

        if destination.exists():
            existing = parse_task(destination)
            if existing.spec_hash != task.spec_hash:
                raise RuntimeError(
                    f"local task snapshot conflict repo={repo_id} task={task.id}: "
                    f"{existing.spec_hash} != {task.spec_hash}"
                )
            return destination

        source_text = task.source_path.read_text(encoding="utf-8")
        temporary = destination.with_name(destination.name + ".tmp")
        temporary.write_text(source_text, encoding="utf-8")
        os.replace(temporary, destination)

        stored = parse_task(destination)
        if stored.spec_hash != task.spec_hash:
            destination.unlink(missing_ok=True)
            raise RuntimeError(
                f"task snapshot hash mismatch repo={repo_id} task={task.id}"
            )
        return destination

    def load(
        self,
        repo_id: str,
        task_id: str,
        expected_hash: str,
    ) -> TaskSpec | None:
        path = self._path(repo_id, task_id)
        if not path.is_file():
            return None
        task = parse_task(path)
        if task.spec_hash != expected_hash:
            raise RuntimeError(
                f"persisted task hash mismatch repo={repo_id} task={task_id}: "
                f"{task.spec_hash} != {expected_hash}"
            )
        return task
