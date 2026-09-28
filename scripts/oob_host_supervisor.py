#!/usr/bin/env python3
"""Salamanda out-of-band host supervisor.

This file intentionally uses only the Python standard library and git CLI. It is
installed/copied outside the Salamanda virtualenv so it remains available when
`salamanda.service`, its editable install, or its controller runtime is broken.

Transport model:
  command branch: oob/cmd/<target_id>/<operation_id>
    .oob/command.json
  result branch:  oob/result/<target_id>/<operation_id>
    .oob/results/<operation_id>.json

The supervisor never executes shell strings. Commands select a fixed built-in or
locally configured named action. Generic argv execution is disabled by default.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
SAFE_NONCE_RE = re.compile(r"^[A-Za-z0-9._:-]{12,160}$")
ALLOWED_EFFECTS = {"read_only", "idempotent_mutation", "non_idempotent"}
BUILTIN_ACTIONS = {
    "host_probe",
    "service_status",
    "service_restart",
    "salamanda_runtime_probe",
    "named_action",
    "bounded_exec",
}


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat().replace("+00:00", "Z")


def parse_time(value: str) -> dt.datetime:
    value = value.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return parsed.astimezone(dt.timezone.utc)


def canonical_json(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run(argv: list[str], *, cwd: Path | None = None, timeout: int = 60, max_bytes: int = 65536) -> dict[str, Any]:
    if not argv or not all(isinstance(x, str) and x for x in argv):
        raise ValueError("argv must be a non-empty array of non-empty strings")
    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=max(1, timeout),
            shell=False,
            check=False,
        )
        timed_out = False
        rc = int(proc.returncode)
        out_raw = proc.stdout or b""
        err_raw = proc.stderr or b""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = 124
        out_raw = exc.stdout or b""
        err_raw = exc.stderr or b""
    elapsed_ms = int((time.monotonic() - started) * 1000)
    max_bytes = max(1024, int(max_bytes))
    return {
        "argv": argv,
        "cwd": str(cwd) if cwd else None,
        "returncode": rc,
        "timed_out": timed_out,
        "duration_ms": elapsed_ms,
        "stdout": out_raw[:max_bytes].decode("utf-8", errors="replace"),
        "stderr": err_raw[:max_bytes].decode("utf-8", errors="replace"),
        "stdout_sha256": sha256_bytes(out_raw),
        "stderr_sha256": sha256_bytes(err_raw),
        "stdout_truncated": len(out_raw) > max_bytes,
        "stderr_truncated": len(err_raw) > max_bytes,
    }


def git(repo: Path, args: list[str], *, timeout: int = 120, max_bytes: int = 262144) -> dict[str, Any]:
    return run(["git", "-C", str(repo), *args], timeout=timeout, max_bytes=max_bytes)


def must_ok(result: dict[str, Any], what: str) -> dict[str, Any]:
    if result["returncode"] != 0:
        raise RuntimeError(f"{what} failed: {result['stderr'][-4000:]}")
    return result


def safe_inside(path: Path, roots: list[Path]) -> bool:
    resolved = path.expanduser().resolve()
    for root in roots:
        rr = root.expanduser().resolve()
        if resolved == rr or rr in resolved.parents:
            return True
    return False


def command_digest(command: dict[str, Any]) -> str:
    return sha256_bytes(canonical_json(command))


class Supervisor:
    def __init__(self, config_path: Path):
        self.config_path = config_path.expanduser().resolve()
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self._validate_config()
        self.target_id = self.config["target_id"]
        self.repo_url = self.config["transport_repo"]
        self.policy_generation = str(self.config["policy_generation"])
        self.state_root = Path(self.config.get("state_root", "~/.local/share/salamanda-oob")).expanduser().resolve()
        self.transport_repo = self.state_root / "transport"
        self.result_repo = self.state_root / "result-publisher"
        self.state_file = self.state_root / "processed.json"
        self.max_output_bytes = max(4096, int(self.config.get("max_output_bytes", 65536)))
        self.command_timeout_seconds = max(1, int(self.config.get("command_timeout_seconds", 120)))
        self.poll_seconds = max(2, int(self.config.get("poll_seconds", 15)))
        self.allowed_cwd_roots = [Path(x).expanduser().resolve() for x in self.config.get("allowed_cwd_roots", [])]
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.processed = self._load_state()

    def _validate_config(self) -> None:
        if int(self.config.get("schema", 0)) != 1:
            raise ValueError("config.schema must be 1")
        target = str(self.config.get("target_id", ""))
        if not SAFE_ID_RE.fullmatch(target):
            raise ValueError("unsafe target_id")
        repo = str(self.config.get("transport_repo", ""))
        if not repo:
            raise ValueError("transport_repo is required")
        generation = str(self.config.get("policy_generation", ""))
        if not generation or len(generation) > 128:
            raise ValueError("policy_generation is required")
        named = self.config.get("named_actions", {})
        if not isinstance(named, dict):
            raise ValueError("named_actions must be an object")
        for name, spec in named.items():
            if not SAFE_ID_RE.fullmatch(str(name)) or not isinstance(spec, dict):
                raise ValueError("invalid named action")
            argv = spec.get("argv")
            if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
                raise ValueError(f"named action {name} requires argv[]")
            if str(spec.get("effect_class", "read_only")) not in ALLOWED_EFFECTS:
                raise ValueError(f"named action {name} has invalid effect_class")

    def _load_state(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {"schema": 1, "processed": {}}
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return {"schema": 1, "processed": {}}
        if not isinstance(state, dict) or not isinstance(state.get("processed"), dict):
            return {"schema": 1, "processed": {}}
        return state

    def _save_state(self) -> None:
        atomic_json(self.state_file, self.processed)

    def ensure_repo(self, path: Path) -> None:
        if (path / ".git").exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        result = run(["git", "clone", "--filter=blob:none", "--no-checkout", self.repo_url, str(path)], timeout=180)
        must_ok(result, f"clone {self.repo_url}")
        must_ok(git(path, ["config", "user.name", "Salamanda OOB Supervisor"]), "git user.name")
        must_ok(git(path, ["config", "user.email", "salamanda-oob@localhost"]), "git user.email")

    def command_refs(self) -> list[tuple[str, str]]:
        self.ensure_repo(self.transport_repo)
        pattern = f"refs/heads/oob/cmd/{self.target_id}/*"
        result = run(["git", "ls-remote", "--heads", "origin", pattern], cwd=self.transport_repo, timeout=60)
        must_ok(result, "list OOB commands")
        refs: list[tuple[str, str]] = []
        for line in result["stdout"].splitlines():
            parts = line.split()
            if len(parts) != 2:
                continue
            sha, ref = parts
            op = ref.rsplit("/", 1)[-1]
            if re.fullmatch(r"[0-9a-f]{40}", sha) and SAFE_ID_RE.fullmatch(op):
                refs.append((op, sha))
        return sorted(refs)

    def load_command(self, operation_id: str, commit_sha: str) -> dict[str, Any]:
        local_ref = f"refs/remotes/oob-command/{operation_id}"
        must_ok(git(self.transport_repo, ["fetch", "--force", "origin", f"{commit_sha}:{local_ref}"]), "fetch command")
        shown = must_ok(git(self.transport_repo, ["show", f"{commit_sha}:.oob/command.json"]), "read command")
        command = json.loads(shown["stdout"])
        if not isinstance(command, dict):
            raise ValueError("command must be a JSON object")
        return command

    def validate_command(self, operation_id: str, command: dict[str, Any], commit_sha: str) -> None:
        if int(command.get("schema", 0)) != 1:
            raise ValueError("command.schema must be 1")
        if command.get("operation_id") != operation_id:
            raise ValueError("operation_id does not match command branch")
        if not SAFE_ID_RE.fullmatch(operation_id):
            raise ValueError("unsafe operation_id")
        if command.get("target_id") != self.target_id:
            raise ValueError("target_id mismatch")
        nonce = str(command.get("nonce", ""))
        if not SAFE_NONCE_RE.fullmatch(nonce):
            raise ValueError("invalid nonce")
        if str(command.get("policy_generation", "")) != self.policy_generation:
            raise ValueError("policy_generation mismatch")
        effect = str(command.get("effect_class", ""))
        if effect not in ALLOWED_EFFECTS:
            raise ValueError("invalid effect_class")
        action = str(command.get("action", ""))
        if action not in BUILTIN_ACTIONS:
            raise ValueError("unsupported action")
        created = parse_time(str(command.get("created_at", "")))
        expires = parse_time(str(command.get("expires_at", "")))
        now = utc_now()
        if expires <= created:
            raise ValueError("expires_at must be after created_at")
        max_ttl = max(60, int(self.config.get("max_ttl_seconds", 1800)))
        if (expires - created).total_seconds() > max_ttl:
            raise ValueError("command TTL exceeds local maximum")
        if now > expires:
            raise ValueError("command expired")
        if created > now + dt.timedelta(minutes=5):
            raise ValueError("command created_at is too far in the future")
        if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
            raise ValueError("invalid command commit identity")
        if effect != "read_only":
            auth = command.get("authorization")
            if not isinstance(auth, dict) or auth.get("explicit_boss") is not True:
                raise ValueError("mutation requires authorization.explicit_boss=true")
            if not str(auth.get("event_identity", "")).strip():
                raise ValueError("mutation requires authorization.event_identity")

    def _service_unit(self, command: dict[str, Any]) -> str:
        unit = str(command.get("service", self.config.get("salamanda", {}).get("service_unit", "salamanda.service")))
        allowed = set(self.config.get("allowed_services", [self.config.get("salamanda", {}).get("service_unit", "salamanda.service")]))
        if unit not in allowed:
            raise ValueError("service not allowlisted")
        if not re.fullmatch(r"[A-Za-z0-9@_.:-]+\.service", unit):
            raise ValueError("unsafe service unit")
        return unit

    def _systemctl(self) -> list[str]:
        return list(self.config.get("systemctl_argv_prefix", ["systemctl", "--user"]))

    def _service_status(self, unit: str) -> dict[str, Any]:
        return run(self._systemctl() + ["show", unit, "--no-pager", "--property=ActiveState,SubState,MainPID,ExecStart,FragmentPath"], timeout=30, max_bytes=self.max_output_bytes)

    def compile_action(self, command: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
        action = str(command["action"])
        effect = str(command["effect_class"])
        steps: list[dict[str, Any]] = []
        if action == "host_probe":
            return steps, "host_probe"
        if action == "service_status":
            unit = self._service_unit(command)
            steps.append({"argv": self._systemctl() + ["show", unit, "--no-pager", "--property=ActiveState,SubState,MainPID,ExecStart,FragmentPath"], "cwd": None})
            return steps, action
        if action == "service_restart":
            if effect != "idempotent_mutation":
                raise ValueError("service_restart requires idempotent_mutation")
            unit = self._service_unit(command)
            steps.append({"argv": self._systemctl() + ["restart", unit], "cwd": None})
            steps.append({"argv": self._systemctl() + ["show", unit, "--no-pager", "--property=ActiveState,SubState,MainPID,ExecStart,FragmentPath"], "cwd": None})
            return steps, action
        if action == "salamanda_runtime_probe":
            sal = self.config.get("salamanda", {})
            repo_root = Path(str(sal.get("repo_root", ""))).expanduser().resolve()
            venv_python = str(sal.get("venv_python", ""))
            unit = str(sal.get("service_unit", "salamanda.service"))
            if not repo_root.is_dir() or not venv_python:
                raise ValueError("local salamanda repo_root/venv_python not configured")
            probe = (
                "import json,sys; import salamanda; "
                "from salamanda import remote_output_guard; "
                "from salamanda.multinode import MultiNodeExecutor; "
                "print(json.dumps({'sys_executable':sys.executable,'sys_prefix':sys.prefix,"
                "'salamanda_file':salamanda.__file__,'remote_output_guard_file':remote_output_guard.__file__,"
                "'guard_active':bool(getattr(MultiNodeExecutor,'_SALAMANDA_REMOTE_OUTPUT_GUARD',False))},sort_keys=True))"
            )
            steps.append({"argv": ["git", "-C", str(repo_root), "rev-parse", "HEAD"], "cwd": repo_root})
            steps.append({"argv": [venv_python, "-c", probe], "cwd": repo_root})
            steps.append({"argv": self._systemctl() + ["show", unit, "--no-pager", "--property=ActiveState,SubState,MainPID,ExecStart,FragmentPath"], "cwd": None})
            return steps, action
        if action == "named_action":
            name = str(command.get("name", ""))
            spec = self.config.get("named_actions", {}).get(name)
            if not isinstance(spec, dict):
                raise ValueError("unknown named action")
            required_effect = str(spec.get("effect_class", "read_only"))
            if effect != required_effect:
                raise ValueError("named action effect_class mismatch")
            cwd = Path(str(spec.get("cwd"))).expanduser().resolve() if spec.get("cwd") else None
            steps.append({"argv": list(spec["argv"]), "cwd": cwd})
            return steps, f"named_action:{name}"
        if action == "bounded_exec":
            if not bool(self.config.get("bounded_exec_enabled", False)):
                raise ValueError("bounded_exec disabled by local policy")
            argv = command.get("argv")
            if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
                raise ValueError("bounded_exec requires argv[]")
            allowed = set(str(x) for x in self.config.get("allowed_executables", []))
            exe = argv[0]
            if exe not in allowed and Path(exe).name not in allowed:
                raise ValueError("executable not allowlisted")
            cwd_raw = command.get("cwd")
            if not cwd_raw:
                raise ValueError("bounded_exec requires cwd")
            cwd = Path(str(cwd_raw)).expanduser().resolve()
            if not self.allowed_cwd_roots or not safe_inside(cwd, self.allowed_cwd_roots):
                raise ValueError("cwd outside allowed roots")
            steps.append({"argv": list(argv), "cwd": cwd})
            return steps, action
        raise ValueError("unsupported action")

    def execute(self, command: dict[str, Any]) -> dict[str, Any]:
        action = str(command["action"])
        if action == "host_probe":
            return {
                "action": action,
                "steps": [],
                "host": {
                    "hostname": socket.gethostname(),
                    "platform": platform.platform(),
                    "python": sys.executable,
                    "python_version": platform.python_version(),
                    "pid": os.getpid(),
                    "uid": getattr(os, "getuid", lambda: None)(),
                },
                "success": True,
            }
        compiled, label = self.compile_action(command)
        step_results = []
        success = True
        for step in compiled:
            result = run(
                list(step["argv"]),
                cwd=step.get("cwd"),
                timeout=min(self.command_timeout_seconds, max(1, int(command.get("timeout_seconds", self.command_timeout_seconds)))),
                max_bytes=self.max_output_bytes,
            )
            step_results.append(result)
            if result["returncode"] != 0:
                success = False
                break
        return {"action": label, "steps": step_results, "success": success}

    def result_branch_exists(self, operation_id: str) -> str | None:
        ref = f"refs/heads/oob/result/{self.target_id}/{operation_id}"
        result = run(["git", "ls-remote", "--heads", "origin", ref], cwd=self.transport_repo, timeout=60)
        must_ok(result, "check result branch")
        line = result["stdout"].strip()
        if not line:
            return None
        return line.split()[0]

    def publish_result(self, operation_id: str, result_payload: dict[str, Any]) -> str:
        self.ensure_repo(self.result_repo)
        branch = f"oob/result/{self.target_id}/{operation_id}"
        existing = self.result_branch_exists(operation_id)
        if existing:
            return existing
        must_ok(git(self.result_repo, ["fetch", "--force", "origin", "main:refs/remotes/origin/main"]), "fetch main")
        must_ok(git(self.result_repo, ["checkout", "--force", "-B", "oob-publish", "refs/remotes/origin/main"]), "checkout publisher")
        must_ok(git(self.result_repo, ["reset", "--hard", "refs/remotes/origin/main"]), "reset publisher")
        path = self.result_repo / ".oob" / "results" / f"{operation_id}.json"
        atomic_json(path, result_payload)
        must_ok(git(self.result_repo, ["add", str(path.relative_to(self.result_repo))]), "stage OOB result")
        must_ok(git(self.result_repo, ["commit", "-m", f"OOB result {self.target_id}/{operation_id}"]), "commit OOB result")
        commit = must_ok(git(self.result_repo, ["rev-parse", "HEAD"]), "resolve result commit")["stdout"].strip()
        must_ok(git(self.result_repo, ["push", "origin", f"HEAD:refs/heads/{branch}"]), "push OOB result")
        return commit

    def process_one(self, operation_id: str, command_sha: str) -> dict[str, Any]:
        if operation_id in self.processed.get("processed", {}):
            return {"operation_id": operation_id, "state": "ALREADY_PROCESSED"}
        command: dict[str, Any] | None = None
        validation_error: str | None = None
        execution: dict[str, Any] | None = None
        started_at = iso_now()
        try:
            command = self.load_command(operation_id, command_sha)
            self.validate_command(operation_id, command, command_sha)
            execution = self.execute(command)
            status = "SUCCEEDED" if execution.get("success") else "FAILED"
        except Exception as exc:
            validation_error = f"{type(exc).__name__}: {exc}"
            status = "REJECTED" if execution is None else "FAILED"
        finished_at = iso_now()
        payload = {
            "schema": 1,
            "operation_id": operation_id,
            "target_id": self.target_id,
            "status": status,
            "command_commit_sha": command_sha,
            "command_sha256": command_digest(command) if isinstance(command, dict) else None,
            "nonce": command.get("nonce") if isinstance(command, dict) else None,
            "policy_generation": self.policy_generation,
            "effect_class": command.get("effect_class") if isinstance(command, dict) else None,
            "action": command.get("action") if isinstance(command, dict) else None,
            "supervisor_identity": {
                "hostname": socket.gethostname(),
                "target_id": self.target_id,
                "pid": os.getpid(),
                "python": sys.executable,
                "script_sha256": sha256_bytes(Path(__file__).read_bytes()),
            },
            "started_at": started_at,
            "finished_at": finished_at,
            "validation_error": validation_error,
            "execution": execution,
        }
        result_commit = self.publish_result(operation_id, payload)
        self.processed.setdefault("processed", {})[operation_id] = {
            "command_commit_sha": command_sha,
            "result_commit_sha": result_commit,
            "status": status,
            "finished_at": finished_at,
        }
        self._save_state()
        return {"operation_id": operation_id, "state": status, "result_commit_sha": result_commit}

    def poll_once(self) -> list[dict[str, Any]]:
        results = []
        for operation_id, sha in self.command_refs():
            if operation_id in self.processed.get("processed", {}):
                continue
            results.append(self.process_one(operation_id, sha))
        return results

    def loop(self) -> None:
        while True:
            try:
                self.poll_once()
            except Exception as exc:
                print(f"{iso_now()} OOB supervisor poll error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            time.sleep(self.poll_seconds)


def main() -> int:
    parser = argparse.ArgumentParser(prog="salamanda-oob-host-supervisor")
    parser.add_argument("--config", required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    supervisor = Supervisor(Path(args.config))
    if args.once:
        print(json.dumps({"schema": 1, "results": supervisor.poll_once()}, ensure_ascii=False, indent=2))
        return 0
    supervisor.loop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
