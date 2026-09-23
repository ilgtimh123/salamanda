from __future__ import annotations

from pathlib import Path
import fnmatch
import json
import os
import shutil
import subprocess


class GitError(RuntimeError):
    pass


def run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 120, input_text: str | None = None) -> str:
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        env=os.environ.copy(),
    )
    if proc.returncode != 0:
        raise GitError(f"command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stdout[-12000:]}")
    return proc.stdout


class GitRepo:
    def __init__(self, root: Path, url: str, branch: str, fetch_timeout: int = 120):
        self.root = root
        self.url = url
        self.branch = branch
        self.fetch_timeout = fetch_timeout

    def ensure_clone(self) -> None:
        if (self.root / ".git").exists():
            self.reconfigure_origin()
            return
        if self.root.exists() and any(self.root.iterdir()):
            raise GitError(f"workspace exists but is not a git clone: {self.root}")
        self.root.parent.mkdir(parents=True, exist_ok=True)
        run(
            ["git", "clone", "--filter=blob:none", "--no-tags", "--branch", self.branch, self.url, str(self.root)],
            timeout=max(self.fetch_timeout, 600),
        )
        self._ensure_identity(self.root)

    def reconfigure_origin(self) -> None:
        """Make an existing clone match the registry URL before any fetch.

        Repository Manager permits an existing ID to be pointed at another
        repository. Reusing the old directory without updating origin would
        silently execute the old repository while the UI reports the new URL.
        """
        if not (self.root / ".git").exists():
            return
        current = run(["git", "remote", "get-url", "origin"], cwd=self.root).strip()
        if current != self.url:
            run(["git", "remote", "set-url", "origin", self.url], cwd=self.root)

    def _ensure_identity(self, cwd: Path) -> None:
        try:
            run(["git", "config", "user.name"], cwd=cwd)
        except GitError:
            run(["git", "config", "user.name", "Salamanda Agent"], cwd=cwd)
        try:
            run(["git", "config", "user.email"], cwd=cwd)
        except GitError:
            run(["git", "config", "user.email", "salamanda-agent@localhost"], cwd=cwd)

    def fetch_and_ff(self) -> str:
        self.ensure_clone()
        run(["git", "fetch", "--quiet", "--prune", "--no-tags", "origin", self.branch], cwd=self.root, timeout=self.fetch_timeout)
        run(["git", "checkout", "--quiet", self.branch], cwd=self.root)
        run(["git", "reset", "--hard", f"origin/{self.branch}"], cwd=self.root)
        run(["git", "clean", "-fd", "--exclude=.agent/local/"], cwd=self.root)
        return run(["git", "rev-parse", f"origin/{self.branch}"], cwd=self.root).strip()

    def prepare_task_worktree(self, task_id: str, result_branch: str, base_ref: str, run_root: Path) -> Path:
        self.ensure_clone()
        run_root.mkdir(parents=True, exist_ok=True)
        worktree = run_root / task_id
        run(["git", "fetch", "--quiet", "--prune", "origin"], cwd=self.root, timeout=self.fetch_timeout)
        run(["git", "worktree", "prune"], cwd=self.root)

        if (worktree / ".git").exists():
            self._ensure_identity(worktree)
            return worktree
        if worktree.exists():
            shutil.rmtree(worktree)

        local_exists = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{result_branch}"], cwd=self.root
        ).returncode == 0
        remote_exists = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{result_branch}"], cwd=self.root
        ).returncode == 0

        if local_exists:
            run(["git", "worktree", "add", "--force", str(worktree), result_branch], cwd=self.root)
        elif remote_exists:
            run(["git", "worktree", "add", "-b", result_branch, str(worktree), f"origin/{result_branch}"], cwd=self.root)
        else:
            is_sha = (
                len(base_ref) == 40
                and all(ch in "0123456789abcdefABCDEF" for ch in base_ref)
            )
            start_ref = base_ref if is_sha else f"origin/{base_ref}"
            run(
                ["git", "worktree", "add", "-b", result_branch, str(worktree), start_ref],
                cwd=self.root,
            )
        self._ensure_identity(worktree)
        return worktree

    @staticmethod
    def changed_paths(worktree: Path) -> list[str]:
        out = run(["git", "status", "--porcelain", "-z", "--untracked-files=all"], cwd=worktree)
        if not out:
            return []
        parts = out.split("\0")
        paths: list[str] = []
        i = 0
        while i < len(parts):
            entry = parts[i]
            if not entry:
                i += 1
                continue
            code = entry[:2]
            path = entry[3:]
            candidates = [path]
            if code[0] in {"R", "C"} or code[1] in {"R", "C"}:
                if i + 1 < len(parts) and parts[i + 1]:
                    # porcelain -z reports the destination in the first entry
                    # and the source as the following NUL-delimited path. Both
                    # must be scope-checked.
                    candidates.append(parts[i + 1])
                    i += 1
            for candidate in candidates:
                if not (
                    candidate == ".agent/local"
                    or candidate.startswith(".agent/local/")
                ):
                    paths.append(candidate)
            i += 1
        return sorted(set(paths))

    @staticmethod
    def validate_paths(paths: list[str], allowed_patterns: tuple[str, ...]) -> list[str]:
        bad = []
        for path in paths:
            if path.startswith(".git/") or path == ".git":
                bad.append(path)
                continue
            if path.startswith(".agent/results/"):
                continue
            if not any(fnmatch.fnmatch(path, pat) for pat in allowed_patterns):
                bad.append(path)
        return bad

    @staticmethod
    def diff_check(worktree: Path) -> None:
        run(["git", "diff", "--check"], cwd=worktree)

    @staticmethod
    def reset_worktree(worktree: Path) -> None:
        """Discard task-produced changes before publishing a failure manifest."""
        run(["git", "reset", "--hard", "HEAD"], cwd=worktree)
        run(
            ["git", "clean", "-fd", "--exclude=.agent/local/"],
            cwd=worktree,
        )

    @staticmethod
    def commit_and_push(worktree: Path, branch: str, message: str) -> str:
        run(
            ["git", "add", "-A", "--", ".", ":(exclude).agent/local/**"],
            cwd=worktree,
        )
        staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=worktree).returncode != 0
        if staged:
            run(["git", "commit", "-m", message], cwd=worktree, timeout=180)
        sha = run(["git", "rev-parse", "HEAD"], cwd=worktree).strip()
        run(["git", "push", "--set-upstream", "origin", f"HEAD:{branch}"], cwd=worktree, timeout=600)
        return sha

    def publish_status(
        self,
        task_id: str,
        payload: dict,
        base_ref: str,
        status_root: Path,
    ) -> str:
        branch = f"status/{task_id}"
        clone = status_root / task_id
        status_root.mkdir(parents=True, exist_ok=True)
        status_timeout = min(30, max(5, self.fetch_timeout))

        if not (clone / ".git").exists():
            if clone.exists():
                shutil.rmtree(clone)
            run(
                [
                    "git",
                    "clone",
                    "--filter=blob:none",
                    "--no-tags",
                    self.url,
                    str(clone),
                ],
                timeout=status_timeout,
            )
            self._ensure_identity(clone)

        run(
            ["git", "fetch", "--quiet", "--prune", "--no-tags", "origin"],
            cwd=clone,
            timeout=status_timeout,
        )
        remote_exists = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],
            cwd=clone,
        ).returncode == 0
        local_exists = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=clone,
        ).returncode == 0

        remote_sha = None
        if remote_exists:
            remote_sha = run(
                ["git", "rev-parse", f"origin/{branch}"],
                cwd=clone,
            ).strip()

        base_exists = subprocess.run(
            ["git", "cat-file", "-e", f"{base_ref}^{{commit}}"],
            cwd=clone,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0
        start_ref = base_ref if base_exists else f"origin/{self.branch}"
        run(["git", "checkout", "--quiet", "-B", branch, start_ref], cwd=clone)
        run(["git", "clean", "-fd"], cwd=clone)
        path = clone / ".agent" / "status" / f"{task_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        relative = path.relative_to(clone).as_posix()
        run(["git", "add", "--", relative], cwd=clone)
        staged = subprocess.run(
            ["git", "diff", "--cached", "--quiet"], cwd=clone
        ).returncode != 0
        if staged:
            health_payload = payload.get("health") or {}
            if not isinstance(health_payload, dict):
                health_payload = {}
            health = str(health_payload.get("health_status") or "UNKNOWN")
            run(
                ["git", "commit", "-m", f"status({task_id}): {health}"],
                cwd=clone,
                timeout=180,
            )
        push = ["git", "push", "--set-upstream"]
        if remote_sha is not None:
            push.append(f"--force-with-lease=refs/heads/{branch}:{remote_sha}")
        push.extend(["origin", f"HEAD:{branch}"])
        run(push, cwd=clone, timeout=status_timeout)
        return branch

    @staticmethod
    def write_result(worktree: Path, task_id: str, payload: dict) -> Path:
        path = worktree / ".agent" / "results" / f"{task_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path
