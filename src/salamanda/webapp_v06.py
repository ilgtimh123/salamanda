from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Mapping
import os
import threading
import time

from .config import Config
from .dashboard import _age
from .repository_manager import ManagedRepo, REPO_ID_RE, RepositoryRegistry
from .state import StateDB
from .webapp import create_app as create_base_app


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


def _repo_rows(cfg: Config, registry: RepositoryRegistry) -> list[dict[str, Any]]:
    state = StateDB(cfg.controller.workspace_root / "state.sqlite3")
    try:
        snapshot = state.snapshot()
    finally:
        state.close()

    tasks = snapshot.get("tasks", [])
    repo_state = {row["repo_id"]: row for row in snapshot.get("repos", [])}
    rows: list[dict[str, Any]] = []
    managed_ids = set(registry._load_managed())
    for repo_id, repo in sorted(registry.effective().items()):
        repo_tasks = [row for row in tasks if row["repo_id"] == repo_id]
        status = repo_state.get(repo_id, {})
        root = cfg.controller.workspace_root / "repos" / repo_id
        policy = registry.policy_status(root) if repo.enforce_policy and root.is_dir() else {
            "status": "not-enforced" if not repo.enforce_policy else "pending",
            "version": 1,
            "sha256": registry.policy_hash,
        }
        rows.append(
            {
                "id": repo.id,
                "url": repo.url,
                "branch": repo.branch,
                "enabled": repo.enabled,
                "poll_seconds": repo.poll_seconds,
                "task_glob": repo.task_glob,
                "enforce_policy": repo.enforce_policy,
                "install_policy": repo.install_policy,
                "source": "managed" if repo_id in managed_ids else "config",
                "running": sum(row["status"] == "running" for row in repo_tasks),
                "queued": sum(row["status"] in {"pending", "retry"} for row in repo_tasks),
                "attention": sum(row["status"] in {"needs_gpt", "failed", "spec_conflict"} for row in repo_tasks),
                "last_scan_at": status.get("last_scan_at"),
                "last_scan_human": _age(status.get("last_scan_at")),
                "last_error": status.get("last_error"),
                "policy": policy,
            }
        )
    return rows


def _json_bool(payload: dict[str, Any], key: str, default: bool) -> bool:
    value = payload.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a JSON boolean")
    return value


def _safe_task_glob(value: Any) -> str:
    glob = str(value or ".agent/tasks/*.md").strip()
    candidate = Path(glob)
    if candidate.is_absolute() or ".." in candidate.parts or not glob:
        raise ValueError("task_glob must be a safe relative glob")
    return glob


def create_app(cfg: Config):
    try:
        from fastapi import HTTPException, Request
        from fastapi.responses import HTMLResponse
        from fastapi.templating import Jinja2Templates
        from starlette.concurrency import run_in_threadpool
    except ImportError as exc:
        raise RuntimeError("Dashboard dependencies are not installed. Run: pip install '.[dashboard]'") from exc

    app = create_base_app(cfg)
    app.version = "0.6.0"
    registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)
    mutation_lock = threading.RLock()
    app.state.dashboard.repo_provider = registry.effective_configs
    templates = Jinja2Templates(directory=str(Path(__file__).with_name("web") / "templates"))

    def require_control(request: Request) -> None:
        if not _control_request_allowed(request.headers):
            raise HTTPException(
                status_code=403,
                detail="repository mutation rejected: use the same dashboard origin or X-Salamanda-Control: 1",
            )

    async def read_json_object(request: Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="request body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="request JSON body must be an object")
        return payload

    def activate_sync(payload: dict[str, Any]) -> dict[str, Any]:
        remote = registry.validate_remote(str(payload.get("url", "")), payload.get("branch"))
        repo_id = str(payload.get("id") or remote["id"]).strip()
        if not REPO_ID_RE.fullmatch(repo_id):
            raise ValueError(f"unsafe repository id: {repo_id!r}")
        branch = str(payload.get("branch") or remote["branch"]).strip()
        enforce_policy = _json_bool(payload, "enforce_policy", True)
        install_policy = _json_bool(payload, "install_policy", True)
        poll_raw = payload.get("poll_seconds")
        poll_seconds = int(poll_raw) if poll_raw not in {None, ""} else None
        if poll_seconds is not None and not 5 <= poll_seconds <= 86400:
            raise ValueError("poll_seconds must be between 5 and 86400")
        task_glob = _safe_task_glob(payload.get("task_glob"))

        candidate = ManagedRepo(
            id=repo_id,
            url=remote["url"],
            branch=branch,
            enabled=True,
            poll_seconds=poll_seconds,
            task_glob=task_glob,
            enforce_policy=enforce_policy,
            install_policy=install_policy,
            scan_requested_at=time.time(),
            updated_at=time.time(),
        )
        policy_result = None
        with mutation_lock:
            if install_policy:
                policy_result = registry.install_policy_to_remote(candidate)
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
            registry.request_scan(repo.id)
        return {
            "ok": True,
            "repository": repo.__dict__,
            "policy": policy_result,
        }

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
        payload = await read_json_object(request)
        try:
            remote = await run_in_threadpool(
                registry.validate_remote,
                str(payload.get("url", "")),
                payload.get("branch"),
            )
            return {"ok": True, **remote}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/repositories/activate")
    async def activate_repository(request: Request):
        require_control(request)
        payload = await read_json_object(request)
        try:
            return await run_in_threadpool(activate_sync, payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/repositories/{repo_id}/enable")
    def enable_repository(repo_id: str, request: Request):
        require_control(request)
        try:
            with mutation_lock:
                repo = registry.set_enabled(repo_id, True)
                registry.request_scan(repo_id)
            return {"ok": True, "repository": repo.__dict__}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="repository not found") from exc

    @app.post("/api/repositories/{repo_id}/disable")
    def disable_repository(repo_id: str, request: Request):
        require_control(request)
        try:
            with mutation_lock:
                repo = registry.set_enabled(repo_id, False)
            return {"ok": True, "repository": repo.__dict__}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="repository not found") from exc

    @app.post("/api/repositories/{repo_id}/scan")
    def scan_repository(repo_id: str, request: Request):
        require_control(request)
        try:
            repo = registry.request_scan(repo_id)
            return {"ok": True, "scan_requested_at": repo.scan_requested_at}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="repository not found") from exc

    @app.post("/api/repositories/{repo_id}/policy/update")
    def update_repository_policy(repo_id: str, request: Request):
        require_control(request)
        try:
            with mutation_lock:
                repo = registry.get(repo_id)
                if repo is None:
                    raise KeyError(repo_id)
                result = registry.install_policy_to_remote(repo)
                registry.request_scan(repo_id)
            return {"ok": True, "policy": result}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="repository not found") from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/repositories/{repo_id}/remove")
    def remove_repository(repo_id: str, request: Request):
        require_control(request)
        try:
            with mutation_lock:
                registry.remove(repo_id)
            return {
                "ok": True,
                "local_clone_retained": True,
                "message": "Repository removed from Salamanda management. Local clone was retained.",
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="repository not found") from exc

    return app


def run_dashboard(cfg: Config, *, host: str | None = None, port: int | None = None) -> None:
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeError("Dashboard dependencies are not installed. Run: pip install '.[dashboard]'") from exc
    bind_host = host or os.environ.get("SALAMANDA_WEB_HOST", "127.0.0.1")
    bind_port = int(port or os.environ.get("SALAMANDA_WEB_PORT", "8765"))
    uvicorn.run(create_app(cfg), host=bind_host, port=bind_port, log_level="info", access_log=False)
