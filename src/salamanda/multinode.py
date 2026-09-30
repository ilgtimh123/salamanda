from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import base64
import hmac
import json
import os
import platform
import shutil
import subprocess
import tarfile
import threading
import time
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest

from .config import ExecutionConfig, NodeConfig, RuntimeProfile
from .task import StepSpec


PLACEMENT_SCHEMA = 1
PROTOCOL_SCHEMA = 1


class NoCompatibleNode(RuntimeError):
    pass


class RemoteProtocolError(RuntimeError):
    pass


class RemoteCapacityError(RemoteProtocolError):
    pass


@dataclass(frozen=True)
class NodeHealth:
    node_id: str
    mode: str
    online: bool
    os: str
    capabilities: tuple[str, ...]
    cpu_cores: int
    available_cpu_cores: int
    ram_mb: int
    available_ram_mb: int
    gpu: bool
    vram_mb: int
    available_vram_mb: int
    gpu_slots: int
    available_gpu_slots: int
    active_jobs: int = 0
    observed_at: float = 0.0
    detail: str | None = None


@dataclass(frozen=True)
class NodeSelection:
    node: NodeConfig
    health: NodeHealth
    score: float


def _normal_os(value: str | None = None) -> str:
    raw = (value or platform.system()).strip().lower()
    if raw.startswith("win"):
        return "windows"
    if raw.startswith("linux"):
        return "linux"
    if raw.startswith("darwin") or raw.startswith("mac"):
        return "macos"
    return raw or "unknown"


