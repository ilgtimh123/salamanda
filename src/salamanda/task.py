from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import tomllib


TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")


@dataclass(frozen=True)
class TaskSpec:
    id: str
    status: str
    priority: int
    timeout_minutes: int | None
    base_branch: str | None
    result_branch: str
    allowed_paths: tuple[str, ...]
    test_commands: tuple[str, ...]
    commit_message: str
    body: str
    source_path: Path
    spec_hash: str

    @property
    def is_pending(self) -> bool:
        return self.status.lower() in {"pending", "queued", "ready"}


def parse_task(path: str | Path) -> TaskSpec:
    path = Path(path)
    if path.stat().st_size > 512 * 1024:
        raise ValueError(f"{path}: task file exceeds 512 KiB limit")
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "+++":
        raise ValueError(f"{path}: task must start with TOML front matter delimiter +++")

    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "+++")
    except StopIteration as exc:
        raise ValueError(f"{path}: missing closing +++ front matter delimiter") from exc

    meta_text = "\n".join(lines[1:end])
    meta = tomllib.loads(meta_text)
    body = "\n".join(lines[end + 1 :]).strip() + "\n"

    task_id = str(meta.get("id", "")).strip()
    if not TASK_ID_RE.match(task_id):
        raise ValueError(f"{path}: invalid id {task_id!r}")

    status = str(meta.get("status", "pending"))
    priority = int(meta.get("priority", 50))
    timeout = meta.get("timeout_minutes")
    timeout = int(timeout) if timeout is not None else None
    base_branch = str(meta["base_branch"]) if "base_branch" in meta else None
    result_branch = str(meta.get("result_branch", f"agent/{task_id}"))
    allowed_paths = tuple(str(x) for x in meta.get("allowed_paths", ["**"]))
    test_commands = tuple(str(x) for x in meta.get("test_commands", []))
    commit_message = str(meta.get("commit_message", f"agent({task_id}): complete task"))

    if not allowed_paths:
        raise ValueError(f"{path}: allowed_paths cannot be empty")
    if timeout is not None and timeout <= 0:
        raise ValueError(f"{path}: timeout_minutes must be > 0")
    if result_branch.startswith("-") or ".." in result_branch or result_branch.endswith("/"):
        raise ValueError(f"{path}: unsafe result_branch {result_branch!r}")

    digest = sha256(text.encode("utf-8")).hexdigest()
    return TaskSpec(
        id=task_id,
        status=status,
        priority=priority,
        timeout_minutes=timeout,
        base_branch=base_branch,
        result_branch=result_branch,
        allowed_paths=allowed_paths,
        test_commands=test_commands,
        commit_message=commit_message,
        body=body,
        source_path=path,
        spec_hash=digest,
    )
