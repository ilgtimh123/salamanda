from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
import os
import subprocess
import sys


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_env_file(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    file = Path(path)
    if not file.is_file():
        raise FileNotFoundError(f"runtime profile env_file not found: {file}")
    values: dict[str, str] = {}
    for line_number, raw in enumerate(
        file.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ValueError(
                f"invalid env_file syntax in {file} at line {line_number}"
            )
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or "\x00" in key or "\x00" in value:
            raise ValueError(
                f"invalid env_file entry in {file} at line {line_number}"
            )
        values[key] = value
    return values


def _add_workspace_pythonpath(env: dict[str, str], worktree: Path) -> None:
    src = (worktree / "src").resolve()
    if not src.is_dir():
        return
    src_text = str(src)
    current = env.get("PYTHONPATH", "")
    parts = [part for part in current.split(os.pathsep) if part] if current else []
    if src_text not in parts:
        env["PYTHONPATH"] = os.pathsep.join([src_text, *parts])


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("usage: step_runner.py EXECUTION.json")
    spec_path = Path(sys.argv[1]).resolve()
    spec = json.loads(spec_path.read_text(encoding="utf-8"))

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

    result_path = Path(spec["result_path"]).resolve()
    env = os.environ.copy()
    profile = spec.get("profile") or {}
    prepend = profile.get("path_prepend") or []
    if prepend:
        env["PATH"] = os.pathsep.join(
            [*prepend, env.get("PATH", "/usr/local/bin:/usr/bin:/bin")]
        )
    env.update({
        str(k): str(v)
        for k, v in (profile.get("environment") or {}).items()
    })
    env.update(_read_env_file(profile.get("env_file")))
    env.update({
        str(k): str(v)
        for k, v in (spec.get("env_extra") or {}).items()
    })
    _add_workspace_pythonpath(env, worktree)

    started = _utcnow()
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    returncode = proc.wait()
    finished = _utcnow()
    _atomic_json(
        result_path,
        {
            "schema": 1,
            "argv": argv,
            "started_at": started,
            "finished_at": finished,
            "returncode": returncode,
        },
    )
    if returncode < 0:
        return min(255, 128 + abs(returncode))
    return min(255, returncode)


if __name__ == "__main__":
    raise SystemExit(main())
