from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import subprocess


@dataclass(frozen=True)
class AgentResult:
    returncode: int
    output: str
    timed_out: bool = False


class CommandAgent:
    def __init__(self, command: tuple[str, ...], max_output_bytes: int = 2_000_000):
        self.command = command
        self.max_output_bytes = max_output_bytes

    def run(self, *, worktree: Path, prompt: str, timeout_seconds: int, env_extra: dict[str, str]) -> AgentResult:
        env = os.environ.copy()
        env.update(env_extra)
        try:
            proc = subprocess.run(
                list(self.command),
                cwd=worktree,
                input=prompt,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout_seconds,
                env=env,
            )
            output = proc.stdout or ""
            if len(output.encode("utf-8", errors="replace")) > self.max_output_bytes:
                output = output[-self.max_output_bytes :]
            return AgentResult(returncode=proc.returncode, output=output)
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout or ""
            if isinstance(out, bytes):
                out = out.decode("utf-8", errors="replace")
            return AgentResult(returncode=124, output=out[-self.max_output_bytes :], timed_out=True)
