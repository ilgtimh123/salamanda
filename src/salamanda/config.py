from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os
import re
import tomllib

REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
NODE_ID_RE = REPO_ID_RE
CAPABILITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


@dataclass(frozen=True)
class AgentConfig:
    command: tuple[str, ...]
    timeout_minutes: int = 60
    max_output_bytes: int = 2_000_000


@dataclass(frozen=True)
class NodeConfig:
    id: str
    mode: str = "local"
    enabled: bool = True
    endpoint: str | None = None
    token_env: str | None = None
    os: str | None = None
    capabilities: tuple[str, ...] = ()
    cpu_cores: int = 0
    ram_mb: int = 0
    reserve_ram_mb: int = 4096
    gpu: bool = False
    vram_mb: int = 0
    gpu_slots: int = 0
    priority: int = 0
    work_root: str | None = None
    listen_host: str = "127.0.0.1"
    listen_port: int = 8781


@dataclass(frozen=True)
class ExecutionConfig:
    backend: str = "direct"
    poll_seconds: float = 0.5
    max_log_tail_bytes: int = 200_000
    resource_groups: tuple[tuple[str, int], ...] = (("default", 2),)
    nodes: tuple[NodeConfig, ...] = ()
    remote_poll_seconds: float = 2.0
    remote_lost_grace_seconds: int = 120
    remote_request_timeout_seconds: int = 15
    max_bundle_bytes: int = 64 * 1024 * 1024
    max_sync_bytes: int = 64 * 1024 * 1024

    def limit_for(self, group: str) -> int:
        values = dict(self.resource_groups)
        return max(1, int(values.get(group, values.get("default", 1))))

    def node(self, node_id: str) -> NodeConfig:
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise KeyError(node_id)


@dataclass(frozen=True)
class RuntimeProfile:
    name: str
    path_prepend: tuple[str, ...] = ()
    environment: tuple[tuple[str, str], ...] = ()
    env_file: Path | None = None
    placement: str = "local"
    node_os: tuple[str, ...] = ()
    node_capabilities: tuple[str, ...] = ()
    min_cpu_cores: int = 1
    min_ram_mb: int = 0
    requires_gpu: bool = False
    min_vram_mb: int = 0
    gpu_slots: int = 0
    prefer_node: str | None = None
    locality_nodes: tuple[str, ...] = ()
    strict_locality: bool = False
    sync_back: bool = True

    @property
    def node_constrained(self) -> bool:
        return self.placement != "local"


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
    execution: ExecutionConfig
    profiles: tuple[RuntimeProfile, ...] = field(default_factory=tuple)
    repos: tuple[RepoConfig, ...] = field(default_factory=tuple)

    def profile(self, name: str) -> RuntimeProfile:
        for profile in self.profiles:
            if profile.name == name:
                return profile
        raise KeyError(name)


