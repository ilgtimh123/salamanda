from __future__ import annotations

from datetime import datetime, timezone

from .config import Config, RepoConfig
from .gitops import GitRepo
from .state import StateDB
from .task import TaskSpec


_EARLY_SCAN_STAGES = {"DISCOVERED", "VALIDATED"}
_NON_EARLY_STAGES = {
    "QUEUED",
    "RESOURCE_WAIT",
    "DISPATCHED",
    "REMOTE_RECEIVED",
    "RUNNING",
    "SYNCING",
    "EVALUATING",
    "PUBLISH_PENDING",
    "RETRY_WAIT",
    "COMPLETED",
    "EXECUTION_FAILED",
    "DISCOVERY_REJECTED",
    "STATUS_PUBLICATION_FAILED",
}
_EARLY_TASK_STATUSES = {"pending", "retry", "waiting_input"}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_scan_downgrade(previous: dict | None, stage: str, task_status: str) -> bool:
    if previous is None or stage not in _EARLY_SCAN_STAGES:
        return False
    previous_stage = str(previous.get("lifecycle_stage") or "")
    return previous_stage in _NON_EARLY_STAGES and task_status not in _EARLY_TASK_STATUSES


def publish_task_lifecycle_status(
    *,
    cfg: Config,
    repo_cfg: RepoConfig,
    repo: GitRepo,
    task: TaskSpec,
    state: StateDB,
    stage: str,
    detail: str | None = None,
    task_status: str | None = None,
    step_id: str | None = None,
    attempt: int | None = None,
) -> None:
    """Persist and publish a machine-readable task lifecycle projection.

    This is control-plane telemetry, not a result branch. Publication failures
    must be durable so Factory can distinguish "waiting for result" from
    "controller knows more, but status publication is currently blind".
    """

    task_row = state.get_task(repo_cfg.id, task.id)
    effective_task_status = task_status or task_row.status
    previous = state.get_lifecycle(repo_cfg.id, task.id)
    if _is_scan_downgrade(previous, stage, effective_task_status):
        return
    if (
        previous
        and previous.get("lifecycle_stage") == stage
        and previous.get("lifecycle_detail") == detail
        and previous.get("status_publication_status") == "ok"
    ):
        return

    state.mark_lifecycle(repo_cfg.id, task.id, stage, detail)
    payload = {
        "schema": 1,
        "kind": "salamanda_task_lifecycle",
        "task_id": task.id,
        "task_hash": task.spec_hash,
        "repo_id": repo_cfg.id,
        "task_status": effective_task_status,
        "lifecycle_stage": stage,
        "lifecycle_detail": detail,
        "execution_backend": cfg.execution.backend,
        "result_branch": task.result_branch,
        "status_branch": f"status/{task.id}",
        "source_sha": task_row.source_sha,
        "step": (
            {
                "id": step_id,
                "attempt": attempt,
            }
            if step_id is not None
            else None
        ),
        "updated_at": _utcnow(),
    }
    try:
        repo.publish_status(
            task.id,
            payload,
            task_row.source_sha or task.base_branch or repo_cfg.branch,
            cfg.controller.workspace_root / "status" / repo_cfg.id,
        )
        state.clear_status_publication_error(repo_cfg.id, task.id)
    except Exception as exc:
        state.mark_status_publication_failed(
            repo_cfg.id,
            task.id,
            type(exc).__name__,
            str(exc),
        )
