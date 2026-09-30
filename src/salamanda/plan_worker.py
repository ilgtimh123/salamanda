from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json

from .config import Config, RepoConfig
from .evaluation import EvaluationReport, render_summary, run_evaluators
from .executor import ExecutionLost, build_executor, preflight_step
from .gitops import GitRepo
from .health import HealthMonitor
from .lifecycle import publish_task_lifecycle_status
from .outbox import Publication, ResultOutbox
from .resource import ResourceManager
from .state import StateDB
from .task import StepSpec, TaskSpec
from .worker import WorkResult, _run_tests


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _topological_steps(task: TaskSpec) -> list[StepSpec]:
    by_id = {step.id: step for step in task.steps}
    remaining = set(by_id)
    ordered: list[StepSpec] = []
    completed: set[str] = set()
    while remaining:
        ready = [
            step.id
            for step in task.steps
            if (
                step.id in remaining
                and set(step.depends_on) <= completed
            )
        ]
        if not ready:
            raise RuntimeError("step dependency graph cannot make progress")
        for step_id in ready:
            ordered.append(by_id[step_id])
            completed.add(step_id)
            remaining.remove(step_id)
    return ordered


def _attempt_dir(
    cfg: Config,
    repo_id: str,
    task_id: str,
    step_id: str,
    attempt: int,
) -> Path:
    return (
        cfg.controller.workspace_root
        / "artifacts"
        / repo_id
        / task_id
        / step_id
        / f"attempt-{attempt}"
    )