def _as_tuple(value, *, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ValueError(f"{name} must be an array of strings")
    return tuple(value)


def _parse_nodes(raw: object) -> tuple[NodeConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("nodes must be an array of TOML tables")
    nodes: list[NodeConfig] = []
    seen: set[str] = set()
    local_count = 0
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"nodes[{index}] must be a TOML table")
        node_id = str(item.get("id", "")).strip()
        if not NODE_ID_RE.match(node_id) or node_id in seen:
            raise ValueError(f"duplicate or unsafe node id: {node_id!r}")
        seen.add(node_id)
        mode = str(item.get("mode", "local")).strip().lower()
        if mode not in {"local", "remote-http"}:
            raise ValueError(f"nodes[{node_id}].mode must be 'local' or 'remote-http'")
        if mode == "local":
            local_count += 1
            if local_count > 1:
                raise ValueError("at most one enabled/configured local node is supported per controller")
        endpoint = str(item.get("endpoint", "")).strip() or None
        token_env = str(item.get("token_env", "")).strip() or None
        if mode == "remote-http":
            if endpoint is None or not endpoint.startswith(("http://", "https://")):
                raise ValueError(f"nodes[{node_id}] remote-http requires http(s) endpoint")
            if not token_env:
                raise ValueError(f"nodes[{node_id}] remote-http requires token_env")
        capabilities = _as_tuple(
            item.get("capabilities", []),
            name=f"nodes[{node_id}].capabilities",
        )
        if any(not CAPABILITY_RE.match(value) for value in capabilities):
            raise ValueError(f"nodes[{node_id}].capabilities contains an unsafe value")
        cpu_cores = int(item.get("cpu_cores", 0))
        ram_mb = int(item.get("ram_mb", 0))
        reserve_ram_mb = int(item.get("reserve_ram_mb", 4096))
        vram_mb = int(item.get("vram_mb", 0))
        gpu = bool(item.get("gpu", vram_mb > 0))
        gpu_slots = int(item.get("gpu_slots", 1 if gpu else 0))
        listen_port = int(item.get("listen_port", 8781))
        for field_name, value in (
            ("cpu_cores", cpu_cores),
            ("ram_mb", ram_mb),
            ("reserve_ram_mb", reserve_ram_mb),
            ("vram_mb", vram_mb),
            ("gpu_slots", gpu_slots),
        ):
            if value < 0:
                raise ValueError(f"nodes[{node_id}].{field_name} must be >= 0")
        if listen_port < 1 or listen_port > 65535:
            raise ValueError(f"nodes[{node_id}].listen_port must be 1..65535")
        nodes.append(
            NodeConfig(
                id=node_id,
                mode=mode,
                enabled=bool(item.get("enabled", True)),
                endpoint=endpoint.rstrip("/") if endpoint else None,
                token_env=token_env,
                os=(str(item.get("os", "")).strip().lower() or None),
                capabilities=capabilities,
                cpu_cores=cpu_cores,
                ram_mb=ram_mb,
                reserve_ram_mb=reserve_ram_mb,
                gpu=gpu,
                vram_mb=vram_mb,
                gpu_slots=gpu_slots,
                priority=int(item.get("priority", 0)),
                work_root=(str(item.get("work_root", "")).strip() or None),
                listen_host=str(item.get("listen_host", "127.0.0.1")).strip(),
                listen_port=listen_port,
            )
        )
    return tuple(nodes)


def load_config(path: str | Path) -> Config:
    path = Path(path).expanduser().resolve()
    with path.open("rb") as f:
        raw = tomllib.load(f)

    c = raw.get("controller", {})
    a = raw.get("agent", {})
    e = raw.get("execution", {})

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

    backend = str(e.get("backend", "direct")).strip()
    if backend not in {"direct", "systemd-user"}:
        raise ValueError("execution.backend must be 'direct' or 'systemd-user'")
    resource_raw = e.get("resource_groups", {"default": controller.max_parallel_tasks})
    if not isinstance(resource_raw, dict):
        raise ValueError("execution.resource_groups must be a TOML table")
    resource_groups: list[tuple[str, int]] = []
    for key, value in resource_raw.items():
        limit = int(value)
        if limit < 1:
            raise ValueError(f"execution.resource_groups.{key} must be >= 1")
        resource_groups.append((str(key), limit))
    if not any(key == "default" for key, _ in resource_groups):
        resource_groups.append(("default", controller.max_parallel_tasks))

    nodes = _parse_nodes(raw.get("nodes"))
    execution = ExecutionConfig(
        backend=backend,
        poll_seconds=max(0.1, float(e.get("poll_seconds", 0.5))),
        max_log_tail_bytes=max(10_000, int(e.get("max_log_tail_bytes", 200_000))),
        resource_groups=tuple(resource_groups),
        nodes=nodes,
        remote_poll_seconds=max(0.25, float(e.get("remote_poll_seconds", 2.0))),
        remote_lost_grace_seconds=max(5, int(e.get("remote_lost_grace_seconds", 120))),
        remote_request_timeout_seconds=max(2, int(e.get("remote_request_timeout_seconds", 15))),
        max_bundle_bytes=max(1_048_576, int(e.get("max_bundle_bytes", 64 * 1024 * 1024))),
        max_sync_bytes=max(1_048_576, int(e.get("max_sync_bytes", 64 * 1024 * 1024))),
    )

    profiles: list[RuntimeProfile] = [RuntimeProfile(name="default")]
    profiles_raw = raw.get("profiles", {})
    if profiles_raw:
        if not isinstance(profiles_raw, dict):
            raise ValueError("profiles must be a TOML table")
        profiles = []
        for name, item in profiles_raw.items():
            if not isinstance(item, dict):
                raise ValueError(f"profiles.{name} must be a TOML table")
            placement = str(item.get("placement", "local")).strip().lower()
            if placement not in {"local", "auto", "remote"}:
                raise ValueError(f"profiles.{name}.placement must be local, auto or remote")
            raw_paths = _as_tuple(
                item.get("path_prepend", []),
                name=f"profiles.{name}.path_prepend",
            )
            if placement == "local":
                path_prepend = tuple(
                    str(
                        (
                            Path(value).expanduser()
                            if Path(value).expanduser().is_absolute()
                            else path.parent / Path(value).expanduser()
                        ).resolve()
                    )
                    for value in raw_paths
                )
            else:
                # Remote/auto paths must retain target-node syntax; resolving a
                # Windows path on the Linux controller would corrupt it.
                path_prepend = raw_paths
            env_raw = item.get("environment", {})
            if not isinstance(env_raw, dict):
                raise ValueError(f"profiles.{name}.environment must be a TOML table")
            env_file = item.get("env_file")
            if env_file and placement != "local":
                raise ValueError(
                    f"profiles.{name}.env_file is local-only; put remote secrets/environment on the node agent"
                )
            node_os = tuple(value.lower() for value in _as_tuple(
                item.get("node_os", []), name=f"profiles.{name}.node_os"
            ))
            node_capabilities = _as_tuple(
                item.get("node_capabilities", []),
                name=f"profiles.{name}.node_capabilities",
            )
            locality_nodes = _as_tuple(
                item.get("locality_nodes", []),
                name=f"profiles.{name}.locality_nodes",
            )
            prefer_node = str(item.get("prefer_node", "")).strip() or None
            if prefer_node and not NODE_ID_RE.match(prefer_node):
                raise ValueError(f"profiles.{name}.prefer_node is unsafe")
            profiles.append(
                RuntimeProfile(
                    name=str(name),
                    path_prepend=path_prepend,
                    environment=tuple((str(k), str(v)) for k, v in env_raw.items()),
                    env_file=(
                        (
                            Path(str(env_file)).expanduser()
                            if Path(str(env_file)).expanduser().is_absolute()
                            else path.parent / Path(str(env_file)).expanduser()
                        ).resolve()
                        if env_file
                        else None
                    ),
                    placement=placement,
                    node_os=node_os,
                    node_capabilities=node_capabilities,
                    min_cpu_cores=max(1, int(item.get("min_cpu_cores", 1))),
                    min_ram_mb=max(0, int(item.get("min_ram_mb", 0))),
                    requires_gpu=bool(item.get("requires_gpu", False)),
                    min_vram_mb=max(0, int(item.get("min_vram_mb", 0))),
                    gpu_slots=max(0, int(item.get("gpu_slots", 1 if item.get("requires_gpu", False) else 0))),
                    prefer_node=prefer_node,
                    locality_nodes=locality_nodes,
                    strict_locality=bool(item.get("strict_locality", False)),
                    sync_back=bool(item.get("sync_back", True)),
                )
            )
        if not any(profile.name == "default" for profile in profiles):
            profiles.append(RuntimeProfile(name="default"))

    node_ids = {node.id for node in nodes}
    for profile in profiles:
        if profile.prefer_node and profile.prefer_node not in node_ids:
            raise ValueError(
                f"profiles.{profile.name}.prefer_node references unknown node {profile.prefer_node!r}"
            )
        unknown_locality = sorted(set(profile.locality_nodes) - node_ids)
        if unknown_locality:
            raise ValueError(
                f"profiles.{profile.name}.locality_nodes references unknown nodes: {', '.join(unknown_locality)}"
            )

    repos: list[RepoConfig] = []
    seen: set[str] = set()
    for item in raw.get("repos", []):
        rid = str(item["id"]).strip()
        if not REPO_ID_RE.match(rid) or rid in seen:
            raise ValueError(f"duplicate or unsafe repo id: {rid!r}")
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
    return Config(
        controller=controller,
        agent=agent,
        execution=execution,
        profiles=tuple(profiles),
        repos=tuple(repos),
    )


def default_config_path() -> Path:
    return Path(os.environ.get("SALAMANDA_CONFIG", "config.toml")).expanduser()
