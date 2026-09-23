from __future__ import annotations

from pathlib import Path
import textwrap

ROOT = Path(__file__).resolve().parents[1]


def write(path: str, content: str) -> None:
    target = ROOT / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")


def replace_once(path: str, old: str, new: str) -> None:
    target = ROOT / path
    text = target.read_text(encoding="utf-8")
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{path}: expected one anchor, found {count}: {old[:80]!r}")
    target.write_text(text.replace(old, new, 1), encoding="utf-8")


# ---------------------------------------------------------------------------
# Packaging: keep core dependency-free, dashboard as an optional extra.
# ---------------------------------------------------------------------------
write(
    "pyproject.toml",
    r'''
    [build-system]
    requires = ["setuptools>=68"]
    build-backend = "setuptools.build_meta"

    [project]
    name = "salamanda-orchestrator"
    version = "0.5.0"
    description = "Deterministic GPT-authored task execution manager with health supervision and web dashboard"
    requires-python = ">=3.11"
    authors = [{name = "Salamanda"}]
    dependencies = []

    [project.optional-dependencies]
    dashboard = [
      "fastapi>=0.110,<1",
      "uvicorn>=0.29,<1",
      "jinja2>=3.1,<4",
    ]

    [project.scripts]
    salamanda = "salamanda.cli:main"

    [tool.setuptools.packages.find]
    where = ["src"]

    [tool.setuptools.package-data]
    salamanda = [
      "web/templates/*.html",
      "web/static/*.css",
      "web/static/*.js",
    ]

    [tool.pytest.ini_options]
    pythonpath = ["src"]
    testpaths = ["tests"]
    ''',
)


# ---------------------------------------------------------------------------
# Core controls. They are deliberately narrow and persisted in SQLite.
# ---------------------------------------------------------------------------
replace_once(
    "src/salamanda/state.py",
    '''                CREATE INDEX IF NOT EXISTS idx_step_task
                    ON step_state(repo_id, task_id, status);
                """
            )''',
    '''                CREATE INDEX IF NOT EXISTS idx_step_task
                    ON step_state(repo_id, task_id, status);
                CREATE TABLE IF NOT EXISTS control_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )''',
)

replace_once(
    "src/salamanda/state.py",
    '''    def snapshot(self) -> dict:
        with self._lock:
            repos = [dict(r) for r in self._conn.execute("SELECT * FROM repo_state ORDER BY repo_id")]
            tasks = [dict(r) for r in self._conn.execute("SELECT * FROM task_state ORDER BY updated_at DESC")]
            steps = [dict(r) for r in self._conn.execute("SELECT * FROM step_state ORDER BY updated_at DESC")]
            return {"repos": repos, "tasks": tasks, "steps": steps}''',
    '''    def set_control(self, key: str, value: str) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO control_state(key,value,updated_at)
                VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    updated_at=excluded.updated_at
                """,
                (key, value, now),
            )

    def get_control(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM control_state WHERE key=?",
                (key,),
            ).fetchone()
            return default if row is None else str(row["value"])

    def set_scheduler_paused(self, paused: bool) -> None:
        self.set_control("scheduler_paused", "1" if paused else "0")

    def is_scheduler_paused(self) -> bool:
        return self.get_control("scheduler_paused", "0") == "1"

    def cancel_queued_task(self, repo_id: str, task_id: str) -> bool:
        """Cancel only work that has not started. Running jobs are never killed here."""
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE task_state
                SET status='cancelled',next_retry_at=0,
                    last_error='cancelled from Salamanda dashboard',updated_at=?
                WHERE repo_id=? AND task_id=?
                  AND status IN ('pending','retry')
                  AND NOT EXISTS (
                      SELECT 1 FROM step_state s
                      WHERE s.repo_id=task_state.repo_id
                        AND s.task_id=task_state.task_id
                        AND s.status='running'
                  )
                """,
                (now, repo_id, task_id),
            )
            return cur.rowcount == 1

    def retry_publication_now(self, repo_id: str, task_id: str) -> bool:
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE task_state
                SET next_retry_at=0,updated_at=?
                WHERE repo_id=? AND task_id=? AND status='publish_pending'
                """,
                (now, repo_id, task_id),
            )
            return cur.rowcount == 1

    def snapshot(self) -> dict:
        with self._lock:
            repos = [dict(r) for r in self._conn.execute("SELECT * FROM repo_state ORDER BY repo_id")]
            tasks = [dict(r) for r in self._conn.execute("SELECT * FROM task_state ORDER BY updated_at DESC")]
            steps = [dict(r) for r in self._conn.execute("SELECT * FROM step_state ORDER BY updated_at DESC")]
            controls = {
                str(r["key"]): str(r["value"])
                for r in self._conn.execute("SELECT key,value FROM control_state ORDER BY key")
            }
            return {"repos": repos, "tasks": tasks, "steps": steps, "controls": controls}''',
)

# Pause blocks only NEW work. Running/recoverable work and publication continue.
replace_once(
    "src/salamanda/controller.py",
    '''            running_rows = self.state.list_recoverable_plans()
            rows = list(running_rows)
            seen = {(row.repo_id, row.task_id) for row in rows}
            for ready in self.state.list_ready(self.cfg.controller.max_attempts):
                key = (ready.repo_id, ready.task_id)
                if key not in seen:
                    rows.append(ready)
                    seen.add(key)
''',
    '''            running_rows = self.state.list_recoverable_plans()
            rows = list(running_rows)
            seen = {(row.repo_id, row.task_id) for row in rows}
            if not self.state.is_scheduler_paused():
                for ready in self.state.list_ready(self.cfg.controller.max_attempts):
                    key = (ready.repo_id, ready.task_id)
                    if key not in seen:
                        rows.append(ready)
                        seen.add(key)
''',
)


