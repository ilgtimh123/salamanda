from __future__ import annotations

from pathlib import Path
from typing import Any
import tomllib


def _policy_metadata(task_path: Path) -> dict[str, Any]:
    text = task_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "+++")
    except StopIteration as exc:
        raise ValueError("cannot read task policy metadata") from exc
    meta = tomllib.loads("\n".join(lines[1:end]))
    policy = meta.get("policy")
    return policy if isinstance(policy, dict) else {}


def _is_destructive_argv(argv: tuple[str, ...]) -> bool:
    if not argv:
        return False
    lower = tuple(arg.lower() for arg in argv)
    exe = Path(lower[0]).name
    tail = lower[1:]
    joined = " ".join(lower)

    # Structured command checks first. These cover common spellings that simple
    # substring matching misses (for example `rm -r -f`).
    if exe in {"rm", "unlink", "rmdir", "shred"}:
        return True
    if exe == "git" and tail:
        if tail[0] == "clean":
            return True
        if tail[0] == "reset" and "--hard" in tail:
            return True
    if exe.startswith("mkfs") or exe in {"wipefs", "fdisk", "sfdisk", "parted"}:
        return True
    if exe == "dd" and any(arg.startswith("of=/dev/") for arg in tail):
        return True
    if exe in {"reboot", "shutdown", "poweroff", "halt"}:
        return True
    if exe == "systemctl" and any(
        action in tail for action in {"stop", "disable", "mask", "reboot", "poweroff", "halt"}
    ):
        return True
    if exe in {"docker", "podman"} and (
        "system prune" in " ".join(tail)
        or "volume rm" in " ".join(tail)
        or "volume prune" in " ".join(tail)
    ):
        return True

    # Commands can wrap destructive operations in `sh -c`, Python snippets,
    # database clients, etc. This is deliberately conservative: Salamanda is a
    # trusted-task executor, not a sandbox, so suspicious destructive intent
    # must be acknowledged explicitly rather than guessed safe.
    risky_fragments = (
        "rm -rf",
        "rm -fr",
        "rm --recursive",
        "git clean",
        "git reset --hard",
        "shutil.rmtree(",
        "os.remove(",
        "os.unlink(",
        ".unlink(",
        "drop database",
        "drop table",
        "truncate table",
        "delete from",
        "mkfs",
        "wipefs",
        "docker system prune",
        "podman system prune",
    )
    return any(fragment in joined for fragment in risky_fragments)


def validate_managed_task_safety(task_path: Path, task: Any) -> None:
    """Apply safety checks that are intentionally stricter than task parsing.

    This does not pretend to sandbox arbitrary commands. It catches common
    destructive operations and requires GPT to acknowledge them together with
    a concrete recovery plan.
    """

    for pattern in tuple(getattr(task, "allowed_paths", ())):
        candidate = Path(pattern)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError(
                f"managed task allowed_paths must stay inside the repository: {pattern!r}"
            )

    destructive = any(_is_destructive_argv(step.argv) for step in getattr(task, "steps", ()))
    if not destructive:
        return

    policy = _policy_metadata(task_path)
    authorized = policy.get("destructive_authorized") is True
    recovery = str(policy.get("recovery_plan", "")).strip()
    if not authorized or len(recovery) < 20:
        raise ValueError(
            "destructive command detected: set policy.destructive_authorized=true "
            "and provide a concrete recovery_plan"
        )