def _write_attempt_start(
    root: Path,
    task: TaskSpec,
    step: StepSpec,
    attempt: int,
    unit_name: str | None,
    preflight: dict[str, str],
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "task_id": task.id,
        "task_hash": task.spec_hash,
        "step_id": step.id,
        "attempt": attempt,
        "argv": list(step.argv),
        "cwd": step.cwd,
        "resolved_cwd": preflight["cwd"],
        "resolved_executable": preflight["executable"],
        "profile": step.profile,
        "resource_group": step.resource_group,
        "idempotent": step.idempotent,
        "success_exit_codes": list(step.success_exit_codes),
        "unit_name": unit_name,
        "health": (
            {
                "path": step.health.path,
                "stale_after_seconds": step.health.stale_after_seconds,
                "startup_grace_seconds": step.health.startup_grace_seconds,
                "poll_seconds": step.health.poll_seconds,
                "progress_key": step.health.progress_key,
                "total_key": step.health.total_key,
                "phase_key": step.health.phase_key,
                "progress_stale_after_seconds": step.health.progress_stale_after_seconds,
                "status_publish_seconds": step.health.status_publish_seconds,
            }
            if step.health is not None
            else None
        ),
        "started_at": _utcnow(),
    }
    (root / "plan.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / "status").write_text("running\n", encoding="utf-8")


def _write_attempt_finish(root: Path, result, status: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "status").write_text(status + "\n", encoding="utf-8")
    (root / "rc").write_text(str(result.returncode) + "\n", encoding="utf-8")
    payload = {
        "status": status,
        "returncode": result.returncode,
        "timed_out": result.timed_out,
        "result": result.result,
        "unit_name": result.unit_name,
        "started_at_epoch": result.started_at,
        "finished_at_epoch": result.finished_at,
        "log_path": str(result.log_path),
    }
    (root / "result.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def _step_payload(
    state: StateDB,
    repo_id: str,
    task_id: str,
) -> list[dict]:
    rows = state.list_steps(repo_id, task_id)
    payload: list[dict] = []
    for row in rows:
        health = None
        if row.progress_json:
            try:
                value = json.loads(row.progress_json)
                health = value if isinstance(value, dict) else None
            except (TypeError, ValueError, json.JSONDecodeError):
                health = None
        payload.append(
            {
                "step_id": row.step_id,
                "status": row.status,
                "attempts": row.attempts,
                "unit_name": row.unit_name,
                "exit_code": row.exit_code,
                "last_error": row.last_error,
                "health_status": row.health_status,
                "heartbeat_at": row.heartbeat_at,
                "health_updated_at": row.health_updated_at,
                "health": health,
            }
        )
    return payload


def _summary_text(
    task: TaskSpec,
    repo_id: str,
    status: str,
    report: EvaluationReport,
    steps: list[dict],
    error: str | None = None,
) -> str:
    text = render_summary(
        task.id,
        repo_id,
        status,
        report,
        list(task.test_commands),
    )
    text += "\n## Execution steps\n\n"
    text += "| Step | Status | Attempts | Exit |\n|---|---|---:|---:|\n"
    for row in steps:
        exit_value = "" if row["exit_code"] is None else str(row["exit_code"])
        text += (
            f"| {row['step_id']} | **{row['status']}** | "
            f"{row['attempts']} | {exit_value} |\n"
        )
    health_rows = [row for row in steps if row.get("health") is not None]
    if health_rows:
        text += "\n## Live health\n\n"
        text += f"- Status branch: `status/{task.id}`\n"
        for row in health_rows:
            health = row.get("health") or {}
            percent = health.get("percent")
            progress = (
                f"{percent:.1f}%"
                if isinstance(percent, (int, float))
                else health.get("progress_status", "UNKNOWN")
            )
            text += (
                f"- `{row['step_id']}`: **{health.get('health_status', 'UNKNOWN')}** "
                f"({progress}) - {health.get('reason', '')}\n"
            )
    if error:
        clean = error.replace("\x00", "")[-12000:]
        text += "\n## Reason GPT is needed\n\n"
        text += clean + "\n"
    return text


def _failure_report() -> EvaluationReport:
    return EvaluationReport(verdict="FAIL", results=())


def _publish_terminal_live_status(
    *,
    cfg: Config,
    repo_cfg: RepoConfig,
    repo: GitRepo,
    task: TaskSpec,
    state: StateDB,
    final_status: str,
    result_branch: str,
) -> None:
    steps = _step_payload(state, repo_cfg.id, task.id)
    health_rows = [row for row in steps if row.get("health") is not None]
    health = health_rows[-1]["health"] if health_rows else None
    task_row = state.get_task(repo_cfg.id, task.id)
    payload = {
        "schema": 1,
        "task_id": task.id,
        "task_hash": task.spec_hash,
        "repo_id": repo_cfg.id,
        "task_status": final_status,
        "lifecycle_stage": (
            "COMPLETED"
            if final_status in {"completed", "completed_with_warnings"}
            else "EXECUTION_FAILED"
        ),
        "execution_backend": cfg.execution.backend,
        "result_branch": result_branch,
        "status_branch": f"status/{task.id}",
        "source_sha": task_row.source_sha,
        "health": health,
        "steps": steps,
        "updated_at": _utcnow(),
    }
    error_path = (
        cfg.controller.workspace_root
        / "artifacts"
        / repo_cfg.id
        / task.id
        / "terminal_status_publish_error.txt"
    )
    try:
        repo.publish_status(
            task.id,
            payload,
            task_row.source_sha or task.base_branch or repo_cfg.branch,
            cfg.controller.workspace_root / "status" / repo_cfg.id,
        )
        state.clear_status_publication_error(repo_cfg.id, task.id)
        error_path.unlink(missing_ok=True)
    except Exception as exc:
        state.mark_status_publication_failed(
            repo_cfg.id,
            task.id,
            type(exc).__name__,
            str(exc),
        )
        error_path.parent.mkdir(parents=True, exist_ok=True)
        error_path.write_text(
            f"{type(exc).__name__}: {exc}\n",
            encoding="utf-8",
        )


def _publish_lifecycle(
    *,
    cfg: Config,
    repo_cfg: RepoConfig,
    repo: GitRepo,
    task: TaskSpec,
    state: StateDB,
    stage: str,
    detail: str | None = None,
    step_id: str | None = None,
    attempt: int | None = None,
) -> None:
    if not hasattr(cfg, "controller") or not hasattr(cfg.controller, "workspace_root"):
        state.mark_lifecycle(repo_cfg.id, task.id, stage, detail)
        return
    if not hasattr(repo, "publish_status"):
        state.mark_lifecycle(repo_cfg.id, task.id, stage, detail)
        return
    publish_task_lifecycle_status(
        cfg=cfg,
        repo_cfg=repo_cfg,
        repo=repo,
        task=task,
        state=state,
        stage=stage,
        detail=detail,
        step_id=step_id,
        attempt=attempt,
    )


def _stage_publication(
    *,
    cfg: Config,
    repo_cfg: RepoConfig,
    task: TaskSpec,
    state: StateDB,
    outbox: ResultOutbox,
    final_status: str,
    payload: dict,
    summary: str,
    commit_message: str,
    preserve_worktree_changes: bool,
    error: str | None = None,
) -> None:
    outbox.stage(
        repo_cfg.id,
        task.id,
        Publication(
            final_status=final_status,
            payload=payload,
            summary=summary,
            commit_message=commit_message,
            preserve_worktree_changes=preserve_worktree_changes,
        ),
    )
    state.mark_publish_pending(
        repo_cfg.id,
        task.id,
        error=error,
        retry_after=0,
    )


def _publish_staged(
    *,
    cfg: Config,
    repo_cfg: RepoConfig,
    repo: GitRepo,
    task: TaskSpec,
    state: StateDB,
    outbox: ResultOutbox,
    worktree: Path,
    branch: str,
) -> WorkResult:
    publication = outbox.load(repo_cfg.id, task.id)
    if publication is None:
        error = "publish_pending task has no durable result outbox entry"
        state.mark_needs_gpt(repo_cfg.id, task.id, error)
        return WorkResult(completed=False, error=error, branch=branch)

    try:
        if not publication.preserve_worktree_changes:
            repo.reset_worktree(worktree)
        else:
            changed = repo.changed_paths(worktree)
            bad = repo.validate_paths(changed, task.allowed_paths)
            if bad:
                raise RuntimeError(
                    "publication refused because worktree contains out-of-scope paths: "
                    + ", ".join(bad)
                )

        repo.write_result(worktree, task.id, publication.payload)
        summary_path = worktree / ".agent" / "results" / f"{task.id}.summary.md"
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(publication.summary, encoding="utf-8")

        commit = repo.commit_and_push(
            worktree,
            branch,
            publication.commit_message,
        )

        if publication.final_status in {
            "completed",
            "completed_with_warnings",
        }:
            state.mark_completed(repo_cfg.id, task.id, branch)
            completed = True
            error = None
        else:
            error = str(
                publication.payload.get("error")
                or "GPT review required"
            )
            state.mark_needs_gpt(repo_cfg.id, task.id, error)
            completed = False

        _publish_terminal_live_status(
            cfg=cfg,
            repo_cfg=repo_cfg,
            repo=repo,
            task=task,
            state=state,
            final_status=publication.final_status,
            result_branch=branch,
        )
        outbox.remove(repo_cfg.id, task.id)
        return WorkResult(
            completed=completed,
            error=error,
            branch=branch,
            commit=commit,
        )
    except Exception as exc:
        error = f"result publication failed: {type(exc).__name__}: {exc}"
        try:
            publish_attempts = outbox.record_publish_failure(
                repo_cfg.id,
                task.id,
            )
        except Exception as counter_exc:
            fatal = (
                f"{error}; outbox publish counter failed: "
                f"{type(counter_exc).__name__}: {counter_exc}"
            )
            state.mark_needs_gpt(repo_cfg.id, task.id, fatal)
            return WorkResult(
                completed=False,
                error=fatal,
                branch=branch,
            )

        delays = cfg.controller.retry_backoff_seconds
        if delays:
            retry_after = delays[min(publish_attempts - 1, len(delays) - 1)]
        else:
            retry_after = 300

        if publish_attempts >= cfg.controller.max_attempts:
            # Do not make publication terminal: if GitHub has not received the
            # result, GPT cannot observe a local NEEDS_GPT state. After the
            # normal retry budget, degrade to a low-frequency retry loop while
            # preserving the outbox and never rerunning execution.
            retry_after = max(retry_after, 3600)
            error = (
                f"{error}; publication degraded after "
                f"{publish_attempts} attempts; execution will not rerun; "
                "retrying result delivery at low frequency"
            )

        state.mark_publish_pending(
            repo_cfg.id,
            task.id,
            error=error,
            retry_after=retry_after,
        )
        return WorkResult(
            completed=False,
            error=error,
            branch=branch,
        )


def _terminal_failure(
    *,
    cfg: Config,
    repo_cfg: RepoConfig,
    task: TaskSpec,
    state: StateDB,
    outbox: ResultOutbox,
    attempt: int,
    branch: str,
    base_branch: str,
    error: str,
    changed_paths: list[str],
    preserve_worktree_changes: bool,
    out_of_scope_paths: list[str] | None = None,
) -> None:
    task_row = state.get_task(repo_cfg.id, task.id)
    steps = _step_payload(state, repo_cfg.id, task.id)
    report = _failure_report()
    payload = {
        "schema": 3,
        "task_id": task.id,
        "task_hash": task.spec_hash,
        "repo_id": repo_cfg.id,
        "execution_mode": "steps",
        "execution_backend": cfg.execution.backend,
        "status": "needs_gpt",
        "attempt": attempt,
        "failed_at": _utcnow(),
        "branch": branch,
        "base_branch": base_branch,
        "source_sha": task_row.source_sha,
        "status_branch": (
            f"status/{task.id}" if any(step.health is not None for step in task.steps) else None
        ),
        "error": error[-16000:],
        "changed_paths": changed_paths,
        "out_of_scope_paths": out_of_scope_paths or [],
        "steps": steps,
        "evaluation": report.to_dict(),
    }
    summary = _summary_text(
        task,
        repo_cfg.id,
        "needs_gpt",
        report,
        steps,
        error,
    )
    _stage_publication(
        cfg=cfg,
        repo_cfg=repo_cfg,
        task=task,
        state=state,
        outbox=outbox,
        final_status="needs_gpt",
        payload=payload,
        summary=summary,
        commit_message=f"agent({task.id}): report NEEDS_GPT",
        preserve_worktree_changes=preserve_worktree_changes,
        error=error,
    )


def execute_plan_task(
    cfg: Config,
    repo_cfg: RepoConfig,
    repo: GitRepo,
    task: TaskSpec,
    state: StateDB,
    attempts_before: int,
    resources: ResourceManager,
) -> WorkResult:
    task_row = state.get_task(repo_cfg.id, task.id)
    attempt = max(1, task_row.attempts, attempts_before)
    base_branch = task.base_branch or repo_cfg.branch
    base_ref = (
        task_row.source_sha
        if task.base_branch is None and task_row.source_sha
        else base_branch
    )
    run_root = cfg.controller.workspace_root / "runs" / repo_cfg.id
    branch = task.result_branch
    outbox = ResultOutbox(cfg.controller.workspace_root / "outbox")
    executor = build_executor(cfg.execution)

    try:
        worktree = repo.prepare_task_worktree(
            task.id,
            branch,
            base_ref,
            run_root,
        )
    except Exception as exc:
        error = f"worktree preparation failed: {type(exc).__name__}: {exc}"
        state.mark_needs_gpt(repo_cfg.id, task.id, error)
        return WorkResult(
            completed=False,
            error=error,
            branch=branch,
        )
    _publish_lifecycle(
        cfg=cfg,
        repo_cfg=repo_cfg,
        repo=repo,
        task=task,
        state=state,
        stage="VALIDATED",
        detail="worktree prepared and task snapshot loaded",
    )

    if task_row.status == "publish_pending":
        _publish_lifecycle(
            cfg=cfg,
            repo_cfg=repo_cfg,
            repo=repo,
            task=task,
            state=state,
            stage="PUBLISH_PENDING",
            detail="resuming durable result publication",
        )
        return _publish_staged(
            cfg=cfg,
            repo_cfg=repo_cfg,
            repo=repo,
            task=task,
            state=state,
            outbox=outbox,
            worktree=worktree,
            branch=branch,
        )

    try:
        ordered = _topological_steps(task)

        for step in ordered:
            try:
                profile = cfg.profile(step.profile)
                preflight = preflight_step(
                    worktree,
                    step,
                    profile,
                )
            except Exception as exc:
                error = (
                    f"step {step.id} preflight failed: "
                    f"{type(exc).__name__}: {exc}"
                )
                state.mark_step_failed(
                    repo_cfg.id,
                    task.id,
                    step.id,
                    None,
                    error,
                    status="needs_gpt",
                )
                changed = repo.changed_paths(worktree)
                bad = repo.validate_paths(changed, task.allowed_paths)
                _terminal_failure(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    task=task,
                    state=state,
                    outbox=outbox,
                    attempt=attempt,
                    branch=branch,
                    base_branch=base_branch,
                    error=error,
                    changed_paths=changed,
                    preserve_worktree_changes=not bool(bad),
                    out_of_scope_paths=bad,
                )
                return _publish_staged(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    repo=repo,
                    task=task,
                    state=state,
                    outbox=outbox,
                    worktree=worktree,
                    branch=branch,
                )

            row = state.get_step(repo_cfg.id, task.id, step.id)
            if row.status in {"succeeded", "skipped"}:
                if row.unit_name:
                    executor.cleanup(row.unit_name)
                continue

            if (
                row.status in {"needs_gpt", "failed"}
                and row.attempts >= step.max_attempts
            ):
                error = row.last_error or f"step {step.id} previously failed"
                changed = repo.changed_paths(worktree)
                bad = repo.validate_paths(changed, task.allowed_paths)
                _terminal_failure(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    task=task,
                    state=state,
                    outbox=outbox,
                    attempt=attempt,
                    branch=branch,
                    base_branch=base_branch,
                    error=error,
                    changed_paths=changed,
                    preserve_worktree_changes=not bool(bad),
                    out_of_scope_paths=bad,
                )
                return _publish_staged(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    repo=repo,
                    task=task,
                    state=state,
                    outbox=outbox,
                    worktree=worktree,
                    branch=branch,
                )

            for dep in step.depends_on:
                dep_row = state.get_step(repo_cfg.id, task.id, dep)
                if dep_row.status not in {"succeeded", "skipped"}:
                    error = (
                        f"step {step.id} blocked because dependency "
                        f"{dep} is {dep_row.status}"
                    )
                    state.mark_step_failed(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        None,
                        error,
                        status="needs_gpt",
                    )
                    _terminal_failure(
                        cfg=cfg,
                        repo_cfg=repo_cfg,
                        task=task,
                        state=state,
                        outbox=outbox,
                        attempt=attempt,
                        branch=branch,
                        base_branch=base_branch,
                        error=error,
                        changed_paths=repo.changed_paths(worktree),
                        preserve_worktree_changes=True,
                    )
                    return _publish_staged(
                        cfg=cfg,
                        repo_cfg=repo_cfg,
                        repo=repo,
                        task=task,
                        state=state,
                        outbox=outbox,
                        worktree=worktree,
                        branch=branch,
                    )

            if step.when_step is not None:
                source = state.get_step(
                    repo_cfg.id,
                    task.id,
                    step.when_step,
                )
                if source.exit_code not in step.when_exit_codes:
                    state.mark_step_skipped(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        (
                            f"condition not met: {step.when_step} "
                            f"exit_code={source.exit_code!r} not in "
                            f"{list(step.when_exit_codes)}"
                        ),
                    )
                    continue

            while True:
                row = state.get_step(repo_cfg.id, task.id, step.id)
                resume = row.status == "running"

                if resume:
                    if not executor.supports_reattach or not row.unit_name:
                        abandoned_owner = resources.owner(
                            repo_cfg.id,
                            task.id,
                            step.id,
                            max(1, row.attempts),
                        )
                        resources.release(
                            step.resource_group,
                            abandoned_owner,
                        )
                        error = (
                            f"step {step.id} execution handle cannot be "
                            "reattached; automatic retry is refused because "
                            "the prior process may still be running"
                        )
                        state.mark_step_failed(
                            repo_cfg.id,
                            task.id,
                            step.id,
                            row.exit_code,
                            error,
                            status="needs_gpt",
                        )
                        _terminal_failure(
                            cfg=cfg,
                            repo_cfg=repo_cfg,
                            task=task,
                            state=state,
                            outbox=outbox,
                            attempt=attempt,
                            branch=branch,
                            base_branch=base_branch,
                            error=error,
                            changed_paths=repo.changed_paths(worktree),
                            preserve_worktree_changes=True,
                        )
                        return _publish_staged(
                            cfg=cfg,
                            repo_cfg=repo_cfg,
                            repo=repo,
                            task=task,
                            state=state,
                            outbox=outbox,
                            worktree=worktree,
                            branch=branch,
                        )
                    step_attempt = row.attempts
                    unit_name = row.unit_name
                else:
                    if row.attempts >= step.max_attempts:
                        error = (
                            f"step {step.id} exhausted "
                            f"max_attempts={step.max_attempts}"
                        )
                        state.mark_step_failed(
                            repo_cfg.id,
                            task.id,
                            step.id,
                            row.exit_code,
                            error,
                            status="needs_gpt",
                        )
                        _terminal_failure(
                            cfg=cfg,
                            repo_cfg=repo_cfg,
                            task=task,
                            state=state,
                            outbox=outbox,
                            attempt=attempt,
                            branch=branch,
                            base_branch=base_branch,
                            error=error,
                            changed_paths=repo.changed_paths(worktree),
                            preserve_worktree_changes=True,
                        )
                        return _publish_staged(
                            cfg=cfg,
                            repo_cfg=repo_cfg,
                            repo=repo,
                            task=task,
                            state=state,
                            outbox=outbox,
                            worktree=worktree,
                            branch=branch,
                        )

                    step_attempt = row.attempts + 1
                    unit_name = executor.make_unit_name(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        step_attempt,
                    )
                resource_owner = resources.owner(
                    repo_cfg.id,
                    task.id,
                    step.id,
                    step_attempt,
                )
                if not resources.try_acquire(
                    step.resource_group,
                    resource_owner,
                ):
                    state.defer_running_plan(
                        repo_cfg.id,
                        task.id,
                        1,
                        (
                            f"resource group {step.resource_group!r} "
                            "is at capacity"
                        ),
                    )
                    _publish_lifecycle(
                        cfg=cfg,
                        repo_cfg=repo_cfg,
                        repo=repo,
                        task=task,
                        state=state,
                        stage="RESOURCE_WAIT",
                        detail=(
                            f"resource group {step.resource_group!r} "
                            "is at capacity"
                        ),
                        step_id=step.id,
                        attempt=step_attempt,
                    )
                    return WorkResult(
                        completed=False,
                        error=(
                            f"step {step.id} queued for resource group "
                            f"{step.resource_group}"
                        ),
                        branch=branch,
                    )

                if not resume:
                    state.mark_step_running(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        unit_name,
                    )

                attempt_root = _attempt_dir(
                    cfg,
                    repo_cfg.id,
                    task.id,
                    step.id,
                    step_attempt,
                )
                if not resume:
                    try:
                        _write_attempt_start(
                            attempt_root,
                            task,
                            step,
                            step_attempt,
                            unit_name,
                            preflight,
                        )
                    except Exception:
                        resources.release(
                            step.resource_group,
                            resource_owner,
                        )
                        raise

                _publish_lifecycle(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    repo=repo,
                    task=task,
                    state=state,
                    stage="DISPATCHED",
                    detail=f"step {step.id} acquired resource {step.resource_group}",
                    step_id=step.id,
                    attempt=step_attempt,
                )
                _publish_lifecycle(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    repo=repo,
                    task=task,
                    state=state,
                    stage="RUNNING",
                    detail=f"step {step.id} starting",
                    step_id=step.id,
                    attempt=step_attempt,
                )
                timeout_minutes = (
                    step.timeout_minutes
                    or task.timeout_minutes
                    or cfg.agent.timeout_minutes
                )
                health_monitor = None
                if step.health is not None:
                    def publish_health(snapshot):
                        status_payload = {
                            "schema": 1,
                            "task_id": task.id,
                            "task_hash": task.spec_hash,
                            "repo_id": repo_cfg.id,
                            "task_status": "running",
                            "lifecycle_stage": "RUNNING",
                            "execution_backend": cfg.execution.backend,
                            "result_branch": branch,
                            "status_branch": f"status/{task.id}",
                            "source_sha": task_row.source_sha,
                            "step": {
                                "id": step.id,
                                "attempt": step_attempt,
                                "status": "running",
                            },
                            "health": snapshot.to_dict(),
                            "updated_at": _utcnow(),
                        }
                        repo.publish_status(
                            task.id,
                            status_payload,
                            task_row.source_sha or base_ref,
                            cfg.controller.workspace_root / "status" / repo_cfg.id,
                        )

                    running_row = state.get_step(
                        repo_cfg.id, task.id, step.id
                    )
                    health_monitor = HealthMonitor(
                        worktree=worktree,
                        spec=step.health,
                        state=state,
                        repo_id=repo_cfg.id,
                        task_id=task.id,
                        step_id=step.id,
                        attempt_root=attempt_root,
                        started_at=running_row.started_at or 0.0,
                        publish_callback=publish_health,
                    )
                    health_monitor.start()
                try:
                    execution = executor.run_or_resume(
                        worktree=worktree,
                        step=step,
                        timeout_seconds=timeout_minutes * 60,
                        log_path=attempt_root / "stdout.log",
                        env_extra={
                            "SALAMANDA_REPO_ID": repo_cfg.id,
                            "SALAMANDA_TASK_ID": task.id,
                            "SALAMANDA_STEP_ID": step.id,
                            "SALAMANDA_STEP_ATTEMPT": str(step_attempt),
                        },
                        profile=profile,
                        unit_name=unit_name,
                        resume=resume,
                    )
                except ExecutionLost as exc:
                    resources.release(
                        step.resource_group,
                        resource_owner,
                    )
                    if (
                        step.idempotent
                        and step_attempt < step.max_attempts
                    ):
                        state.mark_step_pending(
                            repo_cfg.id,
                            task.id,
                            step.id,
                            str(exc),
                        )
                        continue
                    error = str(exc)
                    state.mark_step_failed(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        row.exit_code,
                        error,
                        status="needs_gpt",
                    )
                    _terminal_failure(
                        cfg=cfg,
                        repo_cfg=repo_cfg,
                        task=task,
                        state=state,
                        outbox=outbox,
                        attempt=attempt,
                        branch=branch,
                        base_branch=base_branch,
                        error=error,
                        changed_paths=repo.changed_paths(worktree),
                        preserve_worktree_changes=True,
                    )
                    return _publish_staged(
                        cfg=cfg,
                        repo_cfg=repo_cfg,
                        repo=repo,
                        task=task,
                        state=state,
                        outbox=outbox,
                        worktree=worktree,
                        branch=branch,
                    )
                except Exception as exc:
                    resources.release(
                        step.resource_group,
                        resource_owner,
                    )
                    error = (
                        f"step {step.id} executor failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    state.mark_step_failed(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        None,
                        error,
                        status="needs_gpt",
                    )
                    _terminal_failure(
                        cfg=cfg,
                        repo_cfg=repo_cfg,
                        task=task,
                        state=state,
                        outbox=outbox,
                        attempt=attempt,
                        branch=branch,
                        base_branch=base_branch,
                        error=error,
                        changed_paths=repo.changed_paths(worktree),
                        preserve_worktree_changes=True,
                    )
                    return _publish_staged(
                        cfg=cfg,
                        repo_cfg=repo_cfg,
                        repo=repo,
                        task=task,
                        state=state,
                        outbox=outbox,
                        worktree=worktree,
                        branch=branch,
                    )
                finally:
                    if health_monitor is not None:
                        health_monitor.stop()

                resources.release(
                    step.resource_group,
                    resource_owner,
                )

                successful = (
                    execution.returncode in step.success_exit_codes
                    and not execution.timed_out
                    and execution.result in {None, "success", "exit-code"}
                )

                if successful:
                    changed = repo.changed_paths(worktree)
                    bad = repo.validate_paths(
                        changed,
                        task.allowed_paths,
                    )
                    if bad:
                        error = (
                            f"step {step.id} changed paths outside allowed_paths: "
                            + ", ".join(bad)
                        )
                        state.mark_step_failed(
                            repo_cfg.id,
                            task.id,
                            step.id,
                            execution.returncode,
                            error,
                            status="needs_gpt",
                        )
                        _write_attempt_finish(
                            attempt_root,
                            execution,
                            "needs_gpt",
                        )
                        executor.cleanup(execution.unit_name)
                        _terminal_failure(
                            cfg=cfg,
                            repo_cfg=repo_cfg,
                            task=task,
                            state=state,
                            outbox=outbox,
                            attempt=attempt,
                            branch=branch,
                            base_branch=base_branch,
                            error=error,
                            changed_paths=changed,
                            preserve_worktree_changes=False,
                            out_of_scope_paths=bad,
                        )
                        return _publish_staged(
                            cfg=cfg,
                            repo_cfg=repo_cfg,
                            repo=repo,
                            task=task,
                            state=state,
                            outbox=outbox,
                            worktree=worktree,
                            branch=branch,
                        )

                    state.mark_step_succeeded(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        execution.returncode,
                    )
                    _write_attempt_finish(
                        attempt_root,
                        execution,
                        "succeeded",
                    )
                    executor.cleanup(execution.unit_name)
                    break

                error = (
                    f"step {step.id} exited {execution.returncode}"
                    f"{' after timeout' if execution.timed_out else ''}"
                    f" result={execution.result}; "
                    f"success_exit_codes={list(step.success_exit_codes)}; "
                    f"local_artifact={attempt_root}"
                )
                state.mark_step_failed(
                    repo_cfg.id,
                    task.id,
                    step.id,
                    execution.returncode,
                    error,
                )
                _write_attempt_finish(
                    attempt_root,
                    execution,
                    "failed",
                )
                executor.cleanup(execution.unit_name)

                latest = state.get_step(
                    repo_cfg.id,
                    task.id,
                    step.id,
                )
                if (
                    step.idempotent
                    and latest.attempts < step.max_attempts
                ):
                    state.mark_step_pending(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        error,
                    )
                    if step.retry_delay_seconds:
                        state.defer_running_plan(
                            repo_cfg.id,
                            task.id,
                            step.retry_delay_seconds,
                            (
                                f"step {step.id} scheduled retry after "
                                f"{step.retry_delay_seconds}s"
                            ),
                        )
                        return WorkResult(
                            completed=False,
                            error=(
                                f"step {step.id} retry deferred for "
                                f"{step.retry_delay_seconds}s"
                            ),
                            branch=branch,
                        )
                    continue

                state.mark_step_failed(
                    repo_cfg.id,
                    task.id,
                    step.id,
                    execution.returncode,
                    error,
                    status="needs_gpt",
                )
                changed = repo.changed_paths(worktree)
                bad = repo.validate_paths(
                    changed,
                    task.allowed_paths,
                )
                _terminal_failure(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    task=task,
                    state=state,
                    outbox=outbox,
                    attempt=attempt,
                    branch=branch,
                    base_branch=base_branch,
                    error=error,
                    changed_paths=changed,
                    preserve_worktree_changes=not bool(bad),
                    out_of_scope_paths=bad,
                )
                return _publish_staged(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    repo=repo,
                    task=task,
                    state=state,
                    outbox=outbox,
                    worktree=worktree,
                    branch=branch,
                )

        changed = repo.changed_paths(worktree)
        bad = repo.validate_paths(
            changed,
            task.allowed_paths,
        )
        if bad:
            raise RuntimeError(
                "step plan changed paths outside allowed_paths: "
                + ", ".join(bad)
            )
        repo.diff_check(worktree)

        tests_ok, test_log = _run_tests(
            worktree,
            task,
            cfg,
        )
        validation_dir = (
            cfg.controller.workspace_root
            / "artifacts"
            / repo_cfg.id
            / task.id
            / "validation"
        )
        validation_dir.mkdir(parents=True, exist_ok=True)
        (validation_dir / "stdout.log").write_text(
            test_log,
            encoding="utf-8",
        )
        if not tests_ok:
            raise RuntimeError(
                "validation commands failed; "
                f"local_artifact={validation_dir}"
            )

        _publish_lifecycle(
            cfg=cfg,
            repo_cfg=repo_cfg,
            repo=repo,
            task=task,
            state=state,
            stage="EVALUATING",
            detail="running task evaluators",
        )
        evaluation_report = run_evaluators(
            worktree,
            task.evaluators,
        )
        if evaluation_report.verdict == "FAIL":
            failed = [
                item.id
                for item in evaluation_report.results
                if item.severity == "error"
                and item.status in {"FAIL", "UNKNOWN"}
            ]
            raise RuntimeError(
                "evaluation failed: "
                + (
                    ", ".join(failed)
                    if failed
                    else "required evaluator failed"
                )
            )

        result_status = (
            "completed_with_warnings"
            if evaluation_report.verdict == "WARN"
            else "completed"
        )
        steps = _step_payload(
            state,
            repo_cfg.id,
            task.id,
        )
        result_payload = {
            "schema": 3,
            "task_id": task.id,
            "task_hash": task.spec_hash,
            "repo_id": repo_cfg.id,
            "execution_mode": "steps",
            "execution_backend": cfg.execution.backend,
            "status": result_status,
            "attempt": attempt,
            "completed_at": _utcnow(),
            "branch": branch,
            "base_branch": base_branch,
            "source_sha": task_row.source_sha,
            "status_branch": f"status/{task.id}",
            "changed_paths": changed,
            "steps": steps,
            "tests": list(task.test_commands),
            "evaluation": evaluation_report.to_dict(),
        }
        summary = _summary_text(
            task,
            repo_cfg.id,
            result_status,
            evaluation_report,
            steps,
        )
        _stage_publication(
            cfg=cfg,
            repo_cfg=repo_cfg,
            task=task,
            state=state,
            outbox=outbox,
            final_status=result_status,
            payload=result_payload,
            summary=summary,
            commit_message=task.commit_message,
            preserve_worktree_changes=True,
        )
        return _publish_staged(
            cfg=cfg,
            repo_cfg=repo_cfg,
            repo=repo,
            task=task,
            state=state,
            outbox=outbox,
            worktree=worktree,
            branch=branch,
        )

    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        changed = repo.changed_paths(worktree)
        bad = repo.validate_paths(
            changed,
            task.allowed_paths,
        )
        _terminal_failure(
            cfg=cfg,
            repo_cfg=repo_cfg,
            task=task,
            state=state,
            outbox=outbox,
            attempt=attempt,
            branch=branch,
            base_branch=base_branch,
            error=error,
            changed_paths=changed,
            preserve_worktree_changes=not bool(bad),
            out_of_scope_paths=bad,
        )
        return _publish_staged(
            cfg=cfg,
            repo_cfg=repo_cfg,
            repo=repo,
            task=task,
            state=state,
            outbox=outbox,
            worktree=worktree,
            branch=branch,
        )