# ---------------------------------------------------------------------------
# Dashboard data model: read-only observability plus narrow state controls.
# ---------------------------------------------------------------------------
write(
    "src/salamanda/dashboard.py",
    r'''
    from __future__ import annotations

    from collections import defaultdict
    from dataclasses import dataclass
    from pathlib import Path
    from typing import Any
    import json
    import os
    import re
    import shutil
    import subprocess
    import threading
    import time

    from .config import Config
    from .state import StateDB
    from .task_store import TaskStore


    _SYSTEMD_UNIT_RE = re.compile(r"^salamanda-[A-Za-z0-9_.-]+\.service$")


    def _safe_json(value: str | None) -> dict[str, Any]:
        if not value:
            return {}
        try:
            result = json.loads(value)
            return result if isinstance(result, dict) else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}


    def _age(ts: float | int | None, now: float | None = None) -> str:
        if not isinstance(ts, (int, float)) or ts <= 0:
            return "—"
        seconds = max(0, int((time.time() if now is None else now) - float(ts)))
        if seconds < 60:
            return f"{seconds}s ago"
        minutes = seconds // 60
        if minutes < 60:
            return f"{minutes}m ago"
        hours = minutes // 60
        if hours < 48:
            return f"{hours}h {minutes % 60}m ago"
        days = hours // 24
        return f"{days}d {hours % 24}h ago"


    def _duration(start: float | None, end: float | None = None) -> str:
        if not isinstance(start, (int, float)) or start <= 0:
            return "—"
        finish = time.time() if end is None else end
        seconds = max(0, int(finish - start))
        hours, rem = divmod(seconds, 3600)
        minutes, sec = divmod(rem, 60)
        if hours:
            return f"{hours}h {minutes:02d}m"
        if minutes:
            return f"{minutes}m {sec:02d}s"
        return f"{sec}s"


    class CpuSampler:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._previous: tuple[int, int] | None = None

        def sample(self) -> float | None:
            try:
                fields = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0].split()
                values = [int(x) for x in fields[1:]]
                idle = values[3] + (values[4] if len(values) > 4 else 0)
                total = sum(values)
            except Exception:
                return None
            with self._lock:
                previous = self._previous
                self._previous = (idle, total)
            if previous is None:
                return None
            idle_delta = idle - previous[0]
            total_delta = total - previous[1]
            if total_delta <= 0:
                return None
            return max(0.0, min(100.0, (1.0 - idle_delta / total_delta) * 100.0))


    @dataclass
    class DashboardData:
        cfg: Config

        def __post_init__(self) -> None:
            self.workspace = self.cfg.controller.workspace_root
            self.state = StateDB(self.workspace / "state.sqlite3")
            self.task_store = TaskStore(self.workspace / "task_specs")
            self.cpu = CpuSampler()

        def close(self) -> None:
            self.state.close()

        def _service_state(self, unit: str) -> str:
            try:
                proc = subprocess.run(
                    ["systemctl", "--user", "is-active", unit],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                    check=False,
                )
                value = proc.stdout.strip()
                return value or "unknown"
            except Exception:
                return "unknown"

        def server_metrics(self) -> dict[str, Any]:
            memory_total = memory_available = None
            try:
                values: dict[str, int] = {}
                for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                    if ":" not in line:
                        continue
                    key, raw = line.split(":", 1)
                    first = raw.strip().split()[0]
                    values[key] = int(first) * 1024
                memory_total = values.get("MemTotal")
                memory_available = values.get("MemAvailable")
            except Exception:
                pass

            disk = shutil.disk_usage(self.workspace)
            load = os.getloadavg() if hasattr(os, "getloadavg") else (None, None, None)
            uptime = None
            try:
                uptime = float(Path("/proc/uptime").read_text().split()[0])
            except Exception:
                pass

            used_mem = (
                memory_total - memory_available
                if memory_total is not None and memory_available is not None
                else None
            )
            memory_percent = (
                used_mem / memory_total * 100.0
                if used_mem is not None and memory_total
                else None
            )
            return {
                "cpu_percent": self.cpu.sample(),
                "memory_total": memory_total,
                "memory_used": used_mem,
                "memory_percent": memory_percent,
                "disk_total": disk.total,
                "disk_used": disk.used,
                "disk_percent": disk.used / disk.total * 100.0 if disk.total else None,
                "load_1": load[0],
                "load_5": load[1],
                "load_15": load[2],
                "uptime_seconds": uptime,
                "controller_service": self._service_state("salamanda.service"),
                "dashboard_service": self._service_state("salamanda-web.service"),
            }

        @staticmethod
        def _decorate_step(row: dict[str, Any]) -> dict[str, Any]:
            item = dict(row)
            progress = _safe_json(item.get("progress_json"))
            item["health"] = progress
            item["health_status"] = item.get("health_status") or progress.get("health_status")
            item["progress_status"] = progress.get("progress_status")
            item["progress"] = progress.get("progress")
            item["total"] = progress.get("total")
            item["percent"] = progress.get("percent")
            item["phase"] = progress.get("phase")
            item["health_reason"] = progress.get("reason")
            item["heartbeat_age_seconds"] = progress.get("heartbeat_age_seconds")
            item["updated_human"] = _age(item.get("health_updated_at") or item.get("finished_at") or item.get("started_at"))
            item["elapsed_human"] = _duration(item.get("started_at"), item.get("finished_at"))
            return item

        def _snapshot_model(self) -> dict[str, Any]:
            raw = self.state.snapshot()
            steps_by_task: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for row in raw["steps"]:
                steps_by_task[(row["repo_id"], row["task_id"])].append(self._decorate_step(row))

            tasks: list[dict[str, Any]] = []
            for row in raw["tasks"]:
                item = dict(row)
                steps = steps_by_task.get((row["repo_id"], row["task_id"]), [])
                item["steps"] = steps
                item["updated_human"] = _age(row.get("updated_at"))
                running = [step for step in steps if step["status"] == "running"]
                health_source = running[0] if running else next((s for s in steps if s.get("health_status")), None)
                if health_source:
                    item["health_status"] = health_source.get("health_status")
                    item["progress_status"] = health_source.get("progress_status")
                    item["progress"] = health_source.get("progress")
                    item["total"] = health_source.get("total")
                    item["percent"] = health_source.get("percent")
                    item["phase"] = health_source.get("phase")
                    item["health_reason"] = health_source.get("health_reason")
                else:
                    item.update({
                        "health_status": None,
                        "progress_status": None,
                        "progress": None,
                        "total": None,
                        "percent": None,
                        "phase": None,
                        "health_reason": None,
                    })
                tasks.append(item)

            return {
                "repos": raw["repos"],
                "tasks": tasks,
                "steps": raw["steps"],
                "controls": raw.get("controls", {}),
            }

        @staticmethod
        def _is_attention(task: dict[str, Any]) -> bool:
            if task["status"] in {"needs_gpt", "failed", "spec_conflict"}:
                return True
            return any(
                step.get("health_status") in {"STALLED", "UNKNOWN"}
                or step.get("progress_status") == "REGRESSED"
                for step in task.get("steps", [])
            )

        def resource_groups(self, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
            limits = dict(self.cfg.execution.resource_groups)
            groups: dict[str, dict[str, Any]] = {
                name: {"name": name, "limit": limit, "used": 0, "owners": []}
                for name, limit in limits.items()
            }
            for task in tasks:
                running_steps = [s for s in task.get("steps", []) if s["status"] == "running"]
                if not running_steps:
                    continue
                try:
                    spec = self.task_store.load(task["repo_id"], task["task_id"], task["spec_hash"])
                    by_id = {step.id: step for step in spec.steps} if spec else {}
                except Exception:
                    by_id = {}
                for row in running_steps:
                    step = by_id.get(row["step_id"])
                    group = step.resource_group if step else "default"
                    slot = groups.setdefault(group, {"name": group, "limit": limits.get(group, 1), "used": 0, "owners": []})
                    slot["used"] += 1
                    slot["owners"].append(f"{task['repo_id']}/{task['task_id']}:{row['step_id']}")
            return sorted(groups.values(), key=lambda x: x["name"])

        def overview(self) -> dict[str, Any]:
            model = self._snapshot_model()
            tasks = model["tasks"]
            statuses = defaultdict(int)
            for task in tasks:
                statuses[task["status"]] += 1

            attention = [task for task in tasks if self._is_attention(task)]
            running = [task for task in tasks if task["status"] == "running"]
            queued = [task for task in tasks if task["status"] in {"pending", "retry"}]
            stalled = [
                task for task in tasks
                if any(step.get("health_status") == "STALLED" for step in task.get("steps", []))
            ]

            repo_rows = []
            for repo_cfg in self.cfg.repos:
                repo_tasks = [t for t in tasks if t["repo_id"] == repo_cfg.id]
                repo_state = next((r for r in model["repos"] if r["repo_id"] == repo_cfg.id), {})
                repo_rows.append({
                    "id": repo_cfg.id,
                    "branch": repo_cfg.branch,
                    "enabled": repo_cfg.enabled,
                    "running": sum(t["status"] == "running" for t in repo_tasks),
                    "queued": sum(t["status"] in {"pending", "retry"} for t in repo_tasks),
                    "attention": sum(self._is_attention(t) for t in repo_tasks),
                    "last_scan_human": _age(repo_state.get("last_scan_at")),
                    "last_error": repo_state.get("last_error"),
                })

            return {
                "generated_at": time.time(),
                "scheduler_paused": model["controls"].get("scheduler_paused") == "1",
                "counts": {
                    "running": len(running),
                    "queued": len(queued),
                    "stalled": len(stalled),
                    "needs_gpt": statuses["needs_gpt"],
                    "failed": statuses["failed"],
                    "publish_pending": statuses["publish_pending"],
                    "completed": statuses["completed"],
                    "attention": len(attention),
                },
                "server": self.server_metrics(),
                "repos": repo_rows,
                "running": running[:20],
                "attention": attention[:20],
                "resources": self.resource_groups(tasks),
            }

        def list_tasks(self, *, repo: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
            tasks = self._snapshot_model()["tasks"]
            if repo:
                tasks = [t for t in tasks if t["repo_id"] == repo]
            if status:
                if status == "attention":
                    tasks = [t for t in tasks if self._is_attention(t)]
                else:
                    tasks = [t for t in tasks if t["status"] == status]
            return tasks

        def task_detail(self, repo_id: str, task_id: str) -> dict[str, Any]:
            tasks = self._snapshot_model()["tasks"]
            task = next((t for t in tasks if t["repo_id"] == repo_id and t["task_id"] == task_id), None)
            if task is None:
                raise KeyError((repo_id, task_id))
            try:
                spec = self.task_store.load(repo_id, task_id, task["spec_hash"])
                task["task_body"] = spec.body if spec else None
                task["allowed_paths"] = list(spec.allowed_paths) if spec else []
                task["execution_mode"] = spec.execution_mode if spec else None
            except Exception as exc:
                task["task_body"] = None
                task["allowed_paths"] = []
                task["execution_mode"] = None
                task["snapshot_error"] = f"{type(exc).__name__}: {exc}"
            task["artifacts"] = self.artifacts(repo_id, task_id)
            task["log_tail"] = self.tail_task_log(repo_id, task_id, 300)
            return task

        def attention(self) -> list[dict[str, Any]]:
            return [t for t in self._snapshot_model()["tasks"] if self._is_attention(t)]

        def gpt_summary(self) -> dict[str, Any]:
            overview = self.overview()
            tasks = self._snapshot_model()["tasks"]

            def compact(task: dict[str, Any]) -> dict[str, Any]:
                return {
                    "repo": task["repo_id"],
                    "task": task["task_id"],
                    "status": task["status"],
                    "priority": task["priority"],
                    "health": task.get("health_status"),
                    "progress_status": task.get("progress_status"),
                    "progress": task.get("progress"),
                    "total": task.get("total"),
                    "percent": task.get("percent"),
                    "phase": task.get("phase"),
                    "reason": task.get("health_reason") or task.get("last_error"),
                    "updated": task.get("updated_at"),
                }

            return {
                "generated_at": overview["generated_at"],
                "scheduler_paused": overview["scheduler_paused"],
                "counts": overview["counts"],
                "server": {
                    "controller": overview["server"]["controller_service"],
                    "cpu_percent": overview["server"]["cpu_percent"],
                    "memory_percent": overview["server"]["memory_percent"],
                    "disk_percent": overview["server"]["disk_percent"],
                    "load_1": overview["server"]["load_1"],
                },
                "running": [compact(t) for t in tasks if t["status"] == "running"],
                "stalled": [compact(t) for t in tasks if any(s.get("health_status") == "STALLED" for s in t.get("steps", []))],
                "needs_gpt": [compact(t) for t in tasks if t["status"] in {"needs_gpt", "spec_conflict"}],
                "queue": [compact(t) for t in tasks if t["status"] in {"pending", "retry"}][:30],
                "publish_pending": [compact(t) for t in tasks if t["status"] == "publish_pending"],
                "resources": overview["resources"],
            }

        def artifacts(self, repo_id: str, task_id: str) -> list[dict[str, Any]]:
            root = (self.workspace / "artifacts" / repo_id / task_id).resolve()
            if not root.is_dir():
                return []
            result: list[dict[str, Any]] = []
            for path in sorted(root.rglob("*")):
                if len(result) >= 500:
                    break
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    resolved = path.resolve()
                    if root != resolved and root not in resolved.parents:
                        continue
                    stat = path.stat()
                except OSError:
                    continue
                result.append({
                    "path": str(path.relative_to(root)),
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "mtime_human": _age(stat.st_mtime),
                })
            return result

        def resolve_artifact(self, repo_id: str, task_id: str, relative: str) -> Path:
            root = (self.workspace / "artifacts" / repo_id / task_id).resolve()
            candidate = Path(relative)
            if candidate.is_absolute() or ".." in candidate.parts:
                raise ValueError("unsafe artifact path")
            resolved = (root / candidate).resolve()
            if root != resolved and root not in resolved.parents:
                raise ValueError("artifact escapes task root")
            if not resolved.is_file() or resolved.is_symlink():
                raise FileNotFoundError(relative)
            return resolved

        def tail_task_log(self, repo_id: str, task_id: str, lines: int = 300) -> str:
            lines = max(10, min(5000, int(lines)))
            steps = self.state.list_steps(repo_id, task_id)
            running = next((s for s in steps if s.status == "running" and s.unit_name), None)
            if running and running.unit_name and _SYSTEMD_UNIT_RE.match(running.unit_name):
                try:
                    proc = subprocess.run(
                        ["journalctl", "--user", "-u", running.unit_name, "-n", str(lines), "--no-pager", "--output=cat"],
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        timeout=2.0,
                        check=False,
                    )
                    if proc.stdout:
                        return proc.stdout[-500_000:]
                except Exception:
                    pass

            root = self.workspace / "artifacts" / repo_id / task_id
            candidates = list(root.glob("*/attempt-*/stdout.log")) if root.is_dir() else []
            if not candidates:
                return ""
            latest = max(candidates, key=lambda p: p.stat().st_mtime)
            try:
                data = latest.read_bytes()[-500_000:]
                text = data.decode("utf-8", errors="replace")
                return "\n".join(text.splitlines()[-lines:])
            except OSError:
                return ""

        def pause_scheduler(self, paused: bool) -> None:
            self.state.set_scheduler_paused(paused)

        def cancel_task(self, repo_id: str, task_id: str) -> bool:
            return self.state.cancel_queued_task(repo_id, task_id)

        def retry_publication(self, repo_id: str, task_id: str) -> bool:
            return self.state.retry_publication_now(repo_id, task_id)
    ''',
)


