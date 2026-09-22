from __future__ import annotations

from pathlib import Path
import json
import os
import sys


def _read_env_file(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    file = Path(path)
    if not file.is_file():
        raise FileNotFoundError(f"runtime profile env_file not found: {file}")
    values: dict[str, str] = {}
    for raw in file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ValueError(f"invalid env_file line in {file}: {raw!r}")
        key, value = line.split("=", 1)
        values[key.strip()] = value
    return values


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m salamanda.step_runner EXECUTION.json")
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

    worktree = Path(spec["worktree"]).resolve()
    relative = Path(spec.get("cwd", "."))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("unsafe step cwd")
    cwd = (worktree / relative).resolve()
    if cwd != worktree and worktree not in cwd.parents:
        raise ValueError("step cwd escapes worktree")
    if not cwd.is_dir():
        raise FileNotFoundError(cwd)

    argv = spec["argv"]
    if not isinstance(argv, list) or not argv or not all(
        isinstance(value, str) and value for value in argv
    ):
        raise ValueError("invalid argv")

    env = os.environ.copy()
    profile = spec.get("profile") or {}
    prepend = profile.get("path_prepend") or []
    if prepend:
        env["PATH"] = os.pathsep.join(
            [*prepend, env.get("PATH", "/usr/local/bin:/usr/bin:/bin")]
        )
    env.update({str(k): str(v) for k, v in (profile.get("environment") or {}).items()})
    env.update(_read_env_file(profile.get("env_file")))
    env.update({str(k): str(v) for k, v in (spec.get("env_extra") or {}).items()})

    os.chdir(cwd)
    os.execvpe(argv[0], argv, env)
    return 127


if __name__ == "__main__":
    raise SystemExit(main())
