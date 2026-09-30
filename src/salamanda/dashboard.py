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
        lifecycle_by_task = {
            (row["repo_id"], row["task_id"]): row
            for row in raw.get("lifecycles", [])
        }

        tasks: list[dict[str, Any]] = []
        for row in raw["tasks"]:
            item = dict(row)
            lifecycle = lifecycle_by_task.get((row["repo_id"], row["task_id"]), {})
            item["lifecycle_stage"] = lifecycle.get("lifecycle_stage")
            item["lifecycle_detail"] = lifecycle.get("lifecycle_detail")
            item["lifecycle_updated_at"] = lifecycle.get("lifecycle_updated_at")
            item["status_publication_status"] = lifecycle.get("status_publication_status")
            item["status_publication_error_class"] = lifecycle.get("status_publication_error_class")
            item["status_publication_error"] = lifecycle.get("status_publication_error")
            item["status_publication_failed_at"] = lifecycle.get("status_publication_failed_at")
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
        if task.get("rejection_stage") == "immutable_identity":
            return True
        if task.get("status_publication_status") == "failed":
            return True
        if task["status"] in {"needs_gpt", "failed", "spec_conflict", "discovery_rejected"}:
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
        rejected = [task for task in tasks if task["status"] == "discovery_rejected"]
        identity_conflicts = [
            task for task in tasks if task.get("rejection_stage") == "immutable_identity"
        ]
        telemetry_failures = [
            task for task in tasks if task.get("status_publication_status") == "failed"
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
                "discovery_rejected": len(rejected),
                "immutable_identity_conflict": len(identity_conflicts),
                "status_publication_failed": len(telemetry_failures),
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
                "lifecycle_stage": task.get("lifecycle_stage"),
                "lifecycle_detail": task.get("lifecycle_detail"),
                "lifecycle_updated_at": task.get("lifecycle_updated_at"),
                "status_publication_status": task.get("status_publication_status"),
                "status_publication_error_class": task.get("status_publication_error_class"),
                "status_publication_error": task.get("status_publication_error"),
                "status_publication_failed_at": task.get("status_publication_failed_at"),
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
            "rejected": [
                {
                    **compact(t),
                    "terminal": True,
                    "classification": "NEVER_DISPATCHED_REJECTED",
                    "stage": t.get("rejection_stage"),
                    "error_class": t.get("rejection_error_class"),
                    "source_path": t.get("source_path"),
                    "source_sha": t.get("source_sha"),
                    "spec_hash": t.get("spec_hash"),
                    "retriable": bool(t.get("retriable")),
                    "rejected_at": t.get("rejected_at"),
                }
                for t in tasks
                if t["status"] == "discovery_rejected"
            ],
            "identity_conflicts": [
                {
                    **compact(t),
                    "terminal": True,
                    "classification": "COMPLETED_IMMUTABLE_IDENTITY_MISMATCH",
                    "stage": t.get("rejection_stage"),
                    "error_class": t.get("rejection_error_class"),
                    "source_path": t.get("source_path"),
                    "source_sha": t.get("source_sha"),
                    "spec_hash": t.get("spec_hash"),
                    "retriable": bool(t.get("retriable")),
                    "rejected_at": t.get("rejected_at"),
                }
                for t in tasks
                if t.get("rejection_stage") == "immutable_identity"
            ],
            "queue": [compact(t) for t in tasks if t["status"] in {"pending", "retry"}][:30],
            "publish_pending": [compact(t) for t in tasks if t["status"] == "publish_pending"],
            "telemetry_failures": [
                {
                    **compact(t),
                    "classification": "STATUS_PUBLICATION_FAILED",
                    "terminal": False,
                }
                for t in tasks
                if t.get("status_publication_status") == "failed"
            ],
            "resource_wait": [
                {
                    **compact(t),
                    "classification": "RESOURCE_WAIT",
                    "terminal": False,
                }
                for t in tasks
                if t.get("lifecycle_stage") == "RESOURCE_WAIT"
            ],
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