# ---------------------------------------------------------------------------
# FastAPI/Jinja/SSE surface. Imports are lazy from CLI, so core stays optional.
# ---------------------------------------------------------------------------
write(
    "src/salamanda/webapp.py",
    r'''
    from __future__ import annotations

    from pathlib import Path
    import asyncio
    import json
    import os

    from .config import Config
    from .dashboard import DashboardData


    def create_app(cfg: Config):
        try:
            from fastapi import FastAPI, HTTPException, Query, Request
            from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
            from fastapi.staticfiles import StaticFiles
            from fastapi.templating import Jinja2Templates
        except ImportError as exc:
            raise RuntimeError(
                "Dashboard dependencies are not installed. Run: pip install '.[dashboard]'"
            ) from exc

        base = Path(__file__).with_name("web")
        templates = Jinja2Templates(directory=str(base / "templates"))
        app = FastAPI(title="Salamanda Control Center", version="0.5.0")
        app.mount("/static", StaticFiles(directory=str(base / "static")), name="static")
        data = DashboardData(cfg)
        app.state.dashboard = data

        @app.on_event("shutdown")
        def close_dashboard() -> None:
            data.close()

        def ctx(request: Request, **extra):
            return {"request": request, **extra}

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
            return {"repo": repo_id, "task": task_id, "tail": data.tail_task_log(repo_id, task_id, tail)}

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
        def pause_scheduler():
            data.pause_scheduler(True)
            return {"ok": True, "scheduler_paused": True}

        @app.post("/api/control/scheduler/resume")
        def resume_scheduler():
            data.pause_scheduler(False)
            return {"ok": True, "scheduler_paused": False}

        @app.post("/api/control/tasks/{repo_id}/{task_id}/cancel")
        def cancel_task(repo_id: str, task_id: str):
            if not data.cancel_task(repo_id, task_id):
                raise HTTPException(status_code=409, detail="only pending/retry tasks can be cancelled")
            return {"ok": True}

        @app.post("/api/control/tasks/{repo_id}/{task_id}/retry-publication")
        def retry_publication(repo_id: str, task_id: str):
            if not data.retry_publication(repo_id, task_id):
                raise HTTPException(status_code=409, detail="task is not publish_pending")
            return {"ok": True}

        @app.post("/control/scheduler/{action}")
        def scheduler_form(action: str):
            if action not in {"pause", "resume"}:
                raise HTTPException(status_code=404)
            data.pause_scheduler(action == "pause")
            return RedirectResponse(url="/", status_code=303)

        @app.post("/control/tasks/{repo_id}/{task_id}/{action}")
        def task_control_form(repo_id: str, task_id: str, action: str):
            if action == "cancel":
                data.cancel_task(repo_id, task_id)
            elif action == "retry-publication":
                data.retry_publication(repo_id, task_id)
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

            return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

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
        uvicorn.run(create_app(cfg), host=bind_host, port=bind_port, log_level="info", access_log=False)
    ''',
)


