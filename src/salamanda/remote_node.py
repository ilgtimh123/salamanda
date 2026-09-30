from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
import base64
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from typing import Any
from urllib.parse import urlparse

from .config import Config, NodeConfig
from .multinode import PROTOCOL_SCHEMA, detect_local_health


JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,220}$")


def _runner_source() -> Path:
    runner = Path(__file__).with_name("remote_job_runner.py").resolve()
    if not runner.is_file():
        raise RuntimeError(f"remote job runner source is missing: {runner}")
    return runner


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            process_query_limited_information = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(
                process_query_limited_information,
                False,
                int(pid),
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == still_active
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _path_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _safe_extract_bundle(bundle_b64: str, destination: Path, max_bytes: int) -> None:
    try:
        raw = base64.b64decode(bundle_b64, validate=True)
    except Exception as exc:
        raise ValueError("bundle_b64 is not valid base64") from exc
    if len(raw) > max_bytes:
        raise ValueError(f"remote bundle exceeds max_bundle_bytes={max_bytes}")
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with tarfile.open(fileobj=BytesIO(raw), mode="r:gz") as archive:
        members = archive.getmembers()
        total = 0
        for member in members:
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError(f"remote bundle contains unsupported special entry: {member.name}")
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts or not rel.parts:
                raise ValueError(f"remote bundle contains unsafe path: {member.name!r}")
            target = (root / rel).resolve()
            if target != root and root not in target.parents:
                raise ValueError(f"remote bundle path escapes workspace: {member.name!r}")
            if member.isfile():
                total += max(0, int(member.size))
                if total > max_bytes * 8:
                    raise ValueError("remote bundle expands beyond the safety limit")
        for member in members:
            rel = Path(member.name)
            target = (root / rel).resolve()
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                raise ValueError(f"unable to extract remote bundle member {member.name!r}")
            with target.open("wb") as output:
                shutil.copyfileobj(source, output)
            try:
                target.chmod(member.mode & 0o777)
            except OSError:
                pass


class NodeAgentState:
    _SALAMANDA_EXACT_RUNNER_LAUNCH = True

    def __init__(self, cfg: Config, node: NodeConfig):
        self.cfg = cfg
        self.node = node
        raw_root = node.work_root or "~/.local/share/salamanda-node"
        self.root = Path(raw_root).expanduser().resolve()
        self.jobs_root = self.root / "jobs"
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        if not node.token_env:
            raise ValueError(f"node {node.id} requires token_env for node-agent mode")
        self.token = os.environ.get(node.token_env, "")
        if not self.token:
            raise ValueError(
                f"node {node.id} token environment variable {node.token_env!r} is not set"
            )

    def job_dir(self, job_id: str) -> Path:
        if not JOB_ID_RE.match(job_id):
            raise ValueError(f"unsafe remote job id: {job_id!r}")
        return self.jobs_root / job_id

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else None
        except Exception:
            return None

    @staticmethod
    def _remote_health(root: Path, request: dict[str, Any]) -> dict[str, Any] | None:
        health = request.get("health")
        if not isinstance(health, dict):
            return None
        raw_path = health.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return None
        relative = Path(raw_path)
        if relative.is_absolute() or ".." in relative.parts:
            return {
                "path": raw_path,
                "status": "invalid_path",
                "error": "health path is unsafe",
            }
        workspace = (root / "workspace").resolve()
        path = (workspace / relative).resolve()
        if path != workspace and workspace not in path.parents:
            return {
                "path": raw_path,
                "status": "invalid_path",
                "error": "health path escapes workspace",
            }
        if not path.is_file():
            return {"path": raw_path, "status": "missing"}
        stat = path.stat()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {
                "path": raw_path,
                "status": "unreadable",
                "mtime": stat.st_mtime,
                "error_class": type(exc).__name__,
                "error": str(exc),
            }
        return {
            "path": raw_path,
            "status": "ok",
            "mtime": stat.st_mtime,
            "payload": payload,
        }

    def _attach_remote_health(
        self,
        payload: dict[str, Any],
        root: Path,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        remote_health = self._remote_health(root, request)
        if remote_health is not None:
            payload["remote_health"] = remote_health
        return payload

    def job_status(self, job_id: str) -> dict[str, Any] | None:
        root = self.job_dir(job_id)
        request = self._read_json(root / "request.json")
        result = self._read_json(root / "result.json")
        if result is not None:
            result = dict(result)
            result["status"] = "completed"
            result.setdefault("job_id", job_id)
            result.setdefault("node_id", self.node.id)
            return self._attach_remote_health(result, root, request or {})
        if request is None:
            return None
        launch = self._read_json(root / "launch.json") or {}
        process = self._read_json(root / "process.json") or {}
        pid = int(process.get("pid") or launch.get("pid") or 0)
        if _pid_alive(pid):
            return self._attach_remote_health({
                "schema": 1,
                "status": "running",
                "job_id": job_id,
                "node_id": self.node.id,
                "pid": pid,
            }, root, request)
        launched_at = float(launch.get("launched_at") or request.get("accepted_at") or 0)
        if launched_at and time.time() - launched_at < 15:
            return self._attach_remote_health({
                "schema": 1,
                "status": "starting",
                "job_id": job_id,
                "node_id": self.node.id,
                "pid": pid or None,
            }, root, request)
        timeout_seconds = max(1, int(request.get("timeout_seconds") or 3600))
        latest_activity = max(
            launched_at,
            float(request.get("accepted_at") or 0),
            _path_mtime(root / "process.json"),
            _path_mtime(root / "stdout.log"),
        )
        wait_until = launched_at + timeout_seconds + 30
        if time.time() < wait_until:
            return self._attach_remote_health({
                "schema": 1,
                "status": "running",
                "job_id": job_id,
                "node_id": self.node.id,
                "pid": pid or None,
                "detail": "waiting for remote runner result",
                "last_activity_at": latest_activity or None,
            }, root, request)
        return self._attach_remote_health({
            "schema": 1,
            "status": "lost",
            "job_id": job_id,
            "node_id": self.node.id,
        }, root, request)

    def active_reservations(self) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {}
        for root in self.jobs_root.iterdir():
            if not root.is_dir():
                continue
            status = self.job_status(root.name)
            if not status or status.get("status") not in {"running", "starting"}:
                continue
            request = self._read_json(root / "request.json") or {}
            resources = request.get("resources") or {}
            if not isinstance(resources, dict):
                resources = {}
            result[root.name] = {
                "cpu": max(1, int(resources.get("cpu_cores", 1))),
                "ram": max(0, int(resources.get("ram_mb", 0))),
                "vram": max(0, int(resources.get("vram_mb", 0))),
                "gpu_slots": max(0, int(resources.get("gpu_slots", 0))),
            }
        return result

    def health(self) -> dict[str, Any]:
        health = detect_local_health(self.node, self.active_reservations())
        payload = {
            "schema": 1,
            "node_id": self.node.id,
            "online": True,
            "os": health.os,
            "capabilities": list(health.capabilities),
            "cpu_cores": health.cpu_cores,
            "available_cpu_cores": health.available_cpu_cores,
            "ram_mb": health.ram_mb,
            "available_ram_mb": health.available_ram_mb,
            "gpu": health.gpu,
            "vram_mb": health.vram_mb,
            "available_vram_mb": health.available_vram_mb,
            "gpu_slots": health.gpu_slots,
            "available_gpu_slots": health.available_gpu_slots,
            "active_jobs": health.active_jobs,
            "observed_at": time.time(),
        }
        return payload

    def _fits(self, resources: dict[str, Any]) -> bool:
        health = self.health()
        if int(resources.get("cpu_cores", 1)) > int(health["available_cpu_cores"]):
            return False
        if int(resources.get("ram_mb", 0)) > int(health["available_ram_mb"]):
            return False
        if bool(resources.get("gpu", False)) and not bool(health["gpu"]):
            return False
        if int(resources.get("vram_mb", 0)) > int(health["available_vram_mb"]):
            return False
        if int(resources.get("gpu_slots", 0)) > int(health["available_gpu_slots"]):
            return False
        return True

    def submit(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if int(payload.get("schema", 0)) != PROTOCOL_SCHEMA:
            return 400, {"error": "unsupported protocol schema"}
        job_id = str(payload.get("job_id", ""))
        if not JOB_ID_RE.match(job_id):
            return 400, {"error": "invalid job_id"}
        argv = payload.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(value, str) and value for value in argv):
            return 400, {"error": "argv must be a non-empty string array"}
        resources = payload.get("resources") or {}
        if not isinstance(resources, dict):
            return 400, {"error": "resources must be an object"}

        with self._lock:
            existing = self.job_status(job_id)
            if existing is not None:
                # Deterministic job ids make retries/recovery idempotent.
                return 200, existing
            if not self._fits(resources):
                return 409, {"error": "node capacity is currently insufficient"}

            root = self.job_dir(job_id)
            temp = root.with_name(root.name + ".prepare")
            shutil.rmtree(temp, ignore_errors=True)
            temp.mkdir(parents=True, exist_ok=False)
            workspace = temp / "workspace"
            try:
                _safe_extract_bundle(
                    str(payload.get("bundle_b64", "")),
                    workspace,
                    self.cfg.execution.max_bundle_bytes,
                )
                request_payload = dict(payload)
                request_payload.pop("bundle_b64", None)
                request_payload["node_id"] = self.node.id
                request_payload["accepted_at"] = time.time()
                request_payload["max_log_tail_bytes"] = self.cfg.execution.max_log_tail_bytes
                request_payload["runner_source"] = str(_runner_source())
                request_payload["runner_python"] = sys.executable
                (temp / "request.json").write_text(
                    json.dumps(request_payload, ensure_ascii=False), encoding="utf-8"
                )
                os.replace(temp, root)
            except Exception:
                shutil.rmtree(temp, ignore_errors=True)
                raise

            creationflags = 0
            start_new_session = os.name != "nt"
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                    subprocess, "CREATE_NO_WINDOW", 0
                )
            runner = _runner_source()
            proc = subprocess.Popen(
                [sys.executable, str(runner), str(root)],
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=start_new_session,
                creationflags=creationflags,
            )
            (root / "launch.json").write_text(
                json.dumps(
                    {
                        "pid": proc.pid,
                        "launched_at": time.time(),
                        "python": sys.executable,
                        "runner_source": str(runner),
                        "launch_mode": "exact-source-file",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            return 202, {
                "schema": 1,
                "status": "accepted",
                "job_id": job_id,
                "node_id": self.node.id,
                "pid": proc.pid,
            }

    def cleanup(self, job_id: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            root = self.job_dir(job_id)
            if not root.exists():
                return 200, {"status": "absent", "job_id": job_id}
            status = self.job_status(job_id)
            if status and status.get("status") in {"running", "starting"}:
                return 409, {"error": "job is still active", "job_id": job_id}
            shutil.rmtree(root, ignore_errors=False)
            return 200, {"status": "cleaned", "job_id": job_id}


class NodeAgentHandler(BaseHTTPRequestHandler):
    server_version = "SalamandaNode/1"

    @property
    def state(self) -> NodeAgentState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args) -> None:
        sys.stderr.write(
            "%s - - [%s] %s\n"
            % (self.address_string(), self.log_date_time_string(), format % args)
        )

    def _authorized(self) -> bool:
        expected = f"Bearer {self.state.token}"
        supplied = self.headers.get("Authorization", "")
        return hmac.compare_digest(supplied, expected)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        self._json(401, {"error": "unauthorized"})
        return False

    def _read_payload(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        max_wire = self.state.cfg.execution.max_bundle_bytes * 2 + 4 * 1024 * 1024
        if length < 1 or length > max_wire:
            raise ValueError("request body size is invalid")
        data = self.rfile.read(length)
        payload = json.loads(data.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object")
        return payload

    def do_GET(self) -> None:
        if not self._require_auth():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/v1/health":
            self._json(200, self.state.health())
            return
        prefix = "/v1/jobs/"
        if parsed.path.startswith(prefix):
            job_id = parsed.path[len(prefix) :]
            try:
                status = self.state.job_status(job_id)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            if status is None:
                self._json(404, {"error": "job not found"})
                return
            self._json(200, status)
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._require_auth():
            return
        parsed = urlparse(self.path)
        if parsed.path != "/v1/jobs":
            self._json(404, {"error": "not found"})
            return
        try:
            payload = self._read_payload()
            status, response = self.state.submit(payload)
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)})
            return
        except Exception as exc:
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        self._json(status, response)

    def do_DELETE(self) -> None:
        if not self._require_auth():
            return
        parsed = urlparse(self.path)
        prefix = "/v1/jobs/"
        if not parsed.path.startswith(prefix):
            self._json(404, {"error": "not found"})
            return
        job_id = parsed.path[len(prefix) :]
        try:
            status, response = self.state.cleanup(job_id)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except Exception as exc:
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        self._json(status, response)


class NodeAgentServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, state: NodeAgentState):
        super().__init__(address, NodeAgentHandler)
        self.state = state


def run_node_agent(
    cfg: Config,
    node_id: str,
    *,
    host: str | None = None,
    port: int | None = None,
) -> None:
    node = cfg.execution.node(node_id)
    if node.mode != "remote-http":
        raise ValueError(f"node {node_id!r} is not configured as remote-http")
    state = NodeAgentState(cfg, node)
    bind_host = host or node.listen_host
    bind_port = int(port or node.listen_port)
    server = NodeAgentServer((bind_host, bind_port), state)
    print(
        f"Salamanda node-agent {node.id} listening on {bind_host}:{bind_port} "
        f"work_root={state.root}",
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
