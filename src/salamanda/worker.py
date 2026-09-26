from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import os
import subprocess

from .agent import CommandAgent
from .config import Config, RepoConfig
from .evaluation import EvaluationReport, render_summary, run_evaluators
from .gitops import GitRepo
from .runtime_context import ContextSelection, select_runtime_context
from .state import StateDB
from .task import TaskSpec


@dataclass(frozen=True)
class WorkResult:
    completed: bool
    error: str | None = None
    branch: str | None = None
    commit: str | None = None


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _env_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _safe_test_command(command: str, prefixes: tuple[str, ...]) -> bool:
    stripped = command.strip()
    if any(ch in stripped for ch in ("\n", "\r", "\x00", ";", "&", "|", ">", "<", "`", "$")):
        return False
    return any(stripped == p.strip() or stripped.startswith(p) for p in prefixes)


def _run_tests(worktree: Path, task: TaskSpec, cfg: Config) -> tuple[bool, str]:
    if not task.test_commands:
        return True, "No test commands requested."
    if not cfg.controller.allow_task_test_commands:
        return False, "Task-provided test commands are disabled by controller config."

    logs: list[str] = []
    for command in task.test_commands:
        if not _safe_test_command(command, cfg.controller.allowed_test_prefixes):
            return False, f"Rejected test command outside allowlist: {command}"
        proc = subprocess.run(
            ["bash", "-lc", command],
            cwd=worktree,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=max(60, (task.timeout_minutes or cfg.agent.timeout_minutes) * 60),
        )
        logs.append(f"$ {command}\n{proc.stdout[-20000:]}")
        if proc.returncode != 0:
            return False, "\n\n".join(logs)
    return True, "\n\n".join(logs)


def _previous_error_context(
    repo: RepoConfig,
    task: TaskSpec,
    previous_error: str | None,
    *,
    enabled: bool,
) -> ContextSelection | None:
    if previous_error is None:
        return None
    return select_runtime_context(
        previous_error,
        f"runtime://state/{repo.id}/{task.id}/previous_error",
        enabled=enabled,
    )


def _build_prompt(
    repo: RepoConfig,
    task: TaskSpec,
    attempt: int,
    previous_error: str | None,
    *,
    context_efficiency_enabled: bool = False,
) -> str:
    selection = _previous_error_context(
        repo,
        task,
        previous_error,
        enabled=context_efficiency_enabled,
    )
    if selection is None:
        prev = "None"
        provenance = ""
    else:
        prev = selection.text
        provenance = (
            "\n[retry-context provenance: "
            f"reason={selection.reason}; raw_locator={selection.raw_locator}; "
            f"raw_sha256={selection.raw_sha256}; "
            f"raw_est_tokens={selection.raw_estimated_tokens}; "
            f"selected_est_tokens={selection.selected_estimated_tokens}]"
        )
    return f"""You are the implementation worker for repository {repo.id}.

Task ID: {task.id}
Attempt: {attempt}
Base branch: {task.base_branch or repo.branch}
Result branch: {task.result_branch}
Allowed paths: {', '.join(task.allowed_paths)}

HARD RULES:
- Work only inside the current repository workspace.
- Do not run git push, git force-push, git reset --hard, or modify git remotes. The controller owns Git synchronization.
- Do not read credentials, ~/.ssh, browser data, environment secrets, or files outside this workspace.
- Modify only paths allowed by the task. The controller will reject out-of-scope changes.
- Finish the implementation in the working tree; do not merely explain what should be done.
- Leave the working tree ready for deterministic validation. The controller owns tests, evaluators, commit and push.

Previous attempt error (if any):
{prev}{provenance}

TASK:
{task.body}
"""


def _write_summary(
    worktree: Path,
    task: TaskSpec,
    repo_id: str,
    status: str,
    report: EvaluationReport,
) -> Path:
    path = worktree / ".agent" / "results" / f"{task.id}.summary.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_summary(task.id, repo_id, status, report, list(task.test_commands)),
        encoding="utf-8",
    )
    return path