# ---------------------------------------------------------------------------
# Templates/static UI.
# ---------------------------------------------------------------------------
write(
    "src/salamanda/web/templates/base.html",
    r'''
    <!doctype html>
    <html lang="en">
    <head>
      <meta charset="utf-8">
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <title>{% block title %}Salamanda{% endblock %}</title>
      <link rel="stylesheet" href="/static/style.css">
    </head>
    <body data-page="{{ page or '' }}" {% block body_attrs %}{% endblock %}>
      <aside class="sidebar">
        <div class="brand"><span class="brand-mark">S</span><div><strong>Salamanda</strong><small>Control Center</small></div></div>
        <nav>
          <a class="{{ 'active' if page == 'overview' else '' }}" href="/">Overview</a>
          <a class="{{ 'active' if page == 'tasks' else '' }}" href="/tasks">Tasks</a>
          <a class="{{ 'active' if page == 'attention' else '' }}" href="/attention">Attention</a>
          <a href="/api/gpt/summary" target="_blank">GPT Summary ↗</a>
        </nav>
        <div class="sidebar-footer"><span id="live-dot" class="dot"></span><span id="live-text">Live</span></div>
      </aside>
      <main class="main">
        <header class="topbar">
          <div>{% block heading %}<h1>Salamanda</h1>{% endblock %}</div>
          <div class="top-actions">{% block actions %}{% endblock %}</div>
        </header>
        {% block content %}{% endblock %}
      </main>
      <script src="/static/app.js"></script>
      {% block scripts %}{% endblock %}
    </body>
    </html>
    ''',
)

write(
    "src/salamanda/web/templates/overview.html",
    r'''
    {% extends "base.html" %}
    {% block title %}Overview · Salamanda{% endblock %}
    {% block heading %}<div><h1>Overview</h1><p>Execution, health and queue state across all repositories.</p></div>{% endblock %}
    {% block actions %}
      {% if model.scheduler_paused %}
      <form method="post" action="/control/scheduler/resume"><button class="button good">Resume scheduler</button></form>
      {% else %}
      <form method="post" action="/control/scheduler/pause"><button class="button warn">Pause new dispatch</button></form>
      {% endif %}
    {% endblock %}
    {% block content %}
      {% if model.scheduler_paused %}<div class="banner warning">Scheduler paused — running/recovery/publication work continues, but no new queued task will start.</div>{% endif %}
      <section class="cards">
        <div class="card stat"><span>Running</span><strong data-count="running">{{ model.counts.running }}</strong></div>
        <div class="card stat"><span>Queued</span><strong data-count="queued">{{ model.counts.queued }}</strong></div>
        <div class="card stat danger"><span>Stalled</span><strong data-count="stalled">{{ model.counts.stalled }}</strong></div>
        <div class="card stat danger"><span>Needs GPT</span><strong data-count="needs_gpt">{{ model.counts.needs_gpt }}</strong></div>
        <div class="card stat"><span>Publish pending</span><strong data-count="publish_pending">{{ model.counts.publish_pending }}</strong></div>
        <div class="card stat"><span>Completed</span><strong data-count="completed">{{ model.counts.completed }}</strong></div>
      </section>

      <section class="grid two">
        <div class="card">
          <div class="section-title"><h2>Server</h2><span class="badge {{ 'ok' if model.server.controller_service == 'active' else 'bad' }}">controller {{ model.server.controller_service }}</span></div>
          <div class="metrics">
            <div><span>CPU</span><strong id="metric-cpu">{{ '%.1f%%'|format(model.server.cpu_percent) if model.server.cpu_percent is not none else 'warming…' }}</strong></div>
            <div><span>RAM</span><strong id="metric-ram">{{ '%.1f%%'|format(model.server.memory_percent) if model.server.memory_percent is not none else '—' }}</strong></div>
            <div><span>Disk</span><strong id="metric-disk">{{ '%.1f%%'|format(model.server.disk_percent) }}</strong></div>
            <div><span>Load 1m</span><strong id="metric-load">{{ '%.2f'|format(model.server.load_1) if model.server.load_1 is not none else '—' }}</strong></div>
          </div>
        </div>
        <div class="card">
          <div class="section-title"><h2>Resource groups</h2></div>
          {% for group in model.resources %}
          <div class="resource-row"><div><strong>{{ group.name }}</strong><small>{{ group.used }} / {{ group.limit }} slots</small></div><div class="bar"><i style="width: {{ [100, (group.used / group.limit * 100)]|min }}%"></i></div></div>
          {% endfor %}
        </div>
      </section>

      <section class="card">
        <div class="section-title"><h2>Running jobs</h2><a href="/tasks?status=running">View all</a></div>
        {% if model.running %}
        <div class="table-wrap"><table><thead><tr><th>Task</th><th>Status</th><th>Health</th><th>Progress</th><th>Phase</th><th>Updated</th></tr></thead><tbody>
        {% for task in model.running %}<tr><td><a href="/tasks/{{ task.repo_id }}/{{ task.task_id }}"><strong>{{ task.task_id }}</strong><small>{{ task.repo_id }}</small></a></td><td><span class="badge running">{{ task.status }}</span></td><td><span class="badge {{ (task.health_status or 'none')|lower }}">{{ task.health_status or '—' }}</span></td><td>{% if task.percent is not none %}<div class="progress"><i style="width: {{ task.percent }}%"></i></div><small>{{ '%.1f%%'|format(task.percent) }} · {{ task.progress }} / {{ task.total }}</small>{% else %}—{% endif %}</td><td>{{ task.phase or '—' }}</td><td>{{ task.updated_human }}</td></tr>{% endfor %}
        </tbody></table></div>
        {% else %}<p class="empty">No running jobs.</p>{% endif %}
      </section>

      <section class="card">
        <div class="section-title"><h2>Repositories</h2></div>
        <div class="repo-grid">{% for repo in model.repos %}<a class="repo-card" href="/tasks?repo={{ repo.id }}"><strong>{{ repo.id }}</strong><span>{{ repo.running }} running · {{ repo.queued }} queued</span><span class="{{ 'text-danger' if repo.attention else '' }}">{{ repo.attention }} attention</span><small>scan {{ repo.last_scan_human }}</small></a>{% endfor %}</div>
      </section>
    {% endblock %}
    ''',
)

