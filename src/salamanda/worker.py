from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import shlex
import subprocess
import traceback

from .agent import CommandAgent
from .config import Config, RepoConfig
from .gitops import GitRepo, GitError, run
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
            ["bash", "-lc", command], cwd=worktree, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=max(60, (task.timeout_minutes or cfg.agent.timeout_minutes) * 60),
        )
        logs.append(f"$ {command}\n{proc.stdout[-20000:]}")
        if proc.returncode != 0:
            return False, "\n\n".join(logs)
    return True, "\n\n".join(logs)


def _build_prompt(repo: RepoConfig, task: TaskSpec, attempt: int, previous_error: str | None) -> str:
    prev = previous_error or "None"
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
- Leave the working tree ready for validation. The controller will run tests and commit/push.

Previous attempt error (if any):
{prev}

TASK:
{task.body}
"""


def execute_task(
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
    branch = task.result_branch
    worktree: Path | None = None

    try:
        worktree = repo.prepare_task_worktree(task.id, branch, base_branch, run_root)
        command = repo_cfg.agent_command or cfg.agent.command
        agent = CommandAgent(command, cfg.agent.max_output_bytes)
        timeout_minutes = task.timeout_minutes or cfg.agent.timeout_minutes
        prompt = _build_prompt(repo_cfg, task, attempt, state.get_task(repo_cfg.id, task.id).last_error)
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
            raise RuntimeError(f"agent exited {result.returncode}{' (timeout)' if result.timed_out else ''}\n{result.output[-12000:]}")

        changed = repo.changed_paths(worktree)
        bad = repo.validate_paths(changed, task.allowed_paths)
        if bad:
            raise RuntimeError("agent changed paths outside allowed_paths: " + ", ".join(bad))
        repo.diff_check(worktree)

        tests_ok, test_log = _run_tests(worktree, task, cfg)
        if not tests_ok:
            raise RuntimeError("validation failed\n" + test_log[-16000:])

        result_payload = {
            "schema": 1,
            "task_id": task.id,
            "repo_id": repo_cfg.id,
            "status": "completed",
            "attempt": attempt,
            "completed_at": _utcnow(),
            "branch": branch,
            "base_branch": base_branch,
            "changed_paths": changed,
            "tests": list(task.test_commands),
            "agent_output_tail": result.output[-8000:],
        }
        repo.write_result(worktree, task.id, result_payload)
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
                    "schema": 1,
                    "task_id": task.id,
                    "repo_id": repo_cfg.id,
                    "status": "failed_attempt",
                    "attempt": attempt,
                    "failed_at": _utcnow(),
                    "branch": branch,
                    "error": error[-16000:],
                    "changed_paths": changed,
                    "out_of_scope_paths": bad,
                }
                repo.write_result(worktree, task.id, payload)
                if bad:
                    for path in bad:
                        subprocess.run(["git", "restore", "--staged", "--worktree", "--", path], cwd=worktree)
                        p = worktree / path
                        if p.exists() and p.is_file() and subprocess.run(["git", "ls-files", "--error-unmatch", path], cwd=worktree, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
                            p.unlink(missing_ok=True)
                repo.commit_and_push(worktree, branch, f"agent({task.id}): checkpoint attempt {attempt}")
            except Exception:
                pass

        delays = cfg.controller.retry_backoff_seconds
        retry_after = None
        if attempt < cfg.controller.max_attempts:
            retry_after = delays[min(attempt - 1, len(delays) - 1)] if delays else 300
        state.mark_failed(repo_cfg.id, task.id, error, retry_after)
        return WorkResult(completed=False, error=error, branch=branch)