def execute_task(
    cfg: Config,
    repo_cfg: RepoConfig,
    repo: GitRepo,
    task: TaskSpec,
    state: StateDB,
    attempts_before: int,
) -> WorkResult:
    current = state.get_task(repo_cfg.id, task.id)
    attempt = (
        max(1, current.attempts, attempts_before)
        if current.status == "running"
        else state.mark_running(repo_cfg.id, task.id)
    )
    base_branch = task.base_branch or repo_cfg.branch
    run_root = cfg.controller.workspace_root / "runs" / repo_cfg.id
    branch = task.result_branch
    worktree: Path | None = None
    evaluation_report: EvaluationReport | None = None

    try:
        worktree = repo.prepare_task_worktree(task.id, branch, base_branch, run_root)
        command = repo_cfg.agent_command or cfg.agent.command
        agent = CommandAgent(command, cfg.agent.max_output_bytes)
        timeout_minutes = task.timeout_minutes or cfg.agent.timeout_minutes
        prompt = _build_prompt(
            repo_cfg,
            task,
            attempt,
            state.get_task(repo_cfg.id, task.id).last_error,
            context_efficiency_enabled=_env_enabled("SALAMANDA_CONTEXT_EFFICIENCY"),
        )
        result = agent.run(
            worktree=worktree,
            prompt=prompt,
            timeout_seconds=timeout_minutes * 60,
            env_extra={
                "SALAMANDA_REPO_ID": repo_cfg.id,
                "SALAMANDA_TASK_ID": task.id,
                "SALAMANDA_TASK_FILE": str(task.source_path),
                "SALAMANDA_RESULT_BRANCH": branch,
            },
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"agent exited {result.returncode}"
                f"{' (timeout)' if result.timed_out else ''}\n"
                f"{result.output[-12000:]}"
            )

        changed = repo.changed_paths(worktree)
        bad = repo.validate_paths(changed, task.allowed_paths)
        if bad:
            raise RuntimeError("agent changed paths outside allowed_paths: " + ", ".join(bad))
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
                "evaluation failed: " + (", ".join(failed) if failed else "required evaluator failed")
            )

        result_status = (
            "completed_with_warnings"
            if evaluation_report.verdict == "WARN"
            else "completed"
        )
        result_payload = {
            "schema": 2,
            "task_id": task.id,
            "task_hash": task.spec_hash,
            "repo_id": repo_cfg.id,
            "status": result_status,
            "attempt": attempt,
            "completed_at": _utcnow(),
            "branch": branch,
            "base_branch": base_branch,
            "changed_paths": changed,
            "tests": list(task.test_commands),
            "evaluation": evaluation_report.to_dict(),
            "agent_output_tail": result.output[-8000:],
        }
        repo.write_result(worktree, task.id, result_payload)
        _write_summary(worktree, task, repo_cfg.id, result_status, evaluation_report)

        final_changed = repo.changed_paths(worktree)
        bad = repo.validate_paths(final_changed, task.allowed_paths)
        if bad:
            raise RuntimeError("pre-commit scope validation failed: " + ", ".join(bad))
        commit = repo.commit_and_push(worktree, branch, task.commit_message)
        state.mark_completed(repo_cfg.id, task.id, branch)
        return WorkResult(completed=True, branch=branch, commit=commit)

    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        if worktree and (worktree / ".git").exists():
            try:
                changed = repo.changed_paths(worktree)
                bad = repo.validate_paths(changed, task.allowed_paths)
                payload = {
                    "schema": 2,
                    "task_id": task.id,
                    "task_hash": task.spec_hash,
                    "repo_id": repo_cfg.id,
                    "status": "failed_attempt",
                    "attempt": attempt,
                    "failed_at": _utcnow(),
                    "branch": branch,
                    "error": error[-16000:],
                    "changed_paths": changed,
                    "out_of_scope_paths": bad,
                    "evaluation": evaluation_report.to_dict() if evaluation_report else None,
                }
                repo.write_result(worktree, task.id, payload)
                if evaluation_report is not None:
                    _write_summary(
                        worktree,
                        task,
                        repo_cfg.id,
                        "failed_attempt",
                        evaluation_report,
                    )
                if bad:
                    for path in bad:
                        subprocess.run(
                            ["git", "restore", "--staged", "--worktree", "--", path],
                            cwd=worktree,
                        )
                        p = worktree / path
                        if (
                            p.exists()
                            and p.is_file()
                            and subprocess.run(
                                ["git", "ls-files", "--error-unmatch", path],
                                cwd=worktree,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            ).returncode
                            != 0
                        ):
                            p.unlink(missing_ok=True)
                repo.commit_and_push(
                    worktree,
                    branch,
                    f"agent({task.id}): checkpoint attempt {attempt}",
                )
            except Exception:
                pass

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
