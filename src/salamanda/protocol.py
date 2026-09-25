from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable
import json
import os


EXECUTOR_PROTOCOL_VERSION = 1

FAILURE_CLASSES = frozenset(
    {
        "PRECONDITION",
        "TRANSIENT_INFRA",
        "EXECUTION_UNKNOWN",
        "TASK_FAILURE",
        "VALIDATION_FAILURE",
        "PUBLICATION_FAILURE",
        "POLICY_FAILURE",
        "CANCELLED",
        "STALE_RESULT",
        "CORRUPT_INPUT",
    }
)

AUTO_RETRYABLE_FAILURES = frozenset({"TRANSIENT_INFRA"})


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def canonical_digest(value: Any) -> str:
    return sha256(_canonical_json(value)).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def logical_effect_key(
    *,
    repo_id: str,
    task_id: str,
    task_hash: str,
    step_id: str,
) -> str:
    """Stable logical-effect identity shared by every retry of one step.

    An executor may expose this key to an external API/database as its
    idempotency key. The attempt number is deliberately excluded: a retry is
    another attempt to produce the *same* logical effect.
    """

    return "salamanda-effect-v1:" + canonical_digest(
        {
            "repo_id": repo_id,
            "task_id": task_id,
            "task_hash": task_hash,
            "step_id": step_id,
        }
    )


def execution_identity(
    *,
    repo_id: str,
    task_id: str,
    task_hash: str,
    source_sha: str | None,
    task_attempt: int,
    step_id: str,
    step_attempt: int,
    backend: str,
    unit_name: str | None,
) -> dict[str, Any]:
    if task_attempt < 1 or step_attempt < 1:
        raise ValueError("attempt numbers must be >= 1")
    return {
        "protocol": EXECUTOR_PROTOCOL_VERSION,
        "repo_id": repo_id,
        "task_id": task_id,
        "task_hash": task_hash,
        "source_sha": source_sha,
        "task_attempt": task_attempt,
        "step_id": step_id,
        "step_attempt": step_attempt,
        "backend": backend,
        "unit_name": unit_name,
        "effect_key": logical_effect_key(
            repo_id=repo_id,
            task_id=task_id,
            task_hash=task_hash,
            step_id=step_id,
        ),
    }


def environment_fingerprint(
    *,
    executable: str | Path,
    cwd: str | Path,
    argv: Iterable[str],
    profile_name: str,
    path_prepend: Iterable[str] = (),
    profile_environment: dict[str, str] | None = None,
    env_file: str | Path | None = None,
) -> str:
    """Hash execution inputs without exposing environment values in results.

    Environment values and env-file bytes affect the digest but are never
    returned. The executable content is hashed so a same-path binary replacement
    changes the fingerprint.
    """

    executable_path = Path(executable).resolve()
    cwd_path = Path(cwd).resolve()
    if not executable_path.is_file():
        raise FileNotFoundError(executable_path)

    env_file_path = Path(env_file).resolve() if env_file is not None else None
    if env_file_path is not None and not env_file_path.is_file():
        raise FileNotFoundError(env_file_path)

    payload = {
        "protocol": EXECUTOR_PROTOCOL_VERSION,
        "executable": {
            "path": str(executable_path),
            "sha256": _file_sha256(executable_path),
        },
        "cwd": str(cwd_path),
        "argv": list(argv),
        "profile_name": profile_name,
        "path_prepend": list(path_prepend),
        "profile_environment": dict(profile_environment or {}),
        "env_file_sha256": (
            _file_sha256(env_file_path) if env_file_path is not None else None
        ),
    }
    return "sha256:" + canonical_digest(payload)


def artifact_manifest(root: str | Path) -> list[dict[str, Any]]:
    """Return a deterministic evidence manifest without following symlinks."""

    root_path = Path(root).resolve()
    if not root_path.exists():
        return []

    rows: list[dict[str, Any]] = []
    for path in sorted(root_path.rglob("*"), key=lambda p: p.as_posix()):
        relative = path.relative_to(root_path).as_posix()
        if path.is_symlink():
            rows.append(
                {
                    "path": relative,
                    "type": "symlink",
                    "size": None,
                    "sha256": None,
                }
            )
            continue
        if not path.is_file():
            continue
        stat = path.stat()
        rows.append(
            {
                "path": relative,
                "type": "file",
                "size": int(stat.st_size),
                "sha256": _file_sha256(path),
            }
        )
    return rows


def validate_failure_class(value: str) -> str:
    normalized = value.strip().upper()
    if normalized not in FAILURE_CLASSES:
        raise ValueError(f"unknown failure class: {value!r}")
    return normalized


def auto_retry_allowed(failure_class: str, *, idempotent: bool) -> bool:
    failure_class = validate_failure_class(failure_class)
    return idempotent and failure_class in AUTO_RETRYABLE_FAILURES
