from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from typing import Mapping
import asyncio
import json
import os

from .config import Config
from .dashboard import DashboardData


def _allowed_hosts() -> list[str]:
    raw = os.environ.get("SALAMANDA_WEB_ALLOWED_HOSTS", "127.0.0.1,localhost,::1")
    hosts = [item.strip() for item in raw.split(",") if item.strip()]
    return hosts or ["127.0.0.1", "localhost", "::1"]


def _control_request_allowed(headers: Mapping[str, str]) -> bool:
    """Accept browser mutations only from the dashboard origin.

    Non-browser clients may opt in explicitly with X-Salamanda-Control: 1.
    Combined with TrustedHostMiddleware this prevents ordinary CSRF and DNS
    rebinding from turning the single-user localhost dashboard into a control
    primitive for an unrelated web page.
    """
    origin = headers.get("origin")
    host = headers.get("host")
    if origin:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        return (
            parsed.scheme in {"http", "https"}
            and bool(host)
            and parsed.netloc == host
        )
    return headers.get("x-salamanda-control") == "1"


def create_app(cfg: Config):
    try:
        from fastapi import FastAPI, HTTPException, Query, Request
        from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
        from fastapi.staticfiles import StaticFiles
        from fastapi.templating import Jinja2Templates
        from starlette.middleware.trustedhost import TrustedHostMiddleware
    except ImportError as exc:
        raise RuntimeError(
            "Dashboard dependencies are not installed. Run: pip install '.[dashboard]'"
        ) from exc

    base = Path(__file__).with_name("web")
    templates = Jinja2Templates(directory=str(base / "templates"))
    data = DashboardData(cfg)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            data.close()

    app = FastAPI(
        title="Salamanda Control Center",
        version="0.5.0",
        lifespan=lifespan,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_allowed_hosts())
    app.mount("/static", StaticFiles(directory=str(base / "static")), name="static")
    app.state.dashboard = data

    def ctx(request: Request, **extra):
        return {"request": request, **extra}

    def require_control(request: Request) -> None:
        if not _control_request_allowed(request.headers):
            raise HTTPException(
                status_code=403,
                detail=(
                    "control mutation rejected: use the same dashboard origin "
                    "or send X-Salamanda-Control: 1 from a trusted non-browser client"
                ),
            )

    @app.get("/", response_class=HTMLResponse)
    def overview_page(request: Request):
        return templates.TemplateResponse(
            "overview.html",
            ctx(request, page="overview", model=data.overview()),
        )

    @app.get("/tasks", response_class=HTMLResponse)
    def tasks_page(request: Request, repo: str | None = None, status: str | None = None):
        return templates.TemplateResponse(
            "tasks.html",
            ctx(
                request,
                page="tasks",
                tasks=data.list_tasks(repo=repo, status=status),
                selected_repo=repo,
                selected_status=status,
                repos=[r.id for r in cfg.repos],
            ),
        )

    @app.get("/tasks/{repo_id}/{task_id}", response_class=HTMLResponse)
    def task_page(request: Request, repo_id: str, task_id: str):
        try:
            task = data.task_detail(repo_id, task_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="task not found")
        return templates.TemplateResponse(
            "task.html",
            ctx(request, page="tasks", task=task),
        )

    @app.get("/attention", response_class=HTMLResponse)
    def attention_page(request: Request):
        return templates.TemplateResponse(
            "attention.html",
            ctx(request, page="attention", tasks=data.attention()),
        )

    @app.get("/api/overview")
    def api_overview():
        return data.overview()

    @app.get("/api/tasks")
    def api_tasks(repo: str | None = None, status: str | None = None):
        return {"tasks": data.list_tasks(repo=repo, status=status)}

    @app.get("/api/tasks/{repo_id}/{task_id}")
    def api_task(repo_id: str, task_id: str):
        try:
            return data.task_detail(repo_id, task_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="task not found")

    @app.get("/api/tasks/{repo_id}/{task_id}/logs")
    def api_logs(repo_id: str, task_id: str, tail: int = Query(300, ge=10, le=5000)):
        return {
            "repo": repo_id,
            "task": task_id,
            "tail": data.tail_task_log(repo_id, task_id, tail),
        }

    @app.get("/api/tasks/{repo_id}/{task_id}/artifacts")
    def api_artifacts(repo_id: str, task_id: str):
        return {"artifacts": data.artifacts(repo_id, task_id)}

    @app.get("/api/tasks/{repo_id}/{task_id}/artifacts/{relative:path}")
    def artifact_download(repo_id: str, task_id: str, relative: str):
        try:
            path = data.resolve_artifact(repo_id, task_id, relative)
        except (ValueError, FileNotFoundError):
            raise HTTPException(status_code=404, detail="artifact not found")
        return FileResponse(path, filename=path.name)

    @app.get("/api/gpt/summary")
    def api_gpt_summary():
        return data.gpt_summary()

    @app.post("/api/control/scheduler/pause")
    def pause_scheduler(request: Request):
        require_control(request)
        data.pause_scheduler(True)
        return {"ok": True, "scheduler_paused": True}

    @app.post("/api/control/scheduler/resume")
    def resume_scheduler(request: Request):
        require_control(request)
        data.pause_scheduler(False)
        return {"ok": True, "scheduler_paused": False}

    @app.post("/api/control/tasks/{repo_id}/{task_id}/cancel")
    def cancel_task(request: Request, repo_id: str, task_id: str):
        require_control(request)
        if not data.cancel_task(repo_id, task_id):
            raise HTTPException(
                status_code=409,
                detail="only pending/retry tasks can be cancelled",
            )
        return {"ok": True}

    @app.post("/api/control/tasks/{repo_id}/{task_id}/retry-publication")
    def retry_publication(request: Request, repo_id: str, task_id: str):
        require_control(request)
        if not data.retry_publication(repo_id, task_id):
            raise HTTPException(status_code=409, detail="task is not publish_pending")
        return {"ok": True}

    @app.post("/control/scheduler/{action}")
    def scheduler_form(request: Request, action: str):
        require_control(request)
        if action not in {"pause", "resume"}:
            raise HTTPException(status_code=404)
        data.pause_scheduler(action == "pause")
        return RedirectResponse(url="/", status_code=303)

    @app.post("/control/tasks/{repo_id}/{task_id}/{action}")
    def task_control_form(request: Request, repo_id: str, task_id: str, action: str):
        require_control(request)
        if action == "cancel":
            if not data.cancel_task(repo_id, task_id):
                raise HTTPException(
                    status_code=409,
                    detail="only pending/retry tasks can be cancelled",
                )
        elif action == "retry-publication":
            if not data.retry_publication(repo_id, task_id):
                raise HTTPException(status_code=409, detail="task is not publish_pending")
        else:
            raise HTTPException(status_code=404)
        return RedirectResponse(url=f"/tasks/{repo_id}/{task_id}", status_code=303)

    @app.get("/api/events")
    async def events():
        async def stream():
            while True:
                try:
                    overview = data.overview()
                    payload = {
                        "generated_at": overview["generated_at"],
                        "scheduler_paused": overview["scheduler_paused"],
                        "counts": overview["counts"],
                        "server": overview["server"],
                    }
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"
                await asyncio.sleep(2.0)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


def run_dashboard(cfg: Config, *, host: str | None = None, port: int | None = None) -> None:
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeError(
            "Dashboard dependencies are not installed. Run: pip install '.[dashboard]'"
        ) from exc
    bind_host = host or os.environ.get("SALAMANDA_WEB_HOST", "127.0.0.1")
    bind_port = int(port or os.environ.get("SALAMANDA_WEB_PORT", "8765"))
    uvicorn.run(
        create_app(cfg),
        host=bind_host,
        port=bind_port,
        log_level="info",
        access_log=False,
    )
