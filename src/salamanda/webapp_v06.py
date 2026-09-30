from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Mapping
import asyncio
import os
import threading
import time

from .config import Config
from .dashboard import _age
from .environment_audit import audit_repository_environment
from .managed_state import ManagedStateDB
from .repository_manager import ManagedRepo
from .repository_manager_v061 import RepositoryRegistry
from .state import StateDB
from .webapp import create_app as create_base_app


class _DynamicConfigProxy:
    """Expose live registry repositories to the existing v0.5 dashboard."""

    def __init__(self, base: Config, registry: RepositoryRegistry) -> None:
        self._base = base
        self._registry = registry

    @property
    def repos(self):
        return tuple(repo.to_repo_config() for repo in self._registry.effective().values())

    def __getattr__(self, name: str):
        return getattr(self._base, name)


class _RegistryFilteredState:
    """Keep removed repositories out of overview/task APIs without deleting history."""

    def __init__(self, inner: StateDB, registry: RepositoryRegistry) -> None:
        self._inner = inner
        self._registry = registry

    def snapshot(self) -> dict:
        raw = self._inner.snapshot()
        allowed = set(self._registry.effective())
        return {
            "repos": [row for row in raw.get("repos", []) if row.get("repo_id") in allowed],
            "tasks": [row for row in raw.get("tasks", []) if row.get("repo_id") in allowed],
            "steps": [row for row in raw.get("steps", []) if row.get("repo_id") in allowed],
            "controls": raw.get("controls", {}),
        }

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def _control_request_allowed(headers: Mapping[str, str]) -> bool:
    origin = headers.get("origin")
    host = headers.get("host")
    if origin:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        return parsed.scheme in {"http", "https"} and bool(host) and parsed.netloc == host
    return headers.get("x-salamanda-control") == "1"