write(
    "src/salamanda/web/templates/tasks.html",
    r'''
    {% extends "base.html" %}
    {% block title %}Tasks · Salamanda{% endblock %}
    {% block heading %}<div><h1>Tasks</h1><p>Queue, execution and publication state.</p></div>{% endblock %}
    {% block content %}
      <section class="card filters"><form method="get"><select name="repo"><option value="">All repositories</option>{% for repo in repos %}<option value="{{ repo }}" {{ 'selected' if selected_repo == repo else '' }}>{{ repo }}</option>{% endfor %}</select><select name="status"><option value="">All states</option>{% for value in ['pending','retry','running','publish_pending','completed','needs_gpt','failed','cancelled','attention'] %}<option value="{{ value }}" {{ 'selected' if selected_status == value else '' }}>{{ value }}</option>{% endfor %}</select><button class="button">Filter</button></form></section>
      <section class="card"><div class="table-wrap"><table><thead><tr><th>Task</th><th>Priority</th><th>Status</th><th>Health</th><th>Progress</th><th>Phase</th><th>Updated</th></tr></thead><tbody>
      {% for task in tasks %}<tr><td><a href="/tasks/{{ task.repo_id }}/{{ task.task_id }}"><strong>{{ task.task_id }}</strong><small>{{ task.repo_id }}</small></a></td><td>{{ task.priority }}</td><td><span class="badge {{ task.status }}">{{ task.status }}</span></td><td><span class="badge {{ (task.health_status or 'none')|lower }}">{{ task.health_status or '—' }}</span></td><td>{% if task.percent is not none %}<div class="progress"><i style="width:{{ task.percent }}%"></i></div><small>{{ '%.1f%%'|format(task.percent) }} · {{ task.progress }} / {{ task.total }}</small>{% else %}—{% endif %}</td><td>{{ task.phase or '—' }}</td><td>{{ task.updated_human }}</td></tr>{% else %}<tr><td colspan="7" class="empty">No tasks match this filter.</td></tr>{% endfor %}
      </tbody></table></div></section>
    {% endblock %}
    ''',
)

write(
    "src/salamanda/web/templates/attention.html",
    r'''
    {% extends "base.html" %}
    {% block title %}Attention · Salamanda{% endblock %}
    {% block heading %}<div><h1>Attention</h1><p>Jobs that need inspection or GPT reasoning.</p></div>{% endblock %}
    {% block content %}
      <section class="attention-list">
      {% for task in tasks %}<a class="card attention-item" href="/tasks/{{ task.repo_id }}/{{ task.task_id }}"><div><span class="badge {{ task.status }}">{{ task.status }}</span><h2>{{ task.task_id }}</h2><small>{{ task.repo_id }}</small></div><div><strong>{{ task.health_status or task.status }}</strong><p>{{ task.health_reason or task.last_error or 'Review required' }}</p></div></a>{% else %}<div class="card empty">Nothing requires attention.</div>{% endfor %}
      </section>
    {% endblock %}
    ''',
)

write(
    "src/salamanda/web/templates/task.html",
    r'''
    {% extends "base.html" %}
    {% block title %}{{ task.task_id }} · Salamanda{% endblock %}
    {% block body_attrs %}data-task-repo="{{ task.repo_id }}" data-task-id="{{ task.task_id }}"{% endblock %}
    {% block heading %}<div><h1>{{ task.task_id }}</h1><p>{{ task.repo_id }} · source {{ (task.source_sha or '—')[:12] }}</p></div>{% endblock %}
    {% block actions %}
      {% if task.status in ['pending','retry'] %}<form method="post" action="/control/tasks/{{ task.repo_id }}/{{ task.task_id }}/cancel"><button class="button danger">Cancel queued</button></form>{% endif %}
      {% if task.status == 'publish_pending' %}<form method="post" action="/control/tasks/{{ task.repo_id }}/{{ task.task_id }}/retry-publication"><button class="button">Retry publication</button></form>{% endif %}
    {% endblock %}
    {% block content %}
      <section class="grid three">
        <div class="card stat"><span>Status</span><strong id="task-status">{{ task.status }}</strong></div>
        <div class="card stat"><span>Health</span><strong id="task-health">{{ task.health_status or '—' }}</strong></div>
        <div class="card stat"><span>Progress</span><strong id="task-progress">{% if task.percent is not none %}{{ '%.1f%%'|format(task.percent) }}{% else %}—{% endif %}</strong></div>
      </section>
      {% if task.last_error %}<div class="banner danger"><strong>Last error</strong><pre>{{ task.last_error }}</pre></div>{% endif %}
      <section class="card"><div class="section-title"><h2>Steps</h2><span>{{ task.execution_mode or 'unknown' }}</span></div><div class="table-wrap"><table><thead><tr><th>Step</th><th>Status</th><th>Attempts</th><th>Health</th><th>Progress</th><th>Elapsed</th></tr></thead><tbody>
      {% for step in task.steps %}<tr><td><strong>{{ step.step_id }}</strong><small>{{ step.unit_name or '' }}</small></td><td><span class="badge {{ step.status }}">{{ step.status }}</span></td><td>{{ step.attempts }}</td><td><span class="badge {{ (step.health_status or 'none')|lower }}">{{ step.health_status or '—' }}</span>{% if step.health_reason %}<small>{{ step.health_reason }}</small>{% endif %}</td><td>{% if step.percent is not none %}<div class="progress"><i style="width:{{ step.percent }}%"></i></div><small>{{ '%.1f%%'|format(step.percent) }} · {{ step.progress }} / {{ step.total }}</small>{% else %}{{ step.progress_status or '—' }}{% endif %}</td><td>{{ step.elapsed_human }}</td></tr>{% endfor %}
      </tbody></table></div></section>
      <section class="grid two">
        <div class="card"><div class="section-title"><h2>Live log</h2><button class="button ghost" onclick="refreshTask()">Refresh</button></div><pre id="task-log" class="log">{{ task.log_tail or 'No log output yet.' }}</pre></div>
        <div class="card"><div class="section-title"><h2>Artifacts</h2><span>{{ task.artifacts|length }} files</span></div><div class="artifact-list">{% for artifact in task.artifacts %}<a href="/api/tasks/{{ task.repo_id }}/{{ task.task_id }}/artifacts/{{ artifact.path }}"><span>{{ artifact.path }}</span><small>{{ artifact.size }} B · {{ artifact.mtime_human }}</small></a>{% else %}<p class="empty">No local artifacts.</p>{% endfor %}</div></div>
      </section>
      <section class="card"><div class="section-title"><h2>Task instruction</h2></div><pre class="task-body">{{ task.task_body or 'Task snapshot unavailable.' }}</pre></section>
    {% endblock %}
    ''',
)

