from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import time


def _safe_cwd(workspace: Path, relative: str) -> Path:
    root = workspace.resolve()
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe remote cwd: {relative!r}")
    cwd = (root / rel).resolve()
    if cwd != root and root not in cwd.parents:
        raise ValueError(f"remote cwd escapes workspace: {relative!r}")
    if not cwd.is_dir():
        raise FileNotFoundError(f"remote cwd does not exist: {relative!r}")
    return cwd


def _manifest(root: Path) -> dict[str, dict[str, int | str]]:
    result: dict[str, dict[str, int | str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"remote workspace contains unsupported symlink: {path.relative_to(root)}")
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        digest = sha256()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        result[rel] = {
            "sha256": digest.hexdigest(),
            "size": path.stat().st_size,
            "mode": path.stat().st_mode & 0o777,
        }
    return result


def _build_delta(
    root: Path,
    before: dict[str, dict[str, int | str]],
    max_bytes: int,
) -> tuple[dict | None, str | None]:
    after = _manifest(root)
    changed_paths = [
        path
        for path, meta in after.items()
        if path not in before or before[path].get("sha256") != meta.get("sha256")
    ]
    deleted = sorted(set(before) - set(after))
    changed: list[dict] = []
    total = 0
    for rel in sorted(changed_paths):
        path = root / Path(rel)
        data = path.read_bytes()
        total += len(data)
        if total > max_bytes:
            return None, (
                f"changed worktree files exceed max_sync_bytes={max_bytes}; "
                "store large outputs as node-local artifacts and set sync_back=false"
            )
        changed.append(
            {
                "path": rel,
                "mode": int(after[rel]["mode"]),
                "content_b64": base64.b64encode(data).decode("ascii"),
            }
        )
    return {"changed": changed, "deleted": deleted}, None


def _resolve_executable(cwd: Path, argv0: str, env: dict[str, str]) -> str:
    candidate = Path(argv0)
    if candidate.is_absolute():
        resolved = candidate
    elif any(sep in argv0 for sep in ("/", "\\")):
        if ".." in candidate.parts:
            raise ValueError(f"remote executable may not contain '..': {argv0!r}")
        resolved = (cwd / candidate).resolve()
    else:
        found = shutil.which(argv0, path=env.get("PATH"))
        if not found:
            raise FileNotFoundError(f"remote executable not found on PATH: {argv0!r}")
        resolved = Path(found)
    if not resolved.is_file():
        raise FileNotFoundError(f"remote executable does not exist: {resolved}")
    return str(resolved)


def _terminate_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            proc.terminate()
        except OSError:
            return
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            proc.kill()
            return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run(job_dir: Path) -> int:
    request_path = job_dir / "request.json"
    result_path = job_dir / "result.json"
    workspace = job_dir / "workspace"
    stdout_path = job_dir / "stdout.log"
    process_path = job_dir / "process.json"
    payload = json.loads(request_path.read_text(encoding="utf-8"))
    before = _manifest(workspace)
    cwd = _safe_cwd(workspace, str(payload.get("cwd", ".")))
    argv = payload.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(value, str) and value for value in argv):
        raise ValueError("remote argv must be a non-empty string array")

    env = os.environ.copy()
    prepend = payload.get("path_prepend", [])
    if prepend:
        if not isinstance(prepend, list) or not all(isinstance(value, str) for value in prepend):
            raise ValueError("remote path_prepend must be a string array")
        env["PATH"] = os.pathsep.join([*prepend, env.get("PATH", "")])
    supplied_env = payload.get("environment", {})
    if not isinstance(supplied_env, dict):
        raise ValueError("remote environment must be an object")
    env.update({str(key): str(value) for key, value in supplied_env.items()})
    env["SALAMANDA_NODE_ID"] = str(payload.get("node_id", ""))
    env["SALAMANDA_REMOTE_JOB_ID"] = str(payload.get("job_id", ""))

    executable = _resolve_executable(cwd, argv[0], env)
    timeout_seconds = max(1, int(payload.get("timeout_seconds", 3600)))
    started_at = time.time()
    timed_out = False
    creationflags = 0
    start_new_session = os.name != "nt"
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )

    with stdout_path.open("ab", buffering=0) as log:
        proc = subprocess.Popen(
            [executable, *argv[1:]],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=start_new_session,
            creationflags=creationflags,
        )
        process_path.write_text(
            json.dumps({"pid": proc.pid, "started_at": started_at}),
            encoding="utf-8",
        )
        try:
            returncode = proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process(proc)
            returncode = proc.wait()

    finished_at = time.time()
    delta = None
    sync_error = None
    if bool(payload.get("sync_back", True)):
        delta, sync_error = _build_delta(
            workspace,
            before,
            max(1, int(payload.get("max_sync_bytes", 64 * 1024 * 1024))),
        )

    if stdout_path.is_file():
        data = stdout_path.read_bytes()
        output_tail = data[-max(10_000, int(payload.get("max_log_tail_bytes", 200_000))) :].decode(
            "utf-8", errors="replace"
        )
    else:
        output_tail = ""

    result = {
        "schema": 1,
        "status": "completed",
        "job_id": str(payload.get("job_id", "")),
        "node_id": str(payload.get("node_id", "")),
        "returncode": int(returncode),
        "timed_out": timed_out,
        "started_at": started_at,
        "finished_at": finished_at,
        "result": "timeout" if timed_out else ("success" if returncode == 0 else "exit-code"),
        "output_tail": output_tail,
        "delta": delta,
        "sync_error": sync_error,
    }
    tmp = result_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, result_path)
    return int(returncode)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m salamanda.remote_job_runner JOB_DIR", file=sys.stderr)
        return 2
    job_dir = Path(args[0]).resolve()
    try:
        return run(job_dir)
    except Exception as exc:
        result_path = job_dir / "result.json"
        stdout_path = job_dir / "stdout.log"
        try:
            with stdout_path.open("a", encoding="utf-8") as log:
                log.write(f"\nSalamanda remote runner fatal: {type(exc).__name__}: {exc}\n")
            payload = {
                "schema": 1,
                "status": "completed",
                "returncode": 255,
                "timed_out": False,
                "started_at": time.time(),
                "finished_at": time.time(),
                "result": "runner-error",
                "output_tail": f"Salamanda remote runner fatal: {type(exc).__name__}: {exc}",
                "delta": None,
                "sync_error": None,
            }
            tmp = result_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, result_path)
        except Exception:
            pass
        return 255


if __name__ == "__main__":
    raise SystemExit(main())
