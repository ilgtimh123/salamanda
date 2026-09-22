from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os
import tomllib


@dataclass(frozen=True)
class AgentConfig:
    command: tuple[str, ...]
    timeout_minutes: int = 60
    max_output_bytes: int = 2_000_000


@dataclass(frozen=True)
class RepoConfig:
    id: str
    url: str
    branch: str = "main"
    enabled: bool = True
    poll_seconds: int | None = None
    task_glob: str = ".agent/tasks/*.md"
    agent_command: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ControllerConfig:
    workspace_root: Path
    poll_seconds: int = 300
    stagger_seconds: int = 0
    max_parallel_tasks: int = 2
    max_attempts: int = 3
    retry_backoff_seconds: tuple[int, ...] = (300, 600, 900, 1200, 1800)
    scan_tick_seconds: float = 1.0
    git_fetch_timeout_seconds: int = 120
    allow_task_test_commands: bool = True
    allowed_test_prefixes: tuple[str, ...] = (
        "python ", "python3 ", "pytest", "npm test", "npm run ", "pnpm ",
        "yarn ", "go test", "cargo test", "make test", "make check",
    )


@dataclass(frozen=True)
class Config:
    controller: ControllerConfig
    agent: AgentConfig
    repos: tuple[RepoConfig, ...] = field(default_factory=tuple)


def _as_tuple(value, *, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ValueError(f"{name} must be an array of strings")
    return tuple(value)


def load_config(path: str | Path) -> Config:
    path = Path(path).expanduser().resolve()
    with path.open("rb") as f:
        raw = tomllib.load(f)

    c = raw.get("controller", {})
    a = raw.get("agent", {})

    workspace = Path(c.get("workspace_root", "~/.local/share/salamanda")).expanduser().resolve()
    retry = tuple(int(x) for x in c.get("retry_backoff_seconds", [300, 600, 900, 1200, 1800]))
    prefixes = tuple(str(x) for x in c.get("allowed_test_prefixes", list(ControllerConfig.allowed_test_prefixes)))

    controller = ControllerConfig(
        workspace_root=workspace,
        poll_seconds=int(c.get("poll_seconds", 300)),
        stagger_seconds=int(c.get("stagger_seconds", 0)),
        max_parallel_tasks=max(1, int(c.get("max_parallel_tasks", 2))),
        max_attempts=max(1, int(c.get("max_attempts", 3))),
        retry_backoff_seconds=retry,
        scan_tick_seconds=max(0.2, float(c.get("scan_tick_seconds", 1.0))),
        git_fetch_timeout_seconds=max(10, int(c.get("git_fetch_timeout_seconds", 120))),
        allow_task_test_commands=bool(c.get("allow_task_test_commands", True)),
        allowed_test_prefixes=prefixes,
    )

    cmd = a.get("command")
    if cmd is None:
        cmd = ["python3", "-m", "salamanda.stub_agent"]
    agent = AgentConfig(
        command=_as_tuple(cmd, name="agent.command"),
        timeout_minutes=max(1, int(a.get("timeout_minutes", 60))),
        max_output_bytes=max(10_000, int(a.get("max_output_bytes", 2_000_000))),
    )

    repos: list[RepoConfig] = []
    seen: set[str] = set()
    for item in raw.get("repos", []):
        rid = str(item["id"]).strip()
        if not rid or rid in seen:
            raise ValueError(f"duplicate or empty repo id: {rid!r}")
        seen.add(rid)
        override = item.get("agent_command")
        repos.append(
            RepoConfig(
                id=rid,
                url=str(item["url"]),
                branch=str(item.get("branch", "main")),
                enabled=bool(item.get("enabled", True)),
                poll_seconds=int(item["poll_seconds"]) if "poll_seconds" in item else None,
                task_glob=str(item.get("task_glob", ".agent/tasks/*.md")),
                agent_command=_as_tuple(override, name=f"repos[{rid}].agent_command") if override else None,
            )
        )

    if not repos:
        raise ValueError("at least one [[repos]] entry is required")
    return Config(controller=controller, agent=agent, repos=tuple(repos))


def default_config_path() -> Path:
    return Path(os.environ.get("SALAMANDA_CONFIG", "config.toml")).expanduser()
