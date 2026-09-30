from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import json
import os
import signal
import shutil
import subprocess
import sys
import time

from .config import ExecutionConfig, RuntimeProfile
from .task import StepSpec


class ExecutionLost(RuntimeError):
    """The persisted execution handle no longer exists."""


@dataclass(frozen=True)
class ExecutionResult:
    returncode: int
    timed_out: bool
    started_at: float
    finished_at: float
    log_path: Path
    output_tail: str
    unit_name: str | None = None
    result: str | None = None


def _safe_cwd(worktree: Path, relative: str) -> Path:
    root = worktree.resolve()
    path = (worktree / relative).resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"step cwd escapes worktree: {relative!r}")
    if not path.is_dir():
        raise FileNotFoundError(f"step cwd does not exist: {relative!r}")
    return path


def _read_env_file(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    if not path.is_file():
        raise FileNotFoundError(f"runtime profile env_file not found: {path}")
    result: dict[str, str] = {}
    for line_number, raw in enumerate(
        path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ValueError(
                f"invalid env_file syntax in {path} at line {line_number}"
            )
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or "\x00" in key or "\x00" in value:
            raise ValueError(f"invalid env_file entry in {path}")
        result[key] = value
    return result


def build_environment(
    profile: RuntimeProfile,
    env_extra: dict[str, str],
    base: dict[str, str] | None = None,
    worktree: Path | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    if profile.path_prepend:
        current = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["PATH"] = os.pathsep.join((*profile.path_prepend, current))
    env.update(dict(profile.environment))
    env.update(_read_env_file(profile.env_file))
    env.update(env_extra)
    add_workspace_pythonpath(env, worktree)
    return env


def add_workspace_pythonpath(env: dict[str, str], worktree: Path | None) -> None:
    if worktree is None:
        return
    src = (worktree / "src").resolve()
    if not src.is_dir():
        return
    src_text = str(src)
    current = env.get("PYTHONPATH", "")
    parts = [part for part in current.split(os.pathsep) if part] if current else []
    if src_text in parts:
        return
    env["PYTHONPATH"] = os.pathsep.join([src_text, *parts])


def preflight_step(
    worktree: Path,
    step: StepSpec,
    profile: RuntimeProfile,
) -> dict[str, str]:
    """Validate local execution inputs without running the task."""
    cwd = _safe_cwd(worktree, step.cwd)
    env_file_values = _read_env_file(profile.env_file)

    base_env = dict(os.environ)
    if profile.path_prepend:
        current = base_env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        base_env["PATH"] = os.pathsep.join((*profile.path_prepend, current))
    base_env.update(dict(profile.environment))
    base_env.update(env_file_values)

    executable = step.argv[0]
    if os.path.isabs(executable):
        resolved = Path(executable)
    elif "/" in executable:
        relative = Path(executable)
        if ".." in relative.parts:
            raise ValueError(
                f"step {step.id} executable path may not contain '..': {executable!r}"
            )
        resolved = (cwd / relative).resolve()
        root = worktree.resolve()
        if resolved != root and root not in resolved.parents:
            raise ValueError(
                f"step {step.id} executable escapes worktree: {executable!r}"
            )
    else:
        found = shutil.which(executable, path=base_env.get("PATH"))
        if found is None:
            raise FileNotFoundError(
                f"step {step.id} executable not found on runtime PATH: {executable!r}"
            )
        resolved = Path(found)

    if not resolved.is_file():
        raise FileNotFoundError(
            f"step {step.id} executable does not exist: {resolved}"
        )
    if not os.access(resolved, os.X_OK):
        raise PermissionError(
            f"step {step.id} executable is not executable: {resolved}"
        )
    return {
        "cwd": str(cwd),
        "executable": str(resolved),
    }


class DirectExecutor:
    """Development/test backend. It cannot re-attach after controller death."""

    supports_reattach = False

    def __init__(self, max_output_bytes: int = 200_000):
        self.max_output_bytes = max_output_bytes

    def make_unit_name(
        self, repo_id: str, task_id: str, step_id: str, attempt: int
    ) -> None:
        return None

    def cleanup(self, unit_name: str | None) -> None:
        return None

    def run_or_resume(
        self,
        *,
        worktree: Path,
        step: StepSpec,
        timeout_seconds: int,
        log_path: Path,
        env_extra: dict[str, str],
        profile: RuntimeProfile,
        unit_name: str | None,
        resume: bool,
    ) -> ExecutionResult:
        if resume:
            raise ExecutionLost("direct executor cannot re-attach to a prior process")
        cwd = _safe_cwd(worktree, step.cwd)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        env = build_environment(profile, env_extra, worktree=worktree)

        started = time.time()
        timed_out = False
        with log_path.open("ab", buffering=0) as log:
            proc = subprocess.Popen(
                list(step.argv),
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                returncode = proc.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    returncode = proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    returncode = proc.wait()

        finished = time.time()
        data = log_path.read_bytes()
        tail = data[-self.max_output_bytes :].decode("utf-8", errors="replace")
        return ExecutionResult(
            returncode=returncode,
            timed_out=timed_out,
            started_at=started,
            finished_at=finished,
            log_path=log_path,
            output_tail=tail,
            unit_name=None,
            result="timeout" if timed_out else ("success" if returncode == 0 else "exit-code"),
        )


class SystemdUserExecutor:
    """Production Linux backend using sibling transient user services.

    Each step is executed through a fixed Python wrapper. Task argv is stored in
    a local JSON spec, avoiding shell parsing and systemd argument expansion.
    """

    supports_reattach = True

    def __init__(self, config: ExecutionConfig):
        self.config = config

    @staticmethod
    def make_unit_name(
        repo_id: str, task_id: str, step_id: str, attempt: int
    ) -> str:
        raw = f"{repo_id}-{task_id}-{step_id}-a{attempt}"
        digest = sha256(raw.encode("utf-8")).hexdigest()[:12]
        safe = "".join(ch if ch.isalnum() else "-" for ch in raw).strip("-")
        safe = safe[:150]
        return f"salamanda-{safe}-{digest}.service"

    @staticmethod
    def _user_manager_env() -> dict[str, str]:
        env = os.environ.copy()
        runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        env["XDG_RUNTIME_DIR"] = runtime
        env.setdefault(
            "DBUS_SESSION_BUS_ADDRESS",
            f"unix:path={runtime}/bus",
        )
        return env

    @classmethod
    def _run(
        cls,
        args: list[str],
        timeout: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            args,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
            env=cls._user_manager_env(),
        )

    @staticmethod
    def _runner_result_path(log_path: Path) -> Path:
        return log_path.parent / "runner-result.json"

    @staticmethod
    def _load_runner_result(path: Path) -> dict | None:
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if int(raw.get("schema", 0)) != 1:
                return None
            return raw
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def _show(self, unit_name: str) -> dict[str, str]:
        proc = self._run(
            [
                "systemctl",
                "--user",
                "show",
                unit_name,
                "--no-pager",
                "--property=LoadState",
                "--property=ActiveState",
                "--property=SubState",
                "--property=Result",
                "--property=ExecMainStatus",
                "--property=MainPID",
                "--property=ExecMainStartTimestampMonotonic",
                "--property=ExecMainExitTimestampMonotonic",
            ]
        )
        values: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key] = value
        if values.get("LoadState") in {None, "not-found"}:
            raise ExecutionLost(f"systemd user unit not found: {unit_name}")
        return values

    def _journal_tail(self, unit_name: str) -> str:
        proc = self._run(
            [
                "journalctl",
                "--user",
                "-u",
                unit_name,
                "--no-pager",
                "--output=cat",
                "-n",
                "2000",
            ],
            timeout=30,
        )
        data = proc.stdout.encode("utf-8", errors="replace")
        return data[-self.config.max_log_tail_bytes :].decode(
            "utf-8", errors="replace"
        )

    @staticmethod
    def _is_finished(status: dict[str, str]) -> bool:
        active = status.get("ActiveState", "")
        sub = status.get("SubState", "")
        main_pid = status.get("MainPID", "")
        if active in {"failed", "inactive"}:
            return True
        return active == "active" and sub == "exited" and main_pid in {"", "0"}

    def cleanup(self, unit_name: str | None) -> None:
        if not unit_name:
            return
        self._run(["systemctl", "--user", "stop", unit_name], timeout=30)
        self._run(["systemctl", "--user", "reset-failed", unit_name], timeout=30)

    def run_or_resume(
        self,
        *,
        worktree: Path,
        step: StepSpec,
        timeout_seconds: int,
        log_path: Path,
        env_extra: dict[str, str],
        profile: RuntimeProfile,
        unit_name: str | None,
        resume: bool,
    ) -> ExecutionResult:
        if not unit_name:
            raise ValueError("systemd-user backend requires a unit name")
        _safe_cwd(worktree, step.cwd)
        attempt_dir = log_path.parent
        attempt_dir.mkdir(parents=True, exist_ok=True)
        spec_path = attempt_dir / "execution.json"
        runner_result_path = self._runner_result_path(log_path)

        durable = self._load_runner_result(runner_result_path)
        if durable is not None:
            returncode = int(durable["returncode"])
            output = self._journal_tail(unit_name)
            log_path.write_text(output, encoding="utf-8")
            return ExecutionResult(
                returncode=returncode,
                timed_out=False,
                started_at=time.time(),
                finished_at=time.time(),
                log_path=log_path,
                output_tail=output,
                unit_name=unit_name,
                result="success" if returncode == 0 else "exit-code",
            )

        if not resume:
            payload = {
                "worktree": str(worktree.resolve()),
                "cwd": step.cwd,
                "argv": list(step.argv),
                "result_path": str(runner_result_path),
                "env_extra": env_extra,
                "profile": {
                    "path_prepend": list(profile.path_prepend),
                    "environment": dict(profile.environment),
                    "env_file": str(profile.env_file) if profile.env_file else None,
                },
            }
            spec_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            proc = self._run(
                [
                    "systemd-run",
                    "--user",
                    "--quiet",
                    f"--unit={unit_name}",
                    "--service-type=exec",
                    f"--property=RuntimeMaxSec={timeout_seconds}s",
                    "--property=TimeoutStopSec=15s",
                    "--property=KillMode=control-group",
                    "--description=Salamanda deterministic task step",
                    "--",
                    sys.executable,
                    str(Path(__file__).with_name("step_runner.py").resolve()),
                    str(spec_path),
                ],
                timeout=30,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"systemd-run failed for {unit_name}: {proc.stdout[-8000:]}"
                )
            started_at = time.time()
        else:
            status = self._show(unit_name)
            started_at = time.time()
            start_mono = status.get("ExecMainStartTimestampMonotonic")
            if start_mono and start_mono.isdigit():
                # Monotonic timestamps cannot be converted safely to wall time
                # after reboot; the persisted SQLite started_at remains canonical.
                pass

        while True:
            durable = self._load_runner_result(runner_result_path)
            if durable is not None:
                returncode = int(durable["returncode"])
                output = self._journal_tail(unit_name)
                log_path.write_text(output, encoding="utf-8")
                return ExecutionResult(
                    returncode=returncode,
                    timed_out=False,
                    started_at=started_at,
                    finished_at=time.time(),
                    log_path=log_path,
                    output_tail=output,
                    unit_name=unit_name,
                    result="success" if returncode == 0 else "exit-code",
                )
            try:
                status = self._show(unit_name)
            except ExecutionLost:
                durable = self._load_runner_result(runner_result_path)
                if durable is not None:
                    returncode = int(durable["returncode"])
                    output = self._journal_tail(unit_name)
                    log_path.write_text(output, encoding="utf-8")
                    return ExecutionResult(
                        returncode=returncode,
                        timed_out=False,
                        started_at=started_at,
                        finished_at=time.time(),
                        log_path=log_path,
                        output_tail=output,
                        unit_name=unit_name,
                        result="success" if returncode == 0 else "exit-code",
                    )
                raise
            if self._is_finished(status):
                break
            time.sleep(self.config.poll_seconds)

        finished_at = time.time()
        result_name = status.get("Result") or "unknown"
        try:
            returncode = int(status.get("ExecMainStatus") or "1")
        except ValueError:
            returncode = 1
        timed_out = result_name == "timeout"
        output = self._journal_tail(unit_name)
        log_path.write_text(output, encoding="utf-8")
        return ExecutionResult(
            returncode=returncode,
            timed_out=timed_out,
            started_at=started_at,
            finished_at=finished_at,
            log_path=log_path,
            output_tail=output,
            unit_name=unit_name,
            result=result_name,
        )


def build_executor(config: ExecutionConfig):
    if config.backend == "systemd-user":
        return SystemdUserExecutor(config)
    return DirectExecutor(max_output_bytes=config.max_log_tail_bytes)
