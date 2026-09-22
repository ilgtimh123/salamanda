from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
import json
import os


@dataclass(frozen=True)
class Publication:
    final_status: str
    payload: dict[str, Any]
    summary: str
    commit_message: str
    preserve_worktree_changes: bool


class ResultOutbox:
    """Durable local outbox bridging SQLite state and remote Git publication."""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, repo_id: str, task_id: str) -> Path:
        return self.root / repo_id / f"{task_id}.json"

    def stage(
        self,
        repo_id: str,
        task_id: str,
        publication: Publication,
    ) -> Path:
        path = self._path(repo_id, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "final_status": publication.final_status,
            "payload": publication.payload,
            "summary": publication.summary,
            "commit_message": publication.commit_message,
            "preserve_worktree_changes": publication.preserve_worktree_changes,
        }
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
        return path

    def load(self, repo_id: str, task_id: str) -> Publication | None:
        path = self._path(repo_id, task_id)
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        return Publication(
            final_status=str(raw["final_status"]),
            payload=dict(raw["payload"]),
            summary=str(raw["summary"]),
            commit_message=str(raw["commit_message"]),
            preserve_worktree_changes=bool(raw["preserve_worktree_changes"]),
        )

    def remove(self, repo_id: str, task_id: str) -> None:
        self._path(repo_id, task_id).unlink(missing_ok=True)