write(
    "src/salamanda/web/static/style.css",
    r'''
    :root{--bg:#0b0e14;--panel:#121722;--panel2:#171d2a;--line:#252c3b;--text:#e7ebf3;--muted:#8d97aa;--accent:#68a4ff;--good:#46d39a;--warn:#f2bd5b;--bad:#ff6b7a;--sidebar:230px;font-family:Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color-scheme:dark}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-size:14px}.sidebar{position:fixed;inset:0 auto 0 0;width:var(--sidebar);background:#0e121b;border-right:1px solid var(--line);padding:22px 16px;display:flex;flex-direction:column}.brand{display:flex;align-items:center;gap:12px;padding:0 8px 22px}.brand-mark{width:34px;height:34px;border-radius:9px;background:linear-gradient(135deg,#568dff,#9e70ff);display:grid;place-items:center;font-weight:800}.brand strong,.brand small{display:block}.brand small{color:var(--muted);margin-top:2px}.sidebar nav{display:flex;flex-direction:column;gap:5px}.sidebar nav a{color:var(--muted);text-decoration:none;padding:10px 12px;border-radius:8px;font-weight:600}.sidebar nav a:hover,.sidebar nav a.active{background:var(--panel2);color:var(--text)}.sidebar-footer{margin-top:auto;color:var(--muted);display:flex;align-items:center;gap:8px;padding:8px}.dot{width:8px;height:8px;border-radius:50%;background:var(--good);box-shadow:0 0 10px var(--good)}.dot.offline{background:var(--bad);box-shadow:none}.main{margin-left:var(--sidebar);padding:28px 34px 60px;max-width:1700px}.topbar{display:flex;align-items:flex-start;justify-content:space-between;gap:20px;margin-bottom:24px}.topbar h1{margin:0;font-size:27px}.topbar p{margin:5px 0 0;color:var(--muted)}.top-actions{display:flex;gap:8px}.cards{display:grid;grid-template-columns:repeat(6,minmax(120px,1fr));gap:12px;margin-bottom:16px}.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px}.stat span{color:var(--muted);display:block;margin-bottom:9px}.stat strong{font-size:27px}.stat.danger strong{color:var(--bad)}.grid{display:grid;gap:16px;margin:16px 0}.grid.two{grid-template-columns:1fr 1fr}.grid.three{grid-template-columns:repeat(3,1fr)}.section-title{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:14px}.section-title h2{font-size:16px;margin:0}.section-title a{color:var(--accent);text-decoration:none}.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}.metrics div{background:var(--panel2);padding:12px;border-radius:9px}.metrics span,.metrics strong{display:block}.metrics span{color:var(--muted);font-size:12px}.metrics strong{font-size:18px;margin-top:4px}.resource-row{display:grid;grid-template-columns:150px 1fr;align-items:center;gap:12px;margin:12px 0}.resource-row small{display:block;color:var(--muted)}.bar,.progress{height:7px;background:#252d3d;border-radius:99px;overflow:hidden}.bar i,.progress i{display:block;height:100%;background:linear-gradient(90deg,#5d8fff,#72d5ff);border-radius:99px}.table-wrap{overflow:auto}table{width:100%;border-collapse:collapse}th{text-align:left;color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.05em;padding:9px 10px;border-bottom:1px solid var(--line)}td{padding:12px 10px;border-bottom:1px solid #202735;vertical-align:top}td a{color:var(--text);text-decoration:none}td strong,td small{display:block}td small{color:var(--muted);margin-top:4px}.badge{display:inline-block;padding:4px 8px;border:1px solid #3a4355;border-radius:999px;font-size:11px;font-weight:700;color:#bcc5d6;background:#1a2030}.badge.running,.badge.healthy,.badge.ok{color:var(--good);border-color:#245b49}.badge.stalled,.badge.needs_gpt,.badge.failed,.badge.bad{color:var(--bad);border-color:#61323b}.badge.starting,.badge.retry,.badge.publish_pending{color:var(--warn);border-color:#65522c}.button{border:1px solid #3a455b;background:#1b2434;color:var(--text);border-radius:8px;padding:9px 12px;font-weight:700;cursor:pointer}.button:hover{border-color:#64738f}.button.good{color:var(--good)}.button.warn{color:var(--warn)}.button.danger{color:var(--bad)}.button.ghost{background:transparent}.banner{padding:14px 16px;border-radius:10px;border:1px solid var(--line);margin:14px 0}.banner.warning{border-color:#66552d;background:#201c12;color:#e9c56c}.banner.danger{border-color:#60313a;background:#211316}.banner pre{white-space:pre-wrap;margin:8px 0 0;color:#efafb6}.repo-grid{display:grid;grid-template-columns:repeat(5,1fr);gap:10px}.repo-card{background:var(--panel2);padding:14px;border-radius:9px;text-decoration:none;color:var(--text);display:flex;flex-direction:column;gap:5px}.repo-card span,.repo-card small{color:var(--muted)}.text-danger{color:var(--bad)!important}.attention-list{display:grid;gap:12px}.attention-item{text-decoration:none;color:var(--text);display:grid;grid-template-columns:230px 1fr;align-items:center}.attention-item h2{margin:8px 0 0}.attention-item p{color:var(--muted);margin:5px 0 0}.filters form{display:flex;gap:8px}.filters select{background:var(--panel2);border:1px solid var(--line);border-radius:8px;color:var(--text);padding:9px 12px}.log,.task-body{background:#080b10;border:1px solid #222a38;border-radius:8px;padding:14px;overflow:auto;max-height:520px;white-space:pre-wrap;word-break:break-word;font-family:"SFMono-Regular",Consolas,monospace;font-size:12px;line-height:1.55}.artifact-list{display:flex;flex-direction:column;max-height:520px;overflow:auto}.artifact-list a{color:var(--text);text-decoration:none;padding:9px 4px;border-bottom:1px solid #202735}.artifact-list span,.artifact-list small{display:block}.artifact-list small{color:var(--muted);margin-top:2px}.empty{color:var(--muted);padding:20px;text-align:center}@media(max-width:1100px){:root{--sidebar:190px}.cards{grid-template-columns:repeat(3,1fr)}.repo-grid{grid-template-columns:repeat(2,1fr)}.grid.two{grid-template-columns:1fr}}@media(max-width:720px){.sidebar{position:static;width:auto;height:auto}.sidebar nav{flex-direction:row;overflow:auto}.sidebar-footer{display:none}.main{margin:0;padding:18px}.cards,.grid.three{grid-template-columns:repeat(2,1fr)}.topbar{flex-direction:column}.repo-grid{grid-template-columns:1fr}.attention-item{grid-template-columns:1fr}.metrics{grid-template-columns:repeat(2,1fr)}}
    ''',
)

write(
    "src/salamanda/web/static/app.js",
    r'''
    (() => {
      const dot = document.getElementById('live-dot');
      const liveText = document.getElementById('live-text');
      const source = new EventSource('/api/events');
      let lastTaskRefresh = 0;

      function fmt(value, suffix='%') {
        return value === null || value === undefined ? '—' : `${Number(value).toFixed(1)}${suffix}`;
      }

      source.onopen = () => { if (dot) dot.classList.remove('offline'); if (liveText) liveText.textContent = 'Live'; };
      source.onerror = () => { if (dot) dot.classList.add('offline'); if (liveText) liveText.textContent = 'Reconnecting…'; };
      source.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data);
          Object.entries(payload.counts || {}).forEach(([key, value]) => {
            document.querySelectorAll(`[data-count="${key}"]`).forEach(el => el.textContent = value);
          });
          const server = payload.server || {};
          const cpu = document.getElementById('metric-cpu'); if (cpu) cpu.textContent = fmt(server.cpu_percent);
          const ram = document.getElementById('metric-ram'); if (ram) ram.textContent = fmt(server.memory_percent);
          const disk = document.getElementById('metric-disk'); if (disk) disk.textContent = fmt(server.disk_percent);
          const load = document.getElementById('metric-load'); if (load) load.textContent = server.load_1 == null ? '—' : Number(server.load_1).toFixed(2);
          const now = Date.now();
          if (document.body.dataset.taskId && now - lastTaskRefresh > 2500) {
            lastTaskRefresh = now;
            refreshTask();
          }
        } catch (_) {}
      };

      window.refreshTask = async function refreshTask() {
        const repo = document.body.dataset.taskRepo;
        const task = document.body.dataset.taskId;
        if (!repo || !task) return;
        try {
          const [detailResp, logResp] = await Promise.all([
            fetch(`/api/tasks/${encodeURIComponent(repo)}/${encodeURIComponent(task)}`),
            fetch(`/api/tasks/${encodeURIComponent(repo)}/${encodeURIComponent(task)}/logs?tail=300`),
          ]);
          if (!detailResp.ok) return;
          const detail = await detailResp.json();
          const status = document.getElementById('task-status'); if (status) status.textContent = detail.status;
          const health = document.getElementById('task-health'); if (health) health.textContent = detail.health_status || '—';
          const progress = document.getElementById('task-progress'); if (progress) progress.textContent = detail.percent == null ? '—' : `${Number(detail.percent).toFixed(1)}%`;
          if (logResp.ok) { const log = await logResp.json(); const pre = document.getElementById('task-log'); if (pre) { pre.textContent = log.tail || 'No log output yet.'; pre.scrollTop = pre.scrollHeight; } }
        } catch (_) {}
      };
    })();
    ''',
)