def _find_mountpoint(path: Path) -> Path:
    current = path.resolve()
    while True:
        try:
            if current.is_mount():
                break
        except NotImplementedError:
            return Path(current.anchor or current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def _assert_workspace_mount(mountpoint: Path, expected_device: int) -> None:
    try:
        try:
            mounted = mountpoint.is_mount()
        except NotImplementedError:
            mounted = mountpoint == Path(mountpoint.anchor or mountpoint)
        if not mounted:
            raise RuntimeError(
                f"workspace mount disappeared: {mountpoint}; refusing dashboard state access"
            )
        current_device = mountpoint.stat().st_dev
    except OSError as exc:
        raise RuntimeError(
            f"workspace mount is unavailable: {mountpoint}; refusing dashboard state access"
        ) from exc
    if current_device != expected_device:
        raise RuntimeError(
            "workspace mount device changed: "
            f"{mountpoint} expected_dev={expected_device} current_dev={current_device}; "
            "refusing dashboard state access"
        )


def _repo_rows(cfg: Config, registry: RepositoryRegistry) -> list[dict[str, Any]]:
    state = StateDB(cfg.controller.workspace_root / "state.sqlite3")
    try:
        snapshot = state.snapshot()
    finally:
        state.close()

    tasks = snapshot.get("tasks", [])
    controls = snapshot.get("controls", {})
    repo_state = {row["repo_id"]: row for row in snapshot.get("repos", [])}
    rows: list[dict[str, Any]] = []
    managed_ids = set(registry._load_managed())
    for repo_id, repo in sorted(registry.effective().items()):
        repo_tasks = [row for row in tasks if row["repo_id"] == repo_id]
        status = repo_state.get(repo_id, {})
        suspended = str(controls.get(f"repo_suspended:{repo_id}", "0")) == "1"
        root = cfg.controller.workspace_root / "repos" / repo_id
        policy = registry.policy_status(root) if repo.enforce_policy and root.is_dir() else {
            "status": "not-enforced" if not repo.enforce_policy else "pending",
            "version": 1,
            "sha256": registry.policy_hash,
        }
        try:
            environment = audit_repository_environment(cfg, root, repo.task_glob)
        except Exception as exc:
            environment = {
                "status": "warning",
                "message": f"environment audit failed: {type(exc).__name__}: {exc}",
                "warnings": [
                    {
                        "type": "audit_error",
                        "name": "environment-audit",
                        "required": False,
                        "sources": [],
                        "message": f"environment audit failed: {type(exc).__name__}: {exc}",
                    }
                ],
                "warning_count": 1,
                "blocking_count": 0,
                "missing_profiles": [],
                "missing_variables": [],
            }
        rows.append(
            {
                "id": repo.id,
                "url": repo.url,
                "branch": repo.branch,
                "enabled": repo.enabled,
                "suspended": suspended,
                "poll_seconds": repo.poll_seconds,
                "task_glob": repo.task_glob,
                "enforce_policy": repo.enforce_policy,
                "install_policy": repo.install_policy,
                "source": "managed" if repo_id in managed_ids else "config",
                "running": sum(row["status"] in {"running", "publish_pending"} for row in repo_tasks),
                "queued": sum(row["status"] in {"pending", "retry"} for row in repo_tasks),
                "waiting_input": sum(row["status"] == "waiting_input" for row in repo_tasks),
                "attention": sum(row["status"] in {"needs_gpt", "failed", "spec_conflict"} for row in repo_tasks),
                "last_scan_at": status.get("last_scan_at"),
                "last_scan_human": _age(status.get("last_scan_at")),
                "last_error": status.get("last_error"),
                "policy": policy,
                "environment": environment,
            }
        )
    return rows


def _repo_busy_in_state(state: StateDB, repo_id: str) -> bool:
    return any(
        row.get("repo_id") == repo_id and row.get("status") in {"running", "publish_pending"}
        for row in state.snapshot().get("tasks", [])
    )


def _cancel_queued_repo_in_state(state: StateDB, repo_id: str) -> int:
    cancelled = 0
    for row in state.snapshot().get("tasks", []):
        if row.get("repo_id") != repo_id or row.get("status") not in {"pending", "retry"}:
            continue
        if state.cancel_queued_task(repo_id, str(row["task_id"])):
            cancelled += 1
    return cancelled


def _bool_field(payload: dict[str, Any], name: str, default: bool) -> bool:
    value = payload.get(name, default)
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a JSON boolean")
    return value


def create_app(cfg: Config):
    try:
        from fastapi import HTTPException, Request
        from fastapi.responses import HTMLResponse, JSONResponse
        from fastapi.templating import Jinja2Templates
    except ImportError as exc:
        raise RuntimeError("Dashboard dependencies are not installed. Run: pip install '.[dashboard]'") from exc

    workspace_mountpoint = _find_mountpoint(cfg.controller.workspace_root)
    workspace_mount_device = workspace_mountpoint.stat().st_dev
    registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)
    mutation_lock = threading.RLock()
    dynamic_cfg = _DynamicConfigProxy(cfg, registry)
    app = create_base_app(dynamic_cfg)
    # Base dashboard keeps a persistent StateDB. Wrap it so its overview/tasks
    # reflect the live registry while retaining historical rows on disk.
    app.state.dashboard.state = _RegistryFilteredState(app.state.dashboard.state, registry)
    app.state.workspace_mountpoint = workspace_mountpoint
    app.state.workspace_mount_device = workspace_mount_device
    app.version = "0.6.1"
    templates = Jinja2Templates(directory=str(Path(__file__).with_name("web") / "templates"))

    @app.middleware("http")
    async def workspace_mount_guard(request: Request, call_next):
        try:
            _assert_workspace_mount(
                app.state.workspace_mountpoint,
                app.state.workspace_mount_device,
            )
        except RuntimeError as exc:
            return JSONResponse(status_code=503, content={"detail": str(exc)})
        return await call_next(request)

    def require_control(request: Request) -> None:
        if not _control_request_allowed(request.headers):
            raise HTTPException(
                status_code=403,
                detail="repository mutation rejected: use the same dashboard origin or X-Salamanda-Control: 1",
            )

    def assert_mount() -> None:
        _assert_workspace_mount(
            app.state.workspace_mountpoint,
            app.state.workspace_mount_device,
        )

    def activate_blocking(payload: dict[str, Any]) -> dict[str, Any]:
        with mutation_lock:
            remote = registry.validate_remote(str(payload.get("url", "")), payload.get("branch"))
            repo_id = str(payload.get("id") or remote["id"]).strip()
            branch = str(payload.get("branch") or remote["branch"]).strip()
            enforce_policy = _bool_field(payload, "enforce_policy", True)
            install_policy = _bool_field(payload, "install_policy", True)
            poll_raw = payload.get("poll_seconds")
            poll_seconds = int(poll_raw) if poll_raw not in {None, ""} else None

            assert_mount()
            state = ManagedStateDB(cfg.controller.workspace_root / "state.sqlite3")
            previous_suspension = state.is_repo_suspended(repo_id)
            fail_closed = False
            state.set_repo_suspended(repo_id, True)
            try:
                if _repo_busy_in_state(state, repo_id):
                    raise HTTPException(
                        status_code=409,
                        detail="repository has running/publish_pending work; wait for it to finish before changing repository settings",
                    )

                candidate = registry.validate_candidate(
                    ManagedRepo(
                        id=repo_id,
                        url=remote["url"],
                        branch=branch,
                        enabled=True,
                        poll_seconds=poll_seconds,
                        task_glob=str(payload.get("task_glob") or ".agent/tasks/*.md"),
                        enforce_policy=enforce_policy,
                        install_policy=install_policy,
                        scan_requested_at=time.time(),
                        updated_at=time.time(),
                    )
                )
                policy_result = None
                if install_policy:
                    # A remote policy operation can have side effects even if a
                    # later network/local step raises. From this point onward,
                    # failure must leave the repo suspended until a clean retry.
                    fail_closed = True
                    policy_result = registry.install_policy_to_remote(candidate)
                assert_mount()
                fail_closed = True
                repo = registry.upsert(
                    repo_id=candidate.id,
                    url=candidate.url,
                    branch=candidate.branch,
                    enabled=True,
                    poll_seconds=candidate.poll_seconds,
                    task_glob=candidate.task_glob,
                    enforce_policy=candidate.enforce_policy,
                    install_policy=candidate.install_policy,
                )
                assert_mount()
                registry.request_scan(repo.id)
                assert_mount()
                state.set_repo_suspended(repo_id, False)
                return {
                    "ok": True,
                    "repository": repo.__dict__,
                    "policy": policy_result,
                }
            except Exception:
                if not fail_closed:
                    assert_mount()
                    state.set_repo_suspended(repo_id, previous_suspension)
                raise
            finally:
                state.close()

    @app.get("/repositories", response_class=HTMLResponse)
    def repositories_page(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="repositories.html",
            context={"request": request, "page": "repositories"},
        )

    @app.get("/api/repositories")
    def api_repositories():
        return {
            "generated_at": time.time(),
            "policy": {
                "rule": "GPT_MUST_READ_BEFORE_DOING",
                "version": 1,
                "sha256": registry.policy_hash,
            },
            "repositories": _repo_rows(cfg, registry),
        }

    @app.post("/api/repositories/validate")
    async def validate_repository(request: Request):
        require_control(request)
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object")
            remote = await asyncio.to_thread(
                registry.validate_remote,
                str(payload.get("url", "")),
                payload.get("branch"),
            )
            return {"ok": True, **remote}
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/repositories/activate")
    async def activate_repository(request: Request):
        require_control(request)
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object")
            return await asyncio.to_thread(activate_blocking, payload)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/repositories/{repo_id}/enable")
    def enable_repository(repo_id: str, request: Request):
        require_control(request)
        with mutation_lock:
            assert_mount()
            state = ManagedStateDB(cfg.controller.workspace_root / "state.sqlite3")
            previous_suspension = state.is_repo_suspended(repo_id)
            committed = False
            state.set_repo_suspended(repo_id, True)
            try:
                repo = registry.set_enabled(repo_id, True)
                committed = True
                assert_mount()
                registry.request_scan(repo_id)
                assert_mount()
                state.set_repo_suspended(repo_id, False)
                return {"ok": True, "repository": repo.__dict__}
            except KeyError as exc:
                if not committed:
                    assert_mount()
                    state.set_repo_suspended(repo_id, previous_suspension)
                raise HTTPException(status_code=404, detail="repository not found") from exc
            except ValueError as exc:
                if not committed:
                    assert_mount()
                    state.set_repo_suspended(repo_id, previous_suspension)
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except Exception:
                if not committed:
                    assert_mount()
                    state.set_repo_suspended(repo_id, previous_suspension)
                raise
            finally:
                state.close()

    @app.post("/api/repositories/{repo_id}/disable")
    def disable_repository(repo_id: str, request: Request):
        require_control(request)
        with mutation_lock:
            assert_mount()
            state = ManagedStateDB(cfg.controller.workspace_root / "state.sqlite3")
            previous_suspension = state.is_repo_suspended(repo_id)
            state.set_repo_suspended(repo_id, True)
            try:
                if _repo_busy_in_state(state, repo_id):
                    raise HTTPException(status_code=409, detail="wait for running/publish_pending work to finish before disabling")
                repo = registry.set_enabled(repo_id, False)
                return {"ok": True, "repository": repo.__dict__}
            except KeyError as exc:
                assert_mount()
                state.set_repo_suspended(repo_id, previous_suspension)
                raise HTTPException(status_code=404, detail="repository not found") from exc
            except HTTPException:
                assert_mount()
                state.set_repo_suspended(repo_id, previous_suspension)
                raise
            except Exception:
                assert_mount()
                state.set_repo_suspended(repo_id, previous_suspension)
                raise
            finally:
                state.close()

    @app.post("/api/repositories/{repo_id}/scan")
    def scan_repository(repo_id: str, request: Request):
        require_control(request)
        with mutation_lock:
            try:
                assert_mount()
                repo = registry.request_scan(repo_id)
                return {"ok": True, "scan_requested_at": repo.scan_requested_at}
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="repository not found") from exc
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/repositories/{repo_id}/policy/update")
    def update_repository_policy(repo_id: str, request: Request):
        require_control(request)
        with mutation_lock:
            repo = registry.get(repo_id)
            if repo is None:
                raise HTTPException(status_code=404, detail="repository not found")
            if not repo.install_policy:
                raise HTTPException(
                    status_code=409,
                    detail="this repository is not policy-managed; activate it with Install/Update GPT policy enabled first",
                )

            assert_mount()
            state = ManagedStateDB(cfg.controller.workspace_root / "state.sqlite3")
            previous_suspension = state.is_repo_suspended(repo_id)
            remote_operation_started = False
            state.set_repo_suspended(repo_id, True)
            try:
                if _repo_busy_in_state(state, repo_id):
                    raise HTTPException(
                        status_code=409,
                        detail="wait for running/publish_pending work to finish before updating policy",
                    )
                # Once the remote operation starts we cannot prove an exception
                # happened before a push side effect. Fail closed until a clean
                # retry completes the rescan and unsuspends the repository.
                remote_operation_started = True
                result = registry.install_policy_to_remote(repo)
                assert_mount()
                if repo.enabled:
                    registry.request_scan(repo_id)
                assert_mount()
                state.set_repo_suspended(repo_id, previous_suspension)
                return {"ok": True, "policy": result}
            except HTTPException:
                assert_mount()
                state.set_repo_suspended(repo_id, previous_suspension)
                raise
            except Exception as exc:
                if not remote_operation_started:
                    assert_mount()
                    state.set_repo_suspended(repo_id, previous_suspension)
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                state.close()

    @app.post("/api/repositories/{repo_id}/remove")
    def remove_repository(repo_id: str, request: Request):
        require_control(request)
        with mutation_lock:
            assert_mount()
            state = ManagedStateDB(cfg.controller.workspace_root / "state.sqlite3")
            previous_suspension = state.is_repo_suspended(repo_id)
            state.set_repo_suspended(repo_id, True)
            try:
                if _repo_busy_in_state(state, repo_id):
                    raise HTTPException(status_code=409, detail="wait for running/publish_pending work to finish before removing")
                registry.remove(repo_id)
                cancelled = _cancel_queued_repo_in_state(state, repo_id)
                return {
                    "ok": True,
                    "local_clone_retained": True,
                    "cancelled_queued_tasks": cancelled,
                    "message": "Repository removed from Salamanda management. Local clone and task history were retained.",
                }
            except KeyError as exc:
                assert_mount()
                state.set_repo_suspended(repo_id, previous_suspension)
                raise HTTPException(status_code=404, detail="repository not found") from exc
            except HTTPException:
                assert_mount()
                state.set_repo_suspended(repo_id, previous_suspension)
                raise
            except Exception:
                assert_mount()
                state.set_repo_suspended(repo_id, previous_suspension)
                raise
            finally:
                state.close()

    return app


def run_dashboard(cfg: Config, *, host: str | None = None, port: int | None = None) -> None:
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeError("Dashboard dependencies are not installed. Run: pip install '.[dashboard]'") from exc
    bind_host = host or os.environ.get("SALAMANDA_WEB_HOST", "127.0.0.1")
    bind_port = int(port or os.environ.get("SALAMANDA_WEB_PORT", "8770"))
    uvicorn.run(create_app(cfg), host=bind_host, port=bind_port, log_level="info", access_log=False)
