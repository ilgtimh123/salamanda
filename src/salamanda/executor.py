from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import signal
import subprocess
import time

from .task import StepSpec


@dataclass(frozen=True)
class ExecutionResult:
    returncode: int
    timed_out: bool
    started_at: float
    finished_at: float
    log_path: Path
    output_tail: str


class DirectExecutor:
    """Deterministic argv executor.

    This backend is portable and useful for tests/development. It does not
    provide crash re-attachment; production Linux deployments should use the
    systemd-user backend once configured.
    """

    def __init__(self, max_output_bytes: int = 200_000):
        self.max_output_bytes = max_output_bytes

    @staticmethod
    def _cwd(worktree: Path, relative: str) -> Path:
        root = worktree.resolve()
        path = (worktree / relative).resolve()
        if path != root and root not in path.parents:
            raise ValueError(f"step cwd escapes worktree: {relative!r}")
        if not path.is_dir():
            raise FileNotFoundError(f"step cwd does not exist: {relative!r}")
        return path

    def run(
        self,
        *,
        worktree: Path,
        step: StepSpec,
        timeout_seconds: int,
        log_path: Path,
        env_extra: dict[str, str],
    ) -> ExecutionResult:
        cwd = self._cwd(worktree, step.cwd)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.update(env_extra)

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
        )