# ---------------------------------------------------------------------------
# CLI and systemd deployment.
# ---------------------------------------------------------------------------
write(
    "src/salamanda/cli.py",
    r'''
    from __future__ import annotations

    import argparse
    import json
    import logging
    import os

    from .config import default_config_path, load_config
    from .controller import Controller
    from .state import StateDB


    def _parser() -> argparse.ArgumentParser:
        p = argparse.ArgumentParser(prog="salamanda")
        p.add_argument("--config", default=str(default_config_path()), help="Path to config.toml")
        p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
        sub = p.add_subparsers(dest="command", required=True)
        sub.add_parser("run", help="Run continuously")
        sub.add_parser("once", help="Scan all repos once and process currently-ready tasks")
        sub.add_parser("scan", help="Scan all repos without waiting for the normal stagger")
        sub.add_parser("status", help="Print state database as JSON")
        web = sub.add_parser("web", help="Run the local Salamanda dashboard")
        web.add_argument("--host", default=os.environ.get("SALAMANDA_WEB_HOST", "127.0.0.1"))
        web.add_argument("--port", type=int, default=int(os.environ.get("SALAMANDA_WEB_PORT", "8765")))
        return p


    def main() -> int:
        args = _parser().parse_args()
        logging.basicConfig(
            level=getattr(logging, args.log_level),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        cfg = load_config(args.config)

        if args.command == "status":
            db = StateDB(cfg.controller.workspace_root / "state.sqlite3")
            try:
                print(json.dumps(db.snapshot(), ensure_ascii=False, indent=2))
            finally:
                db.close()
            return 0

        if args.command == "web":
            from .webapp import run_dashboard
            run_dashboard(cfg, host=args.host, port=args.port)
            return 0

        controller = Controller(cfg)
        if args.command == "run":
            controller.run_forever()
        elif args.command == "once":
            controller.run_once()
        elif args.command == "scan":
            try:
                controller.scan_all()
            finally:
                controller.close()
        return 0


    if __name__ == "__main__":
        raise SystemExit(main())
    ''',
)

write(
    "systemd/salamanda-web.service",
    r'''
    [Unit]
    Description=Salamanda local control dashboard
    After=network-online.target salamanda.service
    Wants=network-online.target

    [Service]
    Type=simple
    WorkingDirectory=CHANGE_ME_PROJECT_DIR
    Environment=PYTHONUNBUFFERED=1
    Environment=SALAMANDA_CONFIG=CHANGE_ME_CONFIG
    Environment=SALAMANDA_WEB_HOST=127.0.0.1
    Environment=SALAMANDA_WEB_PORT=8765
    ExecStart=CHANGE_ME_VENV/bin/salamanda web
    Restart=on-failure
    RestartSec=5
    NoNewPrivileges=true
    PrivateTmp=true

    [Install]
    WantedBy=default.target
    ''',
)

write(
    "scripts/install_systemd.sh",
    r'''#!/usr/bin/env bash
    set -euo pipefail

    ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    VENV="${SALAMANDA_VENV:-$ROOT/.venv}"
    CONFIG="${SALAMANDA_CONFIG:-$ROOT/config.toml}"
    UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    SERVICE="$UNIT_DIR/salamanda.service"
    WEB_SERVICE="$UNIT_DIR/salamanda-web.service"
    USER_NAME="$USER"
    UID_NUM="$(id -u)"

    python3 -m venv "$VENV"
    "$VENV/bin/pip" install -U pip
    "$VENV/bin/pip" install "$ROOT[dashboard]"

    if [[ ! -f "$CONFIG" ]]; then
      cp "$ROOT/config.example.toml" "$CONFIG"
      echo "Created $CONFIG. Review execution backend, profiles and repositories."
    fi

    mkdir -p "$UNIT_DIR"
    for pair in "salamanda.service:$SERVICE" "salamanda-web.service:$WEB_SERVICE"; do
      template="${pair%%:*}"
      target="${pair#*:}"
      sed \
        -e "s|CHANGE_ME_PROJECT_DIR|$ROOT|g" \
        -e "s|CHANGE_ME_CONFIG|$CONFIG|g" \
        -e "s|CHANGE_ME_VENV|$VENV|g" \
        "$ROOT/systemd/$template" > "$target"
    done

    sudo loginctl enable-linger "$USER_NAME"
    sudo systemctl start "user@$UID_NUM.service"

    export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID_NUM}"
    export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

    for _ in {1..40}; do
      [[ -S "$XDG_RUNTIME_DIR/bus" ]] && break
      sleep 0.25
    done
    if [[ ! -S "$XDG_RUNTIME_DIR/bus" ]]; then
      echo "ERROR: user manager bus did not appear at $XDG_RUNTIME_DIR/bus" >&2
      exit 1
    fi

    systemctl --user is-system-running >/dev/null || true
    systemctl --user daemon-reload
    systemctl --user enable --now salamanda.service salamanda-web.service

    echo "Installed user services:"
    echo "  $SERVICE"
    echo "  $WEB_SERVICE"
    echo "Linger enabled for: $USER_NAME"
    echo "Dashboard: http://127.0.0.1:8765"
    echo "Controller: systemctl --user status salamanda --no-pager"
    echo "Dashboard:  systemctl --user status salamanda-web --no-pager"
    ''',
)


# ---------------------------------------------------------------------------
# CI installs the optional dashboard extra so route creation is tested too.
# ---------------------------------------------------------------------------
write(
    ".github/workflows/tests.yml",
    r'''
    name: Salamanda tests

    concurrency:
      group: salamanda-tests-${{ github.head_ref || github.ref_name }}
      cancel-in-progress: true

    on:
      push:
        branches:
          - main
          - "feature/**"
      pull_request:
        branches:
          - main

    jobs:
      test:
        runs-on: self-hosted
        timeout-minutes: 12
        steps:
          - name: Checkout
            uses: actions/checkout@v4

          - name: Host execution capabilities
            run: |
              systemctl --version | head -n 1 || true
              loginctl show-user "$USER" -p Linger || true
              RUNTIME="/run/user/$(id -u)"
              echo "XDG_RUNTIME_DIR=$RUNTIME"
              if [[ -S "$RUNTIME/bus" ]]; then
                XDG_RUNTIME_DIR="$RUNTIME" DBUS_SESSION_BUS_ADDRESS="unix:path=$RUNTIME/bus" systemctl --user is-system-running || true
              else
                echo "user-bus=unavailable (production installer enables linger)"
              fi

          - name: Install dashboard test environment
            run: |
              rm -rf .ci-venv
              python3 -m venv .ci-venv
              .ci-venv/bin/pip install -q -U pip
              .ci-venv/bin/pip install -q -e '.[dashboard]'

          - name: Compile
            run: .ci-venv/bin/python -m compileall -q src tests

          - name: Unit and integration tests
            env:
              PYTHONPATH: src
            run: .ci-venv/bin/python -m unittest discover -s tests -v
    ''',
)


