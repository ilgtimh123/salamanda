from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .config import Config, RepoConfig
from .evaluation import EvaluationReport, render_summary, run_evaluators
from .executor import DirectExecutor
from .gitops import GitRepo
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


def execute_plan_task(
    cfg: Config,
    repo_cfg: RepoConfig,
    repo: GitRepo,
    task: TaskSpec,
    state: StateDB,
    attempts_before: int,
) -> WorkResult:
    attempt = state.mark_running(repo_cfg.id, task.id)
    base_branch = task.base_branch or repo_cfg.branch
    run_root = cfg.controller.workspace_root / "runs" / repo_cfg.id
    artifact_root = cfg.controller.workspace_root / "artifacts" / repo_cfg.id / task.id
    branch = task.result_branch
    worktree: Path | None = None
    evaluation_report: EvaluationReport | None = None

    try:
        worktree = repo.prepare_task_worktree(task.id, branch, base_branch, run_root)
        executor = DirectExecutor()
        ordered = _topological_steps(task)

        for step in ordered:
            row = state.get_step(repo_cfg.id, task.id, step.id)
            if row.status == "succeeded":
                continue
            if row.status == "running":
                if not step.idempotent:
                    error = (
                        f"step {step.id} was running when controller restarted and is not idempotent"
                    )
                    state.mark_step_failed(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        row.exit_code,
                        error,
                        status="needs_gpt",
                    )
                    state.mark_needs_gpt(repo_cfg.id, task.id, error)
                    return WorkResult(completed=False, error=error, branch=branch)
                state.mark_step_pending(
                    repo_cfg.id,
                    task.id,
                    step.id,
                    "controller restarted; direct backend cannot reattach, safe retry allowed",
                )
                row = state.get_step(repo_cfg.id, task.id, step.id)

            for dep in step.depends_on:
                dep_row = state.get_step(repo_cfg.id, task.id, dep)
                if dep_row.status != "succeeded":
                    raise RuntimeError(
                        f"step {step.id} blocked because dependency {dep} is {dep_row.status}"
                    )

            while True:
                row = state.get_step(repo_cfg.id, task.id, step.id)
                if row.attempts >= step.max_attempts:
                    raise RuntimeError(
                        f"step {step.id} exhausted max_attempts={step.max_attempts}"
                    )
                step_attempt = state.mark_step_running(
                    repo_cfg.id, task.id, step.id
                )
                log_path = (
                    artifact_root
                    / step.id
                    / f"attempt-{step_attempt}"
                    / "stdout.log"
                )
                timeout_minutes = (
                    step.timeout_minutes
                    or task.timeout_minutes
                    or cfg.agent.timeout_minutes
                )
                result = executor.run(
                    worktree=worktree,
                    step=step,
                    timeout_seconds=timeout_minutes * 60,
                    log_path=log_path,
                    env_extra={
                        "SALAMANDA_REPO_ID": repo_cfg.id,
                        "SALAMANDA_TASK_ID": task.id,
                        "SALAMANDA_STEP_ID": step.id,
                        "SALAMANDA_STEP_ATTEMPT": str(step_attempt),
                    },
                )
                if result.returncode == 0 and not result.timed_out:
                    state.mark_step_succeeded(
                        repo_cfg.id, task.id, step.id, result.returncode
                    )
                    break

                error = (
                    f"step {step.id} exited {result.returncode}"
                    f"{' after timeout' if result.timed_out else ''}\n"
                    f"{result.output_tail[-12000:]}"
                )
                state.mark_step_failed(
                    repo_cfg.id,
                    task.id,
                    step.id,
                    result.returncode,
                    error,
                )
                latest = state.get_step(repo_cfg.id, task.id, step.id)
                can_retry = step.idempotent and latest.attempts < step.max_attempts
                if can_retry:
                    state.mark_step_pending(
                        repo_cfg.id, task.id, step.id, error
                    )
                    continue
                if not step.idempotent and latest.attempts < step.max_attempts:
                    state.mark_step_failed(
                        repo_cfg.id,
                        task.id,
                        step.id,
                        result.returncode,
                        error,
                        status="needs_gpt",
                    )
                    state.mark_needs_gpt(repo_cfg.id, task.id, error)
                    return WorkResult(completed=False, error=error, branch=branch)
                raise RuntimeError(error)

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
        error = f"{type(exc).__name__}: {exc}"
        row = state.get_task(repo_cfg.id, task.id)
        if row.status != "needs_gpt":
            delays = cfg.controller.retry_backoff_seconds
            retry_after = None
            if attempt < cfg.controller.max_attempts:
                retry_after = (
                    delays[min(attempt - 1, len(delays) - 1)]
                    if delays
                    else 300
                )
            state.mark_failed(repo_cfg.id, task.id, error, retry_after)
        return WorkResult(completed=False, error=error, branch=branch)
