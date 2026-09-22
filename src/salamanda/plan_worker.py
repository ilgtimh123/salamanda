from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
import time

from .config import Config, RepoConfig
from .evaluation import EvaluationReport, render_summary, run_evaluators
from .executor import ExecutionLost, build_executor
from .gitops import GitRepo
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
        ready = sorted(
            step_id
            for step_id in remaining
            if set(by_id[step_id].depends_on) <= completed
        )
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
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "task_id": task.id,
        "task_hash": task.spec_hash,
        "step_id": step.id,
        "attempt": attempt,
        "argv": list(step.argv),
        "cwd": step.cwd,
        "profile": step.profile,
        "resource_group": step.resource_group,
        "idempotent": step.idempotent,
        "unit_name": unit_name,
        "started_at": _utcnow(),
    }
    (root / "plan.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / "status").write_text("running\n", encoding="utf-8")


def _write_attempt_finish(root: Path, result, status: str) -> None:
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


def _write_summary(
    worktree: Path,
    task: TaskSpec,
    repo_id: str,
    status: str,
    report: EvaluationReport,
    step_rows: list[dict],
) -> None:
    path = worktree / ".agent" / "results" / f"{task.id}.summary.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = render_summary(task.id, repo_id, status, report, list(task.test_commands))
    text += "\n## Execution steps\n\n"
    text += "| Step | Status | Attempts | Exit |\n|---|---|---:|---:|\n"
    for row in step_rows:
        exit_value = "" if row["exit_code"] is None else str(row["exit_code"])
        text += (
            f"| `{row['step_id']}` | **{row['status']}** | "
            f"{row['attempts']} | {exit_value} |\n"
        )
    path.write_text(text, encoding="utf-8")


def _terminal_step_failure(
    state: StateDB,
    repo_id: str,
    task_id: str,
    step: StepSpec,
    exit_code: int | None,
    error: str,
) -> WorkResult:
    state.mark_step_failed(
        repo_id,
        task_id,
        step.id,
        exit_code,
        error,
        status="needs_gpt",
    )
    state.mark_needs_gpt(repo_id, task_id, error)
    return WorkResult(completed=False, error=error)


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
    if task_row.status == "running":
        attempt = max(1, task_row.attempts)
    else:
        attempt = state.mark_running(repo_cfg.id, task.id)

    base_branch = task.base_branch or repo_cfg.branch
    run_root = cfg.controller.workspace_root / "runs" / repo_cfg.id
    branch = task.result_branch
    worktree: Path | None = None
    evaluation_report: EvaluationReport | None = None
    executor = build_executor(cfg.execution)

    try:
        worktree = repo.prepare_task_worktree(task.id, branch, base_branch, run_root)
        ordered = _topological_steps(task)

        for step in ordered:
            try:
                profile = cfg.profile(step.profile)
            except KeyError:
                error = f"step {step.id} references unknown runtime profile {step.profile!r}"
                state.mark_needs_gpt(repo_cfg.id, task.id, error)
                return WorkResult(completed=False, error=error, branch=branch)

            row = state.get_step(repo_cfg.id, task.id, step.id)
            if row.status == "succeeded":
                if row.unit_name:
                    executor.cleanup(row.unit_name)
                continue
            if row.status in {"needs_gpt", "failed"} and row.attempts >= step.max_attempts:
                error = row.last_error or f"step {step.id} previously failed"
                state.mark_needs_gpt(repo_cfg.id, task.id, error)
                return WorkResult(completed=False, error=error, branch=branch)

            for dep in step.depends_on:
                dep_row = state.get_step(repo_cfg.id, task.id, dep)
                if dep_row.status != "succeeded":
                    error = (
                        f"step {step.id} blocked because dependency {dep} "
                        f"is {dep_row.status}"
                    )
                    state.mark_needs_gpt(repo_cfg.id, task.id, error)
                    return WorkResult(completed=False, error=error, branch=branch)

            while True:
                row = state.get_step(repo_cfg.id, task.id, step.id)
                resume = row.status == "running"

                if resume:
                    if not executor.supports_reattach or not row.unit_name:
                        if step.idempotent and row.attempts < step.max_attempts:
                            state.mark_step_pending(
                                repo_cfg.id,
                                task.id,
                                step.id,
                                "execution handle lost; safe retry permitted",
                            )
                            continue
                        error = (
                            f"step {step.id} execution handle was lost and "
                            f"the step is not safely retryable"
                        )
                        result = _terminal_step_failure(
                            state,
                            repo_cfg.id,
                            task.id,
                            step,
                            row.exit_code,
                            error,
                        )
                        return WorkResult(
                            completed=result.completed,
                            error=result.error,
                            branch=branch,
                        )
                    step_attempt = row.attempts
                    unit_name = row.unit_name
                else:
                    if row.attempts >= step.max_attempts:
                        error = (
                            f"step {step.id} exhausted max_attempts="
                            f"{step.max_attempts}"
                        )
                        result = _terminal_step_failure(
                            state,
                            repo_cfg.id,
                            task.id,
                            step,
                            row.exit_code,
                            error,
                        )
                        return WorkResult(
                            completed=result.completed,
                            error=result.error,
                            branch=branch,
                        )
                    step_attempt = row.attempts + 1
                    unit_name = executor.make_unit_name(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        step_attempt,
                    )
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
                    _write_attempt_start(
                        attempt_root,
                        task,
                        step,
                        step_attempt,
                        unit_name,
                    )

                timeout_minutes = (
                    step.timeout_minutes
                    or task.timeout_minutes
                    or cfg.agent.timeout_minutes
                )
                try:
                    with resources.acquire(step.resource_group):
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
                    if step.idempotent and row.attempts < step.max_attempts:
                        state.mark_step_pending(
                            repo_cfg.id,
                            task.id,
                            step.id,
                            str(exc),
                        )
                        continue
                    error = str(exc)
                    result = _terminal_step_failure(
                        state,
                        repo_cfg.id,
                        task.id,
                        step,
                        row.exit_code,
                        error,
                    )
                    return WorkResult(
                        completed=result.completed,
                        error=result.error,
                        branch=branch,
                    )

                successful = (
                    execution.returncode == 0
                    and not execution.timed_out
                    and execution.result in {None, "success"}
                )
                if successful:
                    # Persist success before deleting the systemd evidence.
                    state.mark_step_succeeded(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        execution.returncode,
                    )
                    _write_attempt_finish(attempt_root, execution, "succeeded")
                    executor.cleanup(execution.unit_name)
                    break

                error = (
                    f"step {step.id} exited {execution.returncode}"
                    f"{' after timeout' if execution.timed_out else ''}"
                    f" result={execution.result}\n"
                    f"{execution.output_tail[-12000:]}"
                )
                state.mark_step_failed(
                    repo_cfg.id,
                    task.id,
                    step.id,
                    execution.returncode,
                    error,
                )
                _write_attempt_finish(attempt_root, execution, "failed")
                executor.cleanup(execution.unit_name)

                latest = state.get_step(repo_cfg.id, task.id, step.id)
                if step.idempotent and latest.attempts < step.max_attempts:
                    if step.retry_delay_seconds:
                        time.sleep(step.retry_delay_seconds)
                    state.mark_step_pending(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        error,
                    )
                    continue

                result = _terminal_step_failure(
                    state,
                    repo_cfg.id,
                    task.id,
                    step,
                    execution.returncode,
                    error,
                )
                return WorkResult(
                    completed=result.completed,
                    error=result.error,
                    branch=branch,
                )

        changed = repo.changed_paths(worktree)
        bad = repo.validate_paths(changed, task.allowed_paths)
        if bad:
            raise RuntimeError(
                "step plan changed paths outside allowed_paths: " + ", ".join(bad)
            )
        repo.diff_check(worktree)

        tests_ok, test_log = _run_tests(worktree, task, cfg)
        if not tests_ok:
            raise RuntimeError("validation failed\n" + test_log[-16000:])

        evaluation_report = run_evaluators(worktree, task.evaluators)
        if evaluation_report.verdict == "FAIL":
            failed = [
                item.id
                for item in evaluation_report.results
                if item.severity == "error" and item.status in {"FAIL", "UNKNOWN"}
            ]
            raise RuntimeError(
                "evaluation failed: "
                + (", ".join(failed) if failed else "required evaluator failed")
            )

        result_status = (
            "completed_with_warnings"
            if evaluation_report.verdict == "WARN"
            else "completed"
        )
        rows = state.list_steps(repo_cfg.id, task.id)
        step_payload = [
            {
                "step_id": row.step_id,
                "status": row.status,
                "attempts": row.attempts,
                "unit_name": row.unit_name,
                "exit_code": row.exit_code,
                "last_error": row.last_error,
            }
            for row in rows
        ]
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
            "changed_paths": changed,
            "steps": step_payload,
            "tests": list(task.test_commands),
            "evaluation": evaluation_report.to_dict(),
        }
        repo.write_result(worktree, task.id, result_payload)
        _write_summary(
            worktree,
            task,
            repo_cfg.id,
            result_status,
            evaluation_report,
            step_payload,
        )

        final_changed = repo.changed_paths(worktree)
        bad = repo.validate_paths(final_changed, task.allowed_paths)
        if bad:
            raise RuntimeError(
                "pre-commit scope validation failed: " + ", ".join(bad)
            )
        commit = repo.commit_and_push(worktree, branch, task.commit_message)
        state.mark_completed(repo_cfg.id, task.id, branch)
        return WorkResult(completed=True, branch=branch, commit=commit)

    except Exception as exc:
        # Deterministic step plans do not blindly retry whole tasks. A failed
        # verifier/preflight needs GPT to inspect evidence and issue a new task.
        error = f"{type(exc).__name__}: {exc}"
        state.mark_needs_gpt(repo_cfg.id, task.id, error)
        return WorkResult(completed=False, error=error, branch=branch)
