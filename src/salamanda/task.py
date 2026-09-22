from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
import re
import tomllib


TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
EVALUATOR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class EvaluatorSpec:
    id: str
    type: str
    severity: str
    config: dict[str, Any]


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
    evaluators: tuple[EvaluatorSpec, ...]
    commit_message: str
    body: str
    source_path: Path
    spec_hash: str

    @property
    def is_pending(self) -> bool:
        return self.status.lower() in {"pending", "queued", "ready"}


def _parse_evaluators(path: Path, raw: Any) -> tuple[EvaluatorSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{path}: evaluators must be an array of TOML tables")

    items: list[EvaluatorSpec] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"{path}: evaluators[{i}] must be a table")

        evaluator_id = str(item.get("id", "")).strip()
        if not EVALUATOR_ID_RE.match(evaluator_id):
            raise ValueError(f"{path}: invalid evaluator id {evaluator_id!r}")
        if evaluator_id in seen:
            raise ValueError(f"{path}: duplicate evaluator id {evaluator_id!r}")
        seen.add(evaluator_id)

        evaluator_type = str(item.get("type", "")).strip()
        if not evaluator_type:
            raise ValueError(f"{path}: evaluator {evaluator_id!r} missing type")

        severity = str(item.get("severity", "error")).strip().lower()
        if severity not in {"error", "warning"}:
            raise ValueError(
                f"{path}: evaluator {evaluator_id!r} severity must be 'error' or 'warning'"
            )

        config = {
            str(key): value
            for key, value in item.items()
            if key not in {"id", "type", "severity"}
        }
        items.append(
            EvaluatorSpec(
                id=evaluator_id,
                type=evaluator_type,
                severity=severity,
                config=config,
            )
        )
    return tuple(items)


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
    evaluators = _parse_evaluators(path, meta.get("evaluators"))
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
        evaluators=evaluators,
        commit_message=commit_message,
        body=body,
        source_path=path,
        spec_hash=digest,
    )