def _memory_info_mb() -> tuple[int, int]:
    """Return total and currently available physical RAM without psutil."""
    if os.name == "nt":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return (
                    int(status.ullTotalPhys // (1024 * 1024)),
                    int(status.ullAvailPhys // (1024 * 1024)),
                )
        except Exception:
            pass
    try:
        info: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, value = line.split(":", 1)
            info[key] = int(value.strip().split()[0]) // 1024
        return int(info.get("MemTotal", 0)), int(info.get("MemAvailable", 0))
    except Exception:
        pass
    try:
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        pages = int(os.sysconf("SC_PHYS_PAGES"))
        total = page_size * pages // (1024 * 1024)
        return total, total
    except Exception:
        return 0, 0


def _nvidia_memory_mb() -> tuple[bool, int, int]:
    """Return NVIDIA presence, total VRAM and free VRAM."""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return False, 0, 0
        totals = 0
        frees = 0
        rows = 0
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            total, free = [int(part.strip()) for part in line.split(",", 1)]
            totals += total
            frees += free
            rows += 1
        return rows > 0, totals, frees
    except Exception:
        return False, 0, 0


def detect_local_health(node: NodeConfig, reservations: dict[str, dict[str, int]] | None = None) -> NodeHealth:
    total_ram, free_ram = _memory_info_mb()
    gpu_detected, total_vram, free_vram = _nvidia_memory_mb()
    cpu_total = node.cpu_cores or (os.cpu_count() or 1)
    ram_total = node.ram_mb or total_ram
    ram_available = max(0, min(ram_total, free_ram or ram_total) - node.reserve_ram_mb)
    gpu = bool(node.gpu or gpu_detected)
    vram_total = node.vram_mb or total_vram
    vram_available = min(vram_total, free_vram or vram_total) if gpu else 0
    gpu_slots = node.gpu_slots if node.gpu_slots > 0 else (1 if gpu else 0)

    reservations = reservations or {}
    cpu_reserved = sum(int(item.get("cpu", 0)) for item in reservations.values())
    ram_reserved = sum(int(item.get("ram", 0)) for item in reservations.values())
    vram_reserved = sum(int(item.get("vram", 0)) for item in reservations.values())
    gpu_slots_reserved = sum(int(item.get("gpu_slots", 0)) for item in reservations.values())

    return NodeHealth(
        node_id=node.id,
        mode=node.mode,
        online=True,
        os=_normal_os(node.os),
        capabilities=tuple(sorted(set(node.capabilities))),
        cpu_cores=cpu_total,
        available_cpu_cores=max(0, cpu_total - cpu_reserved),
        ram_mb=ram_total,
        available_ram_mb=max(0, ram_available - ram_reserved),
        gpu=gpu,
        vram_mb=vram_total,
        available_vram_mb=max(0, vram_available - vram_reserved),
        gpu_slots=gpu_slots,
        available_gpu_slots=max(0, gpu_slots - gpu_slots_reserved),
        active_jobs=len(reservations),
        observed_at=time.time(),
    )


def _token(node: NodeConfig) -> str:
    if not node.token_env:
        return ""
    value = os.environ.get(node.token_env, "")
    if not value:
        raise RemoteProtocolError(
            f"node {node.id} token environment variable {node.token_env!r} is not set"
        )
    return value


def http_json(
    node: NodeConfig,
    method: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout: int = 15,
) -> tuple[int, dict[str, Any]]:
    if not node.endpoint:
        raise RemoteProtocolError(f"node {node.id} has no endpoint")
    body = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    token = _token(node)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urlrequest.Request(
        node.endpoint.rstrip("/") + path,
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with urlrequest.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(parsed, dict):
                raise RemoteProtocolError(f"node {node.id} returned non-object JSON")
            return int(response.status), parsed
    except urlerror.HTTPError as exc:
        raw = exc.read()
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            parsed = {"error": raw.decode("utf-8", errors="replace")[-4000:]}
        if exc.code == 409:
            raise RemoteCapacityError(str(parsed.get("error") or "remote capacity unavailable"))
        raise RemoteProtocolError(
            f"node {node.id} HTTP {exc.code}: {parsed.get('error') or parsed}"
        ) from exc
    except (urlerror.URLError, TimeoutError, OSError) as exc:
        raise RemoteProtocolError(f"node {node.id} unavailable: {exc}") from exc


class NodeScheduler:
    """Capability and resource-aware placement shared by all task threads."""

    _lock = threading.RLock()
    _reservations: dict[str, dict[str, dict[str, int]]] = {}

    def __init__(self, config: ExecutionConfig):
        self.config = config

    @classmethod
    def _node_reservations(cls, node_id: str) -> dict[str, dict[str, int]]:
        with cls._lock:
            return dict(cls._reservations.get(node_id, {}))

    @classmethod
    def reserve(cls, node_id: str, job_id: str, profile: RuntimeProfile) -> None:
        with cls._lock:
            cls._reservations.setdefault(node_id, {})[job_id] = {
                "cpu": max(1, profile.min_cpu_cores),
                "ram": max(0, profile.min_ram_mb),
                "vram": max(0, profile.min_vram_mb),
                "gpu_slots": max(0, profile.gpu_slots),
            }

    @classmethod
    def release(cls, node_id: str, job_id: str) -> None:
        with cls._lock:
            jobs = cls._reservations.get(node_id)
            if jobs is None:
                return
            jobs.pop(job_id, None)
            if not jobs:
                cls._reservations.pop(node_id, None)

    def health(self, node: NodeConfig) -> NodeHealth:
        if node.mode == "local":
            return detect_local_health(node, self._node_reservations(node.id))
        try:
            _, payload = http_json(
                node,
                "GET",
                "/v1/health",
                timeout=self.config.remote_request_timeout_seconds,
            )
            return NodeHealth(
                node_id=node.id,
                mode=node.mode,
                online=bool(payload.get("online", True)),
                os=_normal_os(str(payload.get("os") or node.os or "")),
                capabilities=tuple(str(x) for x in payload.get("capabilities", node.capabilities)),
                cpu_cores=int(payload.get("cpu_cores", node.cpu_cores or 0)),
                available_cpu_cores=int(payload.get("available_cpu_cores", 0)),
                ram_mb=int(payload.get("ram_mb", node.ram_mb or 0)),
                available_ram_mb=int(payload.get("available_ram_mb", 0)),
                gpu=bool(payload.get("gpu", node.gpu)),
                vram_mb=int(payload.get("vram_mb", node.vram_mb or 0)),
                available_vram_mb=int(payload.get("available_vram_mb", 0)),
                gpu_slots=int(payload.get("gpu_slots", node.gpu_slots)),
                available_gpu_slots=int(payload.get("available_gpu_slots", 0)),
                active_jobs=int(payload.get("active_jobs", 0)),
                observed_at=time.time(),
                detail=None,
            )
        except Exception as exc:
            return NodeHealth(
                node_id=node.id,
                mode=node.mode,
                online=False,
                os=_normal_os(node.os),
                capabilities=node.capabilities,
                cpu_cores=node.cpu_cores,
                available_cpu_cores=0,
                ram_mb=node.ram_mb,
                available_ram_mb=0,
                gpu=node.gpu,
                vram_mb=node.vram_mb,
                available_vram_mb=0,
                gpu_slots=node.gpu_slots,
                available_gpu_slots=0,
                observed_at=time.time(),
                detail=str(exc),
            )

    @staticmethod
    def _compatible(profile: RuntimeProfile, health: NodeHealth) -> bool:
        if not health.online:
            return False
        if profile.placement == "remote" and health.mode == "local":
            return False
        if profile.node_os and health.os not in set(profile.node_os):
            return False
        if not set(profile.node_capabilities) <= set(health.capabilities):
            return False
        if health.available_cpu_cores < max(1, profile.min_cpu_cores):
            return False
        if health.available_ram_mb < profile.min_ram_mb:
            return False
        if profile.requires_gpu and not health.gpu:
            return False
        if health.available_vram_mb < profile.min_vram_mb:
            return False
        if health.available_gpu_slots < profile.gpu_slots:
            return False
        if profile.strict_locality and profile.locality_nodes and health.node_id not in profile.locality_nodes:
            return False
        return True

    @staticmethod
    def _score(node: NodeConfig, profile: RuntimeProfile, health: NodeHealth) -> float:
        score = float(node.priority) * 1000.0
        if profile.prefer_node == node.id:
            score += 1_000_000.0
        if node.id in profile.locality_nodes:
            score += 100_000.0
        if health.mode == "local":
            score += 500.0
        score += min(health.available_cpu_cores, 128) * 10.0
        score += min(health.available_ram_mb, 262_144) / 1024.0
        score += min(health.available_vram_mb, 98_304) / 256.0
        score -= health.active_jobs * 100.0
        return score

    def ranked(self, profile: RuntimeProfile, excluded: set[str] | None = None) -> list[NodeSelection]:
        if profile.placement == "local":
            return []
        excluded = excluded or set()
        candidates: list[NodeSelection] = []
        for node in self.config.nodes:
            if not node.enabled or node.id in excluded:
                continue
            health = self.health(node)
            if not self._compatible(profile, health):
                continue
            candidates.append(
                NodeSelection(node=node, health=health, score=self._score(node, profile, health))
            )
        candidates.sort(key=lambda item: (-item.score, item.node.id))
        return candidates


def _safe_relative(value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise RemoteProtocolError(f"unsafe remote relative path: {value!r}")
    return path


def _iter_bundle_files(worktree: Path):
    root = worktree.resolve()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if not rel.parts:
            continue
        if rel.parts[0] == ".git" or ".git" in rel.parts:
            continue
        if path.is_symlink():
            raise RemoteProtocolError(
                f"remote bundle refuses symlink {rel}; use local placement or a shared artifact locator"
            )
        if path.is_file():
            yield path, rel


def build_worktree_bundle(worktree: Path, max_bytes: int) -> str:
    """Build a bounded, git-metadata-free code/worktree snapshot."""
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=6) as archive:
        for path, rel in _iter_bundle_files(worktree):
            archive.add(path, arcname=rel.as_posix(), recursive=False)
            if buffer.tell() > max_bytes:
                raise RemoteProtocolError(
                    f"remote worktree bundle exceeds max_bundle_bytes={max_bytes}; keep large media node-local"
                )
    payload = buffer.getvalue()
    if len(payload) > max_bytes:
        raise RemoteProtocolError(
            f"remote worktree bundle exceeds max_bundle_bytes={max_bytes}; keep large media node-local"
        )
    return base64.b64encode(payload).decode("ascii")


def apply_remote_delta(worktree: Path, delta: dict[str, Any], max_bytes: int) -> None:
    changed = delta.get("changed", [])
    deleted = delta.get("deleted", [])
    if not isinstance(changed, list) or not isinstance(deleted, list):
        raise RemoteProtocolError("remote delta shape is invalid")
    total = 0
    root = worktree.resolve()
    for item in changed:
        if not isinstance(item, dict):
            raise RemoteProtocolError("remote changed-file entry is invalid")
        rel = _safe_relative(str(item.get("path", "")))
        try:
            data = base64.b64decode(str(item.get("content_b64", "")), validate=True)
        except Exception as exc:
            raise RemoteProtocolError(f"invalid remote file payload for {rel}") from exc
        total += len(data)
        if total > max_bytes:
            raise RemoteProtocolError("remote sync delta exceeds configured max_sync_bytes")
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            raise RemoteProtocolError(f"remote delta escapes worktree: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".salamanda-tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        mode = int(item.get("mode", 0o644)) & 0o777
        try:
            target.chmod(mode)
        except OSError:
            pass
    for value in deleted:
        rel = _safe_relative(str(value))
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            raise RemoteProtocolError(f"remote deletion escapes worktree: {rel}")
        if target.is_file() or target.is_symlink():
            target.unlink(missing_ok=True)
    # Remove now-empty directories without crossing the worktree root.
    for path in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
        if path == root or ".git" in path.relative_to(root).parts:
            continue
        try:
            path.rmdir()
        except OSError:
            pass


class MultiNodeExecutor:
    """Selects local or remote execution per RuntimeProfile.

    Placement is durably pinned in the attempt directory before remote submit.
    The remote job id is deterministic, so an uncertain acknowledgement is
    reconciled against the same node rather than blindly re-executed elsewhere.
    """

    supports_reattach = True

    def __init__(self, config: ExecutionConfig):
        self.config = config
        self.scheduler = NodeScheduler(config)
        if config.backend == "systemd-user":
            from .executor import SystemdUserExecutor

            self.local = SystemdUserExecutor(config)
        else:
            from .executor import DirectExecutor

            self.local = DirectExecutor(max_output_bytes=config.max_log_tail_bytes)

    @staticmethod
    def make_unit_name(repo_id: str, task_id: str, step_id: str, attempt: int) -> str:
        raw = f"{repo_id}-{task_id}-{step_id}-a{attempt}"
        digest = sha256(raw.encode("utf-8")).hexdigest()[:16]
        safe = "".join(ch if ch.isalnum() else "-" for ch in raw).strip("-")[:120]
        return f"salamanda-mn-{safe}-{digest}.service"

    @staticmethod
    def _placement_path(log_path: Path) -> Path:
        return log_path.parent / "node-placement.json"

    @staticmethod
    def _load_placement(path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if int(payload.get("schema", 0)) != PLACEMENT_SCHEMA:
                return None
            return payload
        except Exception:
            return None

    @staticmethod
    def _write_placement(path: Path, node: NodeConfig, job_id: str) -> dict[str, Any]:
        payload = {
            "schema": PLACEMENT_SCHEMA,
            "node_id": node.id,
            "mode": node.mode,
            "job_id": job_id,
            "prepared_at": time.time(),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return payload

    def cleanup(self, unit_name: str | None) -> None:
        if not unit_name:
            return
        try:
            self.local.cleanup(unit_name)
        except Exception:
            pass
        for node in self.config.nodes:
            if node.enabled and node.mode == "remote-http":
                try:
                    http_json(
                        node,
                        "DELETE",
                        f"/v1/jobs/{unit_name}",
                        timeout=self.config.remote_request_timeout_seconds,
                    )
                except Exception:
                    pass

    def _node_by_id(self, node_id: str) -> NodeConfig:
        return self.config.node(node_id)

    def _wait_for_candidate(
        self,
        profile: RuntimeProfile,
        deadline: float,
        excluded: set[str],
    ) -> NodeSelection:
        while True:
            ranked = self.scheduler.ranked(profile, excluded)
            if ranked:
                return ranked[0]
            if time.time() >= deadline:
                raise NoCompatibleNode(
                    f"no compatible online Salamanda node for profile {profile.name!r}: "
                    f"placement={profile.placement} os={list(profile.node_os)} "
                    f"capabilities={list(profile.node_capabilities)} gpu={profile.requires_gpu} "
                    f"ram_mb={profile.min_ram_mb} vram_mb={profile.min_vram_mb}"
                )
            time.sleep(self.config.remote_poll_seconds)

    def _remote_request(
        self,
        *,
        node: NodeConfig,
        unit_name: str,
        worktree: Path,
        step: StepSpec,
        timeout_seconds: int,
        env_extra: dict[str, str],
        profile: RuntimeProfile,
    ) -> dict[str, Any]:
        bundle = build_worktree_bundle(worktree, self.config.max_bundle_bytes)
        payload = {
            "schema": PROTOCOL_SCHEMA,
            "job_id": unit_name,
            "argv": list(step.argv),
            "cwd": step.cwd,
            "timeout_seconds": timeout_seconds,
            "environment": {**dict(profile.environment), **env_extra},
            "path_prepend": list(profile.path_prepend),
            "resources": {
                "cpu_cores": max(1, profile.min_cpu_cores),
                "ram_mb": max(0, profile.min_ram_mb),
                "gpu": bool(profile.requires_gpu),
                "vram_mb": max(0, profile.min_vram_mb),
                "gpu_slots": max(0, profile.gpu_slots),
            },
            "sync_back": bool(profile.sync_back),
            "max_sync_bytes": self.config.max_sync_bytes,
            "bundle_b64": bundle,
        }
        if step.health is not None:
            payload["health"] = {"path": step.health.path}
        _, response = http_json(
            node,
            "POST",
            "/v1/jobs",
            payload=payload,
            timeout=max(self.config.remote_request_timeout_seconds, 30),
        )
        return response

    @staticmethod
    def _mirror_remote_health(log_path: Path, payload: dict[str, Any]) -> None:
        remote_health = payload.get("remote_health")
        if not isinstance(remote_health, dict) or remote_health.get("status") != "ok":
            return
        raw_path = remote_health.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return
        relative = Path(raw_path)
        if relative.is_absolute() or ".." in relative.parts:
            return
        root = (log_path.parent / "remote-health-worktree").resolve()
        target = (root / relative).resolve()
        if target != root and root not in target.parents:
            return
        payload_value = remote_health.get("payload")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(
            json.dumps(payload_value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, target)
        mtime = remote_health.get("mtime")
        if isinstance(mtime, (int, float)):
            os.utime(target, (float(mtime), float(mtime)))

    def _poll_remote(
        self,
        *,
        node: NodeConfig,
        unit_name: str,
        worktree: Path,
        log_path: Path,
        started_at: float,
    ):
        from .executor import ExecutionLost, ExecutionResult

        lost_since: float | None = None
        while True:
            try:
                _, payload = http_json(
                    node,
                    "GET",
                    f"/v1/jobs/{unit_name}",
                    timeout=self.config.remote_request_timeout_seconds,
                )
                lost_since = None
            except RemoteProtocolError as exc:
                if lost_since is None:
                    lost_since = time.time()
                if time.time() - lost_since >= self.config.remote_lost_grace_seconds:
                    raise ExecutionLost(
                        f"remote node {node.id} unreachable for "
                        f"{self.config.remote_lost_grace_seconds}s while job {unit_name} may still be running: {exc}"
                    ) from exc
                time.sleep(self.config.remote_poll_seconds)
                continue

            status = str(payload.get("status", "unknown"))
            self._mirror_remote_health(log_path, payload)
            if status in {"accepted", "running", "starting"}:
                time.sleep(self.config.remote_poll_seconds)
                continue
            if status == "lost":
                raise ExecutionLost(
                    f"remote node {node.id} lost durable execution handle for {unit_name}"
                )
            if status != "completed":
                raise RemoteProtocolError(
                    f"remote node {node.id} returned unexpected job status {status!r}"
                )

            output = str(payload.get("output_tail", ""))
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(output, encoding="utf-8")
            sync_error = payload.get("sync_error")
            if sync_error:
                raise RemoteProtocolError(
                    f"remote job completed but worktree sync is unsafe/incomplete: {sync_error}"
                )
            delta = payload.get("delta")
            if delta is not None:
                if not isinstance(delta, dict):
                    raise RemoteProtocolError("remote job delta is not an object")
                apply_remote_delta(worktree, delta, self.config.max_sync_bytes)
            return ExecutionResult(
                returncode=int(payload.get("returncode", 1)),
                timed_out=bool(payload.get("timed_out", False)),
                started_at=float(payload.get("started_at", started_at)),
                finished_at=float(payload.get("finished_at", time.time())),
                log_path=log_path,
                output_tail=output,
                unit_name=unit_name,
                result=str(payload.get("result", "remote")),
            )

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
    ):
        if not unit_name:
            raise ValueError("multi-node executor requires a durable unit/job name")

        if profile.placement == "local" or not self.config.nodes:
            return self.local.run_or_resume(
                worktree=worktree,
                step=step,
                timeout_seconds=timeout_seconds,
                log_path=log_path,
                env_extra=env_extra,
                profile=profile,
                unit_name=unit_name,
                resume=resume,
            )

        placement_path = self._placement_path(log_path)
        placement = self._load_placement(placement_path)
        deadline = time.time() + max(timeout_seconds, self.config.remote_lost_grace_seconds)
        excluded: set[str] = set()

        while placement is None:
            selection = self._wait_for_candidate(profile, deadline, excluded)
            node = selection.node
            placement = self._write_placement(placement_path, node, unit_name)
            self.scheduler.reserve(node.id, unit_name, profile)
            if node.mode == "local":
                break
            try:
                self._remote_request(
                    node=node,
                    unit_name=unit_name,
                    worktree=worktree,
                    step=step,
                    timeout_seconds=timeout_seconds,
                    env_extra=env_extra,
                    profile=profile,
                )
            except RemoteCapacityError:
                self.scheduler.release(node.id, unit_name)
                excluded.add(node.id)
                placement_path.unlink(missing_ok=True)
                placement = None
                continue
            except RemoteProtocolError:
                # An HTTP/network failure after POST is an uncertain submit.
                # Keep the prepared placement and reconcile the deterministic
                # job id on the same node instead of trying another node.
                pass

        node = self._node_by_id(str(placement["node_id"]))
        self.scheduler.reserve(node.id, unit_name, profile)
        try:
            if node.mode == "local":
                return self.local.run_or_resume(
                    worktree=worktree,
                    step=step,
                    timeout_seconds=timeout_seconds,
                    log_path=log_path,
                    env_extra=env_extra,
                    profile=profile,
                    unit_name=unit_name,
                    resume=resume,
                )

            # On recovery, or after an uncertain POST acknowledgement, submit
            # idempotently once more. The node returns the existing job/result.
            if resume:
                try:
                    self._remote_request(
                        node=node,
                        unit_name=unit_name,
                        worktree=worktree,
                        step=step,
                        timeout_seconds=timeout_seconds,
                        env_extra=env_extra,
                        profile=profile,
                    )
                except RemoteCapacityError:
                    # A capacity response for an already prepared job is not
                    # permission to move a possibly-running operation elsewhere.
                    pass
                except RemoteProtocolError:
                    pass
            return self._poll_remote(
                node=node,
                unit_name=unit_name,
                worktree=worktree,
                log_path=log_path,
                started_at=time.time(),
            )
        finally:
            self.scheduler.release(node.id, unit_name)


def profile_preflight_deferred(profile: RuntimeProfile) -> bool:
    return profile.placement != "local"
