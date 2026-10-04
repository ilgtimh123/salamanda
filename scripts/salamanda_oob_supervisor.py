#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ctypes
import dataclasses
import datetime as dt
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0.0"
OP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_SERVICE_RE = re.compile(r"^[A-Za-z0-9 _@.():\\/-]{1,128}$")
COMMAND_DIR = Path("oob/commands")
RESULT_DIR = Path("oob/results")


class OOBError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class SupervisorConfig:
    host_id: str
    dispatch_repo: str
    dispatch_branch: str
    work_root: Path
    poll_seconds: float
    allowed_roots: tuple[Path, ...]
    allowed_exec: tuple[str, ...]
    allowed_services: tuple[str, ...]
    max_output_bytes: int
    git_timeout_seconds: int
    default_timeout_seconds: int


@dataclasses.dataclass(frozen=True)
class Command:
    raw: dict[str, Any]
    operation_id: str
    target_host: str
    nonce: str
    created_at: dt.datetime
    expires_at: dt.datetime
    action: str
    effect_class: str
    timeout_seconds: int
    cwd: str | None
    argv: tuple[str, ...]
    service: str | None
    authorization_explicit: bool
    idempotency: str


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_time(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise OOBError("timestamps must include timezone")
    return parsed.astimezone(dt.timezone.utc)


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest_json(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def sanitize_ref_component(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip(".-")
    if not value:
        raise OOBError("empty ref component")
    return value[:96]


def result_branch(host_id: str, operation_id: str) -> str:
    return f"oob-result/{sanitize_ref_component(host_id)}/{sanitize_ref_component(operation_id)}"


def result_path(operation_id: str) -> Path:
    return RESULT_DIR / f"{operation_id}.json"


def _resolve_existing_or_future(path_text: str) -> Path:
    path = Path(path_text).expanduser()
    if path.exists():
        return path.resolve()
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return parent.resolve() / path.relative_to(parent)


def path_within(path: Path, roots: tuple[Path, ...]) -> bool:
    resolved = _resolve_existing_or_future(str(path))
    for root in roots:
        root_resolved = _resolve_existing_or_future(str(root))
        try:
            resolved.relative_to(root_resolved)
            return True
        except ValueError:
            continue
    return False


def normalize_executable(value: str) -> str:
    candidate = os.path.expanduser(value)
    if os.path.isabs(candidate):
        return os.path.normcase(os.path.abspath(candidate))
    found = shutil.which(candidate)
    return os.path.normcase(os.path.abspath(found)) if found else candidate.lower()


def validate_command(raw: dict[str, Any], cfg: SupervisorConfig, *, now: dt.datetime | None = None) -> Command:
    if not isinstance(raw, dict):
        raise OOBError("command must be a JSON object")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise OOBError(f"unsupported schema_version: {raw.get('schema_version')!r}")

    operation_id = str(raw.get("operation_id", "")).strip()
    target_host = str(raw.get("target_host", "")).strip()
    nonce = str(raw.get("nonce", "")).strip()
    if not OP_ID_RE.match(operation_id):
        raise OOBError("unsafe operation_id")
    if not HOST_ID_RE.match(target_host):
        raise OOBError("unsafe target_host")
    if target_host != cfg.host_id:
        raise OOBError("target_host does not match this supervisor")
    if len(nonce) < 16 or len(nonce) > 256:
        raise OOBError("nonce must be 16..256 characters")

    created_at = parse_time(str(raw.get("created_at", "")))
    expires_at = parse_time(str(raw.get("expires_at", "")))
    now = now or utc_now()
    if expires_at <= created_at:
        raise OOBError("expires_at must be after created_at")
    if expires_at - created_at > dt.timedelta(hours=24):
        raise OOBError("command TTL may not exceed 24 hours")
    if now < created_at - dt.timedelta(minutes=5):
        raise OOBError("command created_at is implausibly in the future")
    if now >= expires_at:
        raise OOBError("command expired")

    action = str(raw.get("action", "")).strip()
    if action not in {"exec", "service_status", "service_restart", "runtime_probe", "venv_repair"}:
        raise OOBError(f"unsupported action: {action!r}")

    effect_class = str(raw.get("effect_class", "")).strip()
    allowed_effects = {
        "exec": {"read_only", "bounded_exec"},
        "service_status": {"read_only"},
        "runtime_probe": {"read_only"},
        "service_restart": {"service_control"},
        "venv_repair": {"service_control"},
    }
    if effect_class not in allowed_effects[action]:
        raise OOBError(f"invalid effect_class {effect_class!r} for {action}")

    auth = raw.get("authorization") or {}
    if not isinstance(auth, dict):
        raise OOBError("authorization must be an object")
    explicit = bool(auth.get("explicit", False))
    if effect_class != "read_only" and not explicit:
        raise OOBError("non-read-only command requires authorization.explicit=true")
    if action == "exec" and not explicit:
        raise OOBError("generic exec always requires authorization.explicit=true")

    idempotency = str(raw.get(
        "idempotency",
        "safe_retry" if effect_class == "read_only" else "no_retry",
    )).strip()
    if idempotency not in {"safe_retry", "no_retry"}:
        raise OOBError("idempotency must be safe_retry or no_retry")
    if effect_class != "read_only" and idempotency != "no_retry":
        raise OOBError("mutating effect classes must use idempotency=no_retry")

    timeout_seconds = int(raw.get("timeout_seconds", cfg.default_timeout_seconds))
    if timeout_seconds < 1 or timeout_seconds > 1800:
        raise OOBError("timeout_seconds must be 1..1800")

    cwd = raw.get("cwd")
    cwd_text = str(cwd).strip() if cwd is not None else None
    if cwd_text:
        cwd_path = Path(cwd_text).expanduser()
        if not path_within(cwd_path, cfg.allowed_roots):
            raise OOBError(f"cwd is outside allowed roots: {cwd_text}")

    argv_raw = raw.get("argv", [])
    if argv_raw is None:
        argv_raw = []
    if not isinstance(argv_raw, list) or not all(isinstance(x, str) and x for x in argv_raw):
        raise OOBError("argv must be an array of non-empty strings")
    argv = tuple(argv_raw)

    service = raw.get("service")
    service_text = str(service).strip() if service is not None else None
    if action in {"service_status", "service_restart"}:
        if not service_text or not SAFE_SERVICE_RE.match(service_text):
            raise OOBError("service is missing or unsafe")
        if service_text not in cfg.allowed_services:
            raise OOBError(f"service is not allowlisted: {service_text}")

    if action == "exec":
        if not argv:
            raise OOBError("exec requires argv")
        requested = normalize_executable(argv[0])
        allow = {normalize_executable(x) for x in cfg.allowed_exec}
        if requested not in allow:
            raise OOBError(f"executable is not allowlisted: {argv[0]}")

    if action in {"runtime_probe", "venv_repair"}:
        if not cwd_text:
            raise OOBError(f"{action} requires cwd pointing at the Salamanda repository")
        root = Path(cwd_text).expanduser()
        if not path_within(root, cfg.allowed_roots):
            raise OOBError("runtime action cwd outside allowed roots")

    return Command(
        raw=raw,
        operation_id=operation_id,
        target_host=target_host,
        nonce=nonce,
        created_at=created_at,
        expires_at=expires_at,
        action=action,
        effect_class=effect_class,
        timeout_seconds=timeout_seconds,
        cwd=cwd_text,
        argv=argv,
        service=service_text,
        authorization_explicit=explicit,
        idempotency=idempotency,
    )


SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization:\s*bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)((?:token|password|passwd|secret|api[_-]?key)\s*[=:]\s*)[^\s]+"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
)


def redact_output(text: str) -> str:
    value = text
    for pattern in SECRET_PATTERNS:
        if pattern.groups:
            value = pattern.sub(lambda m: m.group(1) + "<redacted>", value)
        else:
            value = pattern.sub("<redacted>", value)
    return value


def run_process(argv: list[str], *, cwd: str | None, timeout: int, max_output_bytes: int) -> dict[str, Any]:
    started = utc_now()
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            shell=False,
            text=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        timed_out = False
        rc: int | None = proc.returncode
        stdout_all = proc.stdout or b""
        stderr_all = proc.stderr or b""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = None
        stdout_all = exc.stdout or b""
        stderr_all = exc.stderr or b""
    finished = utc_now()

    stdout = stdout_all[:max_output_bytes]
    stderr = stderr_all[:max_output_bytes]
    return {
        "argv": argv,
        "cwd": cwd,
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "duration_seconds": round((finished - started).total_seconds(), 6),
        "timed_out": timed_out,
        "returncode": rc,
        "stdout": redact_output(stdout.decode("utf-8", errors="replace")),
        "stderr": redact_output(stderr.decode("utf-8", errors="replace")),
        "stdout_truncated": len(stdout_all) > max_output_bytes,
        "stderr_truncated": len(stderr_all) > max_output_bytes,
    }


def _linux_service_argv(action: str, service: str) -> list[str]:
    if action == "service_status":
        return ["systemctl", "--user", "status", service, "--no-pager", "--full"]
    return ["systemctl", "--user", "restart", service]


def _windows_service_argv(action: str, service: str) -> list[list[str]]:
    if action == "service_status":
        return [["schtasks.exe", "/Query", "/TN", service, "/V", "/FO", "LIST"]]
    return [
        ["schtasks.exe", "/End", "/TN", service],
        ["schtasks.exe", "/Run", "/TN", service],
    ]


def execute_command(command: Command, cfg: SupervisorConfig) -> dict[str, Any]:
    action = command.action
    if action == "exec":
        return {
            "steps": [
                run_process(
                    list(command.argv),
                    cwd=command.cwd,
                    timeout=command.timeout_seconds,
                    max_output_bytes=cfg.max_output_bytes,
                )
            ]
        }

    if action in {"service_status", "service_restart"}:
        system = platform.system().lower()
        if system == "windows":
            argvs = _windows_service_argv(action, command.service or "")
        else:
            argvs = [_linux_service_argv(action, command.service or "")]
        steps = []
        for argv in argvs:
            step = run_process(
                argv,
                cwd=None,
                timeout=command.timeout_seconds,
                max_output_bytes=cfg.max_output_bytes,
            )
            steps.append(step)
            if step["returncode"] not in (0, None) and action == "service_restart" and platform.system().lower() == "windows":
                if len(steps) == 1:
                    continue
                break
        return {"steps": steps}

    repo_root = Path(command.cwd or ".").expanduser()
    if action == "runtime_probe":
        venv_python = repo_root / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
        probe = """import json
import sys
import salamanda
from salamanda.multinode import MultiNodeExecutor
try:
    import salamanda.remote_output_guard as g
except Exception:
    g = None
print(json.dumps({
    "sys_executable": sys.executable,
    "sys_prefix": sys.prefix,
    "salamanda_file": getattr(salamanda, "__file__", None),
    "remote_output_guard_file": getattr(g, "__file__", None) if g else None,
    "guard_active": getattr(MultiNodeExecutor, "_SALAMANDA_REMOTE_OUTPUT_GUARD", None),
}, sort_keys=True))
"""
        step = run_process(
            [str(venv_python), "-c", probe],
            cwd=str(repo_root),
            timeout=command.timeout_seconds,
            max_output_bytes=cfg.max_output_bytes,
        )
        service_step = None
        if platform.system().lower() != "windows" and "salamanda.service" in cfg.allowed_services:
            service_step = run_process(
                ["systemctl", "--user", "show", "salamanda.service", "--property=ActiveState,SubState,MainPID,ExecStart,FragmentPath", "--no-pager"],
                cwd=None,
                timeout=command.timeout_seconds,
                max_output_bytes=cfg.max_output_bytes,
            )
        return {"steps": [step] + ([service_step] if service_step else [])}

    if action == "venv_repair":
        venv_python = repo_root / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
        step = run_process(
            [str(venv_python), "-m", "pip", "install", "--disable-pip-version-check", "-e", str(repo_root)],
            cwd=str(repo_root),
            timeout=command.timeout_seconds,
            max_output_bytes=cfg.max_output_bytes,
        )
        return {"steps": [step]}

    raise OOBError(f"unhandled action: {action}")


def _git(cfg: SupervisorConfig, args: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git"] + args
    result = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=cfg.git_timeout_seconds,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if check and result.returncode != 0:
        raise OOBError(
            f"git command failed rc={result.returncode}: {' '.join(cmd)}\n"
            f"{result.stderr.decode('utf-8', errors='replace')[-4000:]}"
        )
    return result


def ensure_dispatch_clone(cfg: SupervisorConfig) -> Path:
    repo_dir = cfg.work_root / "dispatch"
    cfg.work_root.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / ".git").exists():
        _git(cfg, ["clone", "--no-tags", "--filter=blob:none", cfg.dispatch_repo, str(repo_dir)])
    _git(cfg, ["fetch", "origin", cfg.dispatch_branch, "--prune"], cwd=repo_dir)
    _git(cfg, ["checkout", "-B", "_oob_scan", f"origin/{cfg.dispatch_branch}"], cwd=repo_dir)
    _git(cfg, ["reset", "--hard", f"origin/{cfg.dispatch_branch}"], cwd=repo_dir)
    return repo_dir


def remote_branch_exists(cfg: SupervisorConfig, repo_dir: Path, branch: str) -> bool:
    result = _git(
        cfg,
        ["ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}"],
        cwd=repo_dir,
        check=False,
    )
    return result.returncode == 0


def publish_result(cfg: SupervisorConfig, repo_dir: Path, command: Command, payload: dict[str, Any]) -> str:
    branch = result_branch(cfg.host_id, command.operation_id)
    if remote_branch_exists(cfg, repo_dir, branch):
        raise OOBError(f"result branch already exists: {branch}")

    worktrees = cfg.work_root / "result-worktrees"
    worktrees.mkdir(parents=True, exist_ok=True)
    worktree = Path(tempfile.mkdtemp(prefix=f"{command.operation_id}-", dir=str(worktrees)))
    shutil.rmtree(worktree)
    try:
        _git(cfg, ["worktree", "add", "--detach", str(worktree), f"origin/{cfg.dispatch_branch}"], cwd=repo_dir)
        _git(cfg, ["checkout", "-b", branch], cwd=worktree)
        output_path = worktree / result_path(command.operation_id)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _git(cfg, ["config", "user.name", "Salamanda OOB Supervisor"], cwd=worktree)
        _git(cfg, ["config", "user.email", "salamanda-oob@local.invalid"], cwd=worktree)
        _git(cfg, ["add", str(result_path(command.operation_id)).replace(os.sep, "/")], cwd=worktree)
        _git(cfg, ["commit", "-m", f"oob: publish {command.operation_id} result"], cwd=worktree)
        _git(cfg, ["push", "origin", f"HEAD:refs/heads/{branch}"], cwd=worktree)
    finally:
        _git(cfg, ["worktree", "remove", "--force", str(worktree)], cwd=repo_dir, check=False)
        shutil.rmtree(worktree, ignore_errors=True)
    return branch


def local_record_path(cfg: SupervisorConfig, operation_id: str) -> Path:
    return cfg.work_root / "processed" / f"{operation_id}.json"


def load_local_record(cfg: SupervisorConfig, operation_id: str) -> dict[str, Any] | None:
    path = local_record_path(cfg, operation_id)
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except Exception:
        return None


def save_local_record(cfg: SupervisorConfig, operation_id: str, value: dict[str, Any]) -> None:
    path = local_record_path(cfg, operation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def build_result(
    command: Command,
    cfg: SupervisorConfig,
    *,
    status: str,
    execution: dict[str, Any] | None,
    error: str | None,
    command_source_commit: str | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "operation_id": command.operation_id,
        "target_host": command.target_host,
        "host_observed": cfg.host_id,
        "nonce": command.nonce,
        "command_digest_sha256": digest_json(command.raw),
        "command_source_commit": command_source_commit,
        "action": command.action,
        "effect_class": command.effect_class,
        "idempotency": command.idempotency,
        "status": status,
        "observed_at": utc_now().isoformat(),
        "host_identity": {
            "hostname": socket.gethostname(),
            "platform": platform.platform(),
            "python": sys.version,
            "supervisor_pid": os.getpid(),
        },
        "execution": execution,
        "error": error,
    }
    payload["result_digest_sha256"] = digest_json({k: v for k, v in payload.items() if k != "result_digest_sha256"})
    return payload


def process_command_file(cfg: SupervisorConfig, repo_dir: Path, command_file: Path) -> bool:
    try:
        raw = json.loads(command_file.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(raw, dict):
        return False
    if str(raw.get("target_host", "")) != cfg.host_id:
        return False

    op_id = str(raw.get("operation_id", "")).strip()
    if not OP_ID_RE.match(op_id):
        return False

    source_commit_proc = _git(cfg, ["rev-parse", f"origin/{cfg.dispatch_branch}"], cwd=repo_dir)
    source_commit = source_commit_proc.stdout.decode("ascii", errors="replace").strip() or None
    command_digest = digest_json(raw)
    branch = result_branch(cfg.host_id, op_id)

    local = load_local_record(cfg, op_id)
    if local and local.get("command_digest_sha256") != command_digest:
        return False

    if remote_branch_exists(cfg, repo_dir, branch):
        save_local_record(cfg, op_id, {
            "operation_id": op_id,
            "command_digest_sha256": command_digest,
            "state": "PUBLISHED",
            "result_branch": branch,
            "status": (local or {}).get("status", "REMOTE_RESULT_ALREADY_EXISTS"),
        })
        return False

    if local:
        state = str(local.get("state", ""))
        if state == "PUBLISHED":
            return False
        if state == "EXECUTED_UNPUBLISHED":
            payload = local.get("payload")
            if not isinstance(payload, dict):
                return False
            published = publish_result(cfg, repo_dir, _command_from_cached_raw(raw, cfg), payload)
            save_local_record(cfg, op_id, {
                "operation_id": op_id,
                "command_digest_sha256": command_digest,
                "state": "PUBLISHED",
                "result_branch": published,
                "status": payload.get("status"),
                "result_digest_sha256": payload.get("result_digest_sha256"),
            })
            return True
        if state == "PREPARED":
            try:
                prepared_command = validate_command(raw, cfg)
            except Exception:
                return False
            if prepared_command.idempotency != "safe_retry":
                payload = build_result(
                    prepared_command,
                    cfg,
                    status="UNKNOWN",
                    execution=None,
                    error="previous supervisor stopped after PREPARED; effect outcome is unknown and no retry was attempted",
                    command_source_commit=source_commit,
                )
                save_local_record(cfg, op_id, {
                    "operation_id": op_id,
                    "command_digest_sha256": command_digest,
                    "state": "EXECUTED_UNPUBLISHED",
                    "status": "UNKNOWN",
                    "payload": payload,
                })
                published = publish_result(cfg, repo_dir, prepared_command, payload)
                save_local_record(cfg, op_id, {
                    "operation_id": op_id,
                    "command_digest_sha256": command_digest,
                    "state": "PUBLISHED",
                    "result_branch": published,
                    "status": "UNKNOWN",
                    "result_digest_sha256": payload["result_digest_sha256"],
                })
                return True

    try:
        command = validate_command(raw, cfg)
    except Exception as exc:
        try:
            command = Command(
                raw=raw,
                operation_id=op_id,
                target_host=cfg.host_id,
                nonce=str(raw.get("nonce", "")),
                created_at=utc_now(),
                expires_at=utc_now() + dt.timedelta(minutes=1),
                action=str(raw.get("action", "invalid")),
                effect_class=str(raw.get("effect_class", "invalid")),
                timeout_seconds=cfg.default_timeout_seconds,
                cwd=None,
                argv=(),
                service=None,
                authorization_explicit=False,
                idempotency="no_retry",
            )
            payload = build_result(
                command,
                cfg,
                status="REJECTED",
                execution=None,
                error=str(exc),
                command_source_commit=source_commit,
            )
            save_local_record(cfg, op_id, {
                "operation_id": op_id,
                "command_digest_sha256": command_digest,
                "state": "EXECUTED_UNPUBLISHED",
                "status": "REJECTED",
                "payload": payload,
            })
            published = publish_result(cfg, repo_dir, command, payload)
            save_local_record(cfg, op_id, {
                "operation_id": op_id,
                "command_digest_sha256": command_digest,
                "state": "PUBLISHED",
                "result_branch": published,
                "status": "REJECTED",
                "result_digest_sha256": payload["result_digest_sha256"],
            })
            return True
        except Exception:
            return False

    save_local_record(cfg, op_id, {
        "operation_id": op_id,
        "command_digest_sha256": command_digest,
        "state": "PREPARED",
        "action": command.action,
        "effect_class": command.effect_class,
        "idempotency": command.idempotency,
        "prepared_at": utc_now().isoformat(),
        "command_source_commit": source_commit,
    })

    try:
        execution = execute_command(command, cfg)
        steps = execution.get("steps", [])
        if not steps:
            status = "ERROR"
        elif any(step.get("timed_out") for step in steps if isinstance(step, dict)):
            status = "TIMEOUT"
        elif all(step.get("returncode") == 0 for step in steps if isinstance(step, dict)):
            status = "PASS"
        else:
            status = "FAIL"
        payload = build_result(
            command,
            cfg,
            status=status,
            execution=execution,
            error=None,
            command_source_commit=source_commit,
        )
    except Exception as exc:
        payload = build_result(
            command,
            cfg,
            status="ERROR",
            execution=None,
            error=f"{type(exc).__name__}: {exc}",
            command_source_commit=source_commit,
        )

    save_local_record(cfg, op_id, {
        "operation_id": op_id,
        "command_digest_sha256": command_digest,
        "state": "EXECUTED_UNPUBLISHED",
        "status": payload["status"],
        "payload": payload,
    })

    published = publish_result(cfg, repo_dir, command, payload)
    save_local_record(cfg, op_id, {
        "operation_id": op_id,
        "command_digest_sha256": command_digest,
        "state": "PUBLISHED",
        "result_branch": published,
        "result_path": str(result_path(op_id)).replace(os.sep, "/"),
        "status": payload["status"],
        "result_digest_sha256": payload["result_digest_sha256"],
    })
    return True


def _command_from_cached_raw(raw: dict[str, Any], cfg: SupervisorConfig) -> Command:
    try:
        return validate_command(raw, cfg)
    except Exception:
        return Command(
            raw=raw,
            operation_id=str(raw.get("operation_id", "")),
            target_host=cfg.host_id,
            nonce=str(raw.get("nonce", "")),
            created_at=utc_now(),
            expires_at=utc_now() + dt.timedelta(minutes=1),
            action=str(raw.get("action", "cached")),
            effect_class=str(raw.get("effect_class", "cached")),
            timeout_seconds=cfg.default_timeout_seconds,
            cwd=str(raw.get("cwd", "")) or None,
            argv=tuple(str(x) for x in raw.get("argv", []) if isinstance(x, str)),
            service=str(raw.get("service", "")) or None,
            authorization_explicit=bool((raw.get("authorization") or {}).get("explicit", False))
            if isinstance(raw.get("authorization") or {}, dict)
            else False,
            idempotency=str(raw.get("idempotency", "no_retry")),
        )


def scan_once(cfg: SupervisorConfig) -> int:
    repo_dir = ensure_dispatch_clone(cfg)
    command_root = repo_dir / COMMAND_DIR
    if not command_root.exists():
        return 0
    processed = 0
    for path in sorted(command_root.glob("*.json")):
        if process_command_file(cfg, repo_dir, path):
            processed += 1
    return processed


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        process_query_limited_information = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, pid)
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def acquire_singleton(work_root: Path):
    lock = work_root / "supervisor.lock"
    work_root.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, f"{os.getpid()}\n".encode())
            os.close(fd)
            return lock
        except FileExistsError:
            try:
                existing_pid = int(lock.read_text(encoding="utf-8").strip())
            except Exception:
                existing_pid = -1
            if _pid_alive(existing_pid):
                raise OOBError(f"another OOB supervisor instance appears active: pid={existing_pid}")
            try:
                lock.unlink()
            except FileNotFoundError:
                pass
    raise OOBError(f"could not acquire OOB supervisor lock: {lock}")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Standalone out-of-band Salamanda host supervisor")
    p.add_argument("--host-id", default=os.environ.get("SALAMANDA_OOB_HOST_ID", ""), required=False)
    p.add_argument("--dispatch-repo", default=os.environ.get("SALAMANDA_OOB_DISPATCH_REPO", "https://github.com/nguyen1234asdasd/GPT-DISPATCH.git"))
    p.add_argument("--dispatch-branch", default=os.environ.get("SALAMANDA_OOB_DISPATCH_BRANCH", "main"))
    p.add_argument("--work-root", default=os.environ.get("SALAMANDA_OOB_WORK_ROOT", "~/.local/share/salamanda-oob"))
    p.add_argument("--poll-seconds", type=float, default=float(os.environ.get("SALAMANDA_OOB_POLL_SECONDS", "15")))
    p.add_argument("--allowed-root", action="append", default=[])
    p.add_argument("--allow-exec", action="append", default=[])
    p.add_argument("--allowed-service", action="append", default=[])
    p.add_argument("--max-output-bytes", type=int, default=200000)
    p.add_argument("--git-timeout-seconds", type=int, default=120)
    p.add_argument("--default-timeout-seconds", type=int, default=60)
    p.add_argument("--once", action="store_true")
    return p


def config_from_args(args: argparse.Namespace) -> SupervisorConfig:
    host_id = str(args.host_id).strip()
    if not HOST_ID_RE.match(host_id):
        raise OOBError("--host-id is required and must be safe")
    roots = tuple(_resolve_existing_or_future(x) for x in (args.allowed_root or [str(Path.home())]))
    allowed_exec = tuple(str(x) for x in args.allow_exec)
    allowed_services = tuple(str(x) for x in args.allowed_service)
    return SupervisorConfig(
        host_id=host_id,
        dispatch_repo=str(args.dispatch_repo),
        dispatch_branch=str(args.dispatch_branch),
        work_root=Path(args.work_root).expanduser().resolve(),
        poll_seconds=max(2.0, float(args.poll_seconds)),
        allowed_roots=roots,
        allowed_exec=allowed_exec,
        allowed_services=allowed_services,
        max_output_bytes=max(4096, min(int(args.max_output_bytes), 2_000_000)),
        git_timeout_seconds=max(10, min(int(args.git_timeout_seconds), 600)),
        default_timeout_seconds=max(1, min(int(args.default_timeout_seconds), 1800)),
    )


def main() -> int:
    args = _parser().parse_args()
    cfg = config_from_args(args)
    lock = acquire_singleton(cfg.work_root)
    try:
        if args.once:
            scan_once(cfg)
            return 0
        while True:
            try:
                scan_once(cfg)
            except Exception as exc:
                print(f"OOB supervisor scan error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            time.sleep(cfg.poll_seconds)
    finally:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