# ---------------------------------------------------------------------------
# Tests: data model, safe controls, app routes, scheduler pause semantics.
# ---------------------------------------------------------------------------
write(
    "tests/test_dashboard.py",
    r'''
    from pathlib import Path
    import json
    import tempfile
    import textwrap
    import unittest

    from salamanda.config import load_config
    from salamanda.dashboard import DashboardData
    from salamanda.webapp import create_app


    class DashboardTests(unittest.TestCase):
        def _config(self, root: Path):
            path = root / "config.toml"
            path.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{root / 'workspace'}"

                    [execution]
                    backend = "direct"

                    [execution.resource_groups]
                    default = 2
                    cpu-heavy = 1

                    [[repos]]
                    id = "demo"
                    url = "unused"
                    """
                ),
                encoding="utf-8",
            )
            return load_config(path)

        def test_overview_attention_gpt_summary_and_controls(self):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = self._config(root)
                data = DashboardData(cfg)
                try:
                    state = data.state
                    state.upsert_discovered("demo", "TASK-1", "hash1", "agent/TASK-1", 90, "a" * 40)
                    state.sync_steps("demo", "TASK-1", ("scan",))
                    self.assertEqual(state.claim_task("demo", "TASK-1", 3), 1)
                    state.mark_step_running("demo", "TASK-1", "scan", "salamanda-demo-TASK-1-scan.service")
                    state.update_step_health(
                        "demo",
                        "TASK-1",
                        "scan",
                        "STALLED",
                        100.0,
                        json.dumps({
                            "health_status": "STALLED",
                            "progress_status": "UNCHANGED",
                            "progress": 50,
                            "total": 100,
                            "percent": 50.0,
                            "phase": "classify",
                            "reason": "progress unchanged",
                        }),
                    )
                    state.upsert_discovered("demo", "TASK-2", "hash2", "agent/TASK-2", 50, "b" * 40)
                    state.upsert_discovered("demo", "TASK-3", "hash3", "agent/TASK-3", 50, "c" * 40)
                    state.sync_steps("demo", "TASK-3", ("publish",))
                    state.mark_publish_pending("demo", "TASK-3", "network", retry_after=600)

                    overview = data.overview()
                    self.assertEqual(overview["counts"]["running"], 1)
                    self.assertEqual(overview["counts"]["stalled"], 1)
                    self.assertTrue(any(t["task_id"] == "TASK-1" for t in overview["attention"]))

                    summary = data.gpt_summary()
                    self.assertEqual(summary["stalled"][0]["task"], "TASK-1")
                    self.assertEqual(summary["stalled"][0]["percent"], 50.0)

                    data.pause_scheduler(True)
                    self.assertTrue(state.is_scheduler_paused())
                    data.pause_scheduler(False)
                    self.assertFalse(state.is_scheduler_paused())
                    self.assertTrue(data.cancel_task("demo", "TASK-2"))
                    self.assertEqual(state.get_task("demo", "TASK-2").status, "cancelled")
                    self.assertTrue(data.retry_publication("demo", "TASK-3"))
                    self.assertEqual(state.get_task("demo", "TASK-3").next_retry_at, 0)
                finally:
                    data.close()

        def test_artifact_traversal_is_rejected(self):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data = DashboardData(self._config(root))
                try:
                    artifact = root / "workspace" / "artifacts" / "demo" / "TASK-1" / "scan" / "attempt-1" / "report.txt"
                    artifact.parent.mkdir(parents=True)
                    artifact.write_text("ok", encoding="utf-8")
                    resolved = data.resolve_artifact("demo", "TASK-1", "scan/attempt-1/report.txt")
                    self.assertEqual(resolved, artifact.resolve())
                    with self.assertRaises(ValueError):
                        data.resolve_artifact("demo", "TASK-1", "../secret")
                finally:
                    data.close()

        def test_fastapi_surface_contains_required_routes(self):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                app = create_app(self._config(root))
                paths = {route.path for route in app.routes}
                for required in {
                    "/",
                    "/tasks",
                    "/tasks/{repo_id}/{task_id}",
                    "/attention",
                    "/api/overview",
                    "/api/gpt/summary",
                    "/api/events",
                    "/api/control/scheduler/pause",
                    "/api/control/scheduler/resume",
                }:
                    self.assertIn(required, paths)
                app.state.dashboard.close()


    if __name__ == "__main__":
        unittest.main()
    ''',
)

# Add a controller integration test without depending on web libraries.
replace_once(
    "tests/test_integration.py",
    '''    def test_step_plan_runs_without_agent_and_pushes_schema3_result(self):
''',
    '''    def test_scheduler_pause_blocks_new_dispatch_but_resume_runs_it(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code = (
                "from pathlib import Path; "
                "p=Path('src/result.txt'); p.parent.mkdir(parents=True, exist_ok=True); "
                "p.write_text('ran\\n')"
            )
            task = textwrap.dedent(
                f"""\\
                +++
                id = "TEST-001"
                status = "pending"
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]

                [[steps]]
                id = "write"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(code)}]
                idempotent = true
                +++
                Dashboard pause test.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\\
                    [controller]
                    workspace_root = "{workspace}"
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [execution]
                    backend = "direct"

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    """
                ),
                encoding="utf-8",
            )
            cfg = load_config(config)
            from salamanda.state import StateDB
            pre = StateDB(workspace / "state.sqlite3")
            pre.set_scheduler_paused(True)
            pre.close()

            Controller(cfg).run_once()
            state = StateDB(workspace / "state.sqlite3")
            try:
                self.assertEqual(state.get_task("demo", "TEST-001").status, "pending")
                state.set_scheduler_paused(False)
            finally:
                state.close()

            Controller(cfg).run_once()
            verify = root / "verify-dashboard-pause"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            self.assertEqual((verify / "src" / "result.txt").read_text(), "ran\\n")

    def test_step_plan_runs_without_agent_and_pushes_schema3_result(self):
''',
)


# ---------------------------------------------------------------------------
# Documentation.
# ---------------------------------------------------------------------------
write(
    "docs/DASHBOARD.md",
    r'''
    # Salamanda Dashboard v0.5

    The dashboard is an observability and safe-control surface for a single-user Salamanda server. It is deliberately separate from the controller process.

    ## Start

    Install the optional web dependencies:

    ```bash
    pip install -e '.[dashboard]'
    salamanda --config config.toml web
    ```

    Default bind:

    ```text
    http://127.0.0.1:8765
    ```

    The production installer enables `salamanda-web.service` alongside the controller.

    ## Pages

    - **Overview** — server metrics, running/queued/stalled/needs-GPT counts, repositories and resource groups.
    - **Tasks** — searchable/filterable task table.
    - **Task detail** — steps, health/progress, live journal/artifact log tail, local artifacts and immutable instruction snapshot.
    - **Attention** — `NEEDS_GPT`, failed/spec conflicts and health `STALLED/UNKNOWN` conditions.
    - **GPT summary** — compact machine-readable `/api/gpt/summary` endpoint.

    ## Live data

    `/api/events` is an SSE stream used for counts and server metrics. Task detail pages additionally refresh task/log JSON while open.

    ## Controls

    The web UI intentionally exposes only narrow state transitions:

    - pause/resume **new dispatch**;
    - cancel a task only while it is still `pending`/`retry`;
    - retry result publication only while `publish_pending`.

    It does **not** accept arbitrary shell commands and does not offer a force-kill button. Existing running/recovery/publication work continues when new dispatch is paused.

    ## Network safety

    There is no RBAC because this deployment is single-user. That does not mean the dashboard should be exposed to the public Internet.

    The default service binds to `127.0.0.1`. Recommended access patterns:

    - SSH port forwarding;
    - Tailscale/WireGuard with an explicit bind override;
    - a private LAN with firewall rules.

    Do not bind to `0.0.0.0` on an Internet-facing host without adding an authentication/reverse-proxy layer.
    ''',
)

# Append concise dashboard pointer to README.
readme = ROOT / "README.md"
text = readme.read_text(encoding="utf-8")
if "## Web dashboard" not in text:
    text += textwrap.dedent(
        r'''

        ## Web dashboard

        Salamanda v0.5 includes a separate single-user control dashboard:

        ```bash
        pip install -e '.[dashboard]'
        salamanda --config config.toml web
        ```

        It defaults to `http://127.0.0.1:8765` and provides overview, queue/task inspection, health/progress, logs/artifacts, Attention, server/resource metrics, SSE live updates, `/api/gpt/summary`, and narrow safe controls. See [`docs/DASHBOARD.md`](docs/DASHBOARD.md).
        '''
    )
    readme.write_text(text, encoding="utf-8")

print("dashboard-v0.5 patch applied")
