from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import json
import os
import re
import subprocess
import tempfile
import threading
import time

from .gitops import GitError, GitRepo, run as git_run
from .repository_manager import (
    GPT_POLICY_TEXT,
    MANAGED_MARKER,
    POLICY_META_PATH,
    POLICY_NAME,
    POLICY_RELATIVE_PATH,
    POLICY_VERSION,
    PROJECT_CONTEXT_PATH,
    PROJECT_CONTEXT_TEMPLATE,
    REPO_ID_RE,
    ROOT_POLICY_PATH,
    ManagedRepo,
    RepositoryRegistry as _BaseRepositoryRegistry,
)


ROOT_MANAGED_START = "<!-- SALAMANDA-MANAGED-GPT-POLICY:START -->"
ROOT_MANAGED_END = "<!-- SALAMANDA-MANAGED-GPT-POLICY:END -->"
MIN_POLL_SECONDS = 5
MAX_POLL_SECONDS = 86400


def _canonical_git_url(value: str) -> str:
    value = value.strip().rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    parsed = urlparse(value)
    if parsed.scheme == "https" and parsed.netloc.lower() == "github.com":
        return f"https://github.com{parsed.path}".rstrip("/")
    return value


def _canonical_branch_name(value: str | None) -> str:
    text = str(value or "").strip()
    return text.removeprefix("refs/heads/")


class SafeGitRepo(GitRepo):
    """GitRepo that refuses to operate on a clone belonging to another remote."""

    def ensure_clone(self) -> None:
        if self.root.parent.is_symlink() or self.root.is_symlink():
            raise GitError(
                f"refusing Salamanda clone path symlink: {self.root}; "
                "managed clone roots and their repos parent must be real directories inside the workspace"
            )
        if (self.root / ".git").exists():
            current = git_run(["git", "remote", "get-url", "origin"], cwd=self.root).strip()
            if _canonical_git_url(current) != _canonical_git_url(self.url):
                raise GitError(
                    "existing Salamanda clone origin does not match configured repository: "
                    f"root={self.root} origin={current!r} configured={self.url!r}. "
                    "Use a different repository ID or archive/remove the retained clone explicitly."
                )
            return
        super().ensure_clone()


class RepositoryRegistry(_BaseRepositoryRegistry):
    """v0.6.1 hardened registry.

    Registry writes are atomic, mutations are serialized within the dashboard
    process, effective state is decoded from one file snapshot, and repository
    settings are validated before any policy commit/push happens.
    """

    def __init__(self, workspace: Path, bootstrap=()) -> None:
        super().__init__(workspace, bootstrap)
        self._lock = threading.RLock()

    @staticmethod
    def _decode_payload(raw: dict[str, Any]) -> tuple[dict[str, ManagedRepo], set[str]]:
        repos: dict[str, ManagedRepo] = {}
        items = raw.get("repositories", []) if isinstance(raw, dict) else []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    repo = ManagedRepo(
                        id=str(item["id"]),
                        url=str(item["url"]),
                        branch=str(item.get("branch", "main")),
                        enabled=bool(item.get("enabled", True)),
                        poll_seconds=(int(item["poll_seconds"]) if item.get("poll_seconds") is not None else None),
                        task_glob=str(item.get("task_glob", ".agent/tasks/*.md")),
                        enforce_policy=bool(item.get("enforce_policy", True)),
                        install_policy=bool(item.get("install_policy", True)),
                        scan_requested_at=float(item.get("scan_requested_at", 0.0)),
                        updated_at=float(item.get("updated_at", 0.0)),
                    )
                except (KeyError, TypeError, ValueError):
                    continue
                if REPO_ID_RE.fullmatch(repo.id):
                    repos[repo.id] = repo

        removed_raw = raw.get("removed", []) if isinstance(raw, dict) else []
        removed = {
            str(item)
            for item in removed_raw
            if isinstance(removed_raw, list)
            and isinstance(item, str)
            and REPO_ID_RE.fullmatch(item)
        }
        return repos, removed

    def _load_snapshot(self) -> tuple[dict[str, ManagedRepo], set[str]]:
        with self._lock:
            if not self.path.exists():
                return {}, set()
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"repository registry is corrupt: {self.path}: {exc}") from exc
            if not isinstance(raw, dict):
                raise RuntimeError(f"repository registry root must be an object: {self.path}")
            return self._decode_payload(raw)

    def _load_managed(self) -> dict[str, ManagedRepo]:
        return self._load_snapshot()[0]

    def _load_removed(self) -> set[str]:
        return self._load_snapshot()[1]

    def _save_snapshot(self, repos: dict[str, ManagedRepo], removed: set[str]) -> None:
        with self._lock:
            payload = {
                "schema": 3,
                "updated_at": time.time(),
                "repositories": [asdict(repos[key]) for key in sorted(repos)],
                "removed": sorted(removed),
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)

    def _save_managed(self, repos: dict[str, ManagedRepo], removed: set[str] | None = None) -> None:
        with self._lock:
            if removed is None:
                _, removed = self._load_snapshot()
            self._save_snapshot(repos, removed)

    def revision(self) -> tuple[int, int, int]:
        try:
            stat = self.path.stat()
            return stat.st_ino, stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return 0, 0, 0

    def effective(self) -> dict[str, ManagedRepo]:
        managed, removed = self._load_snapshot()
        result: dict[str, ManagedRepo] = {
            repo.id: ManagedRepo(
                id=repo.id,
                url=repo.url,
                branch=repo.branch,
                enabled=repo.enabled,
                poll_seconds=repo.poll_seconds,
                task_glob=repo.task_glob,
                enforce_policy=False,
                install_policy=False,
                updated_at=0.0,
            )
            for repo in self.bootstrap
            if repo.id not in removed
        }
        for repo_id, repo in managed.items():
            if repo_id not in removed:
                result[repo_id] = repo
        return result

    @staticmethod
    def _validate_branch_name(branch: str) -> str:
        branch = branch.strip()
        if not branch:
            raise ValueError("branch is required")
        proc = subprocess.run(
            ["git", "check-ref-format", "--branch", branch],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
        )
        if proc.returncode != 0:
            raise ValueError(f"invalid Git branch name: {branch!r}")
        return branch

    @staticmethod
    def _validate_poll_seconds(value: int | None) -> int | None:
        if value is None:
            return None
        value = int(value)
        if value < MIN_POLL_SECONDS or value > MAX_POLL_SECONDS:
            raise ValueError(
                f"poll_seconds must be between {MIN_POLL_SECONDS} and {MAX_POLL_SECONDS}"
            )
        return value

    @staticmethod
    def _validate_task_glob(value: str) -> str:
        value = (value or ".agent/tasks/*.md").strip()
        if not value or value.startswith("/") or "\x00" in value:
            raise ValueError("task_glob must be a non-empty relative path pattern")
        parts = value.replace("\\", "/").split("/")
        if ".." in parts:
            raise ValueError("task_glob may not escape the repository with '..'")
        return value

    def _remote_snapshot(self, url: str) -> dict[str, Any]:
        output = self._run(
            ["git", "ls-remote", "--symref", url, "HEAD", "refs/heads/*"],
            timeout=60,
        )
        default_branch = ""
        head_sha = ""
        heads: dict[str, str] = {}
        for line in output.splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                default_branch = line.split("ref: refs/heads/", 1)[1].split("\t", 1)[0]
                continue
            if "\t" not in line:
                continue
            sha, ref = line.split("\t", 1)
            if ref == "HEAD":
                head_sha = sha
            elif ref.startswith("refs/heads/"):
                heads[ref.removeprefix("refs/heads/")] = sha
        return {
            "default_branch": default_branch,
            "head_sha": head_sha,
            "heads": heads,
            "empty": not heads,
        }

    def validate_remote(self, value: str, branch: str | None = None) -> dict[str, Any]:
        url = self.normalize_url(value)
        snapshot = self._remote_snapshot(url)
        chosen = self._validate_branch_name(
            str(branch or snapshot["default_branch"] or "main")
        )
        if not snapshot["empty"] and chosen not in snapshot["heads"]:
            raise ValueError(f"branch {chosen!r} does not exist or is inaccessible")
        head_sha = snapshot["heads"].get(chosen) or snapshot["head_sha"] or ""
        return {
            "url": url,
            "id": self.derive_id(url),
            "branch": chosen,
            "head_sha": head_sha,
            "empty": bool(snapshot["empty"]),
            "status": "empty" if snapshot["empty"] else "ready",
            "requires_initialization": bool(snapshot["empty"]),
        }

    def assert_local_clone_compatible(self, repo_id: str, url: str) -> None:
        if not REPO_ID_RE.fullmatch(repo_id):
            raise ValueError(f"unsafe repository id: {repo_id!r}")
        repos_root = self.workspace / "repos"
        root = repos_root / repo_id
        if repos_root.is_symlink() or root.is_symlink():
            raise ValueError(
                f"local workspace collision: {root} uses a symlinked clone path; managed clone roots and their repos parent must be real directories"
            )
        if not root.exists():
            return
        if not (root / ".git").exists():
            if any(root.iterdir()):
                raise ValueError(
                    f"local workspace collision: {root} exists and is not a Git clone; use another repository ID"
                )
            return
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=15,
        )
        if proc.returncode != 0:
            raise ValueError(f"cannot read origin URL from retained clone {root}: {proc.stdout.strip()}")
        current = proc.stdout.strip()
        if _canonical_git_url(current) != _canonical_git_url(url):
            raise ValueError(
                f"repository ID {repo_id!r} already has a retained clone for {current!r}; "
                "use a different Repository ID or explicitly archive/delete that clone first"
            )

    def assert_registered_identity_compatible(self, repo_id: str, url: str) -> None:
        managed, _ = self._load_snapshot()
        existing = managed.get(repo_id)
        if existing is None:
            existing = next((repo for repo in self.bootstrap if repo.id == repo_id), None)
        if existing is None:
            return
        if _canonical_git_url(existing.url) != _canonical_git_url(url):
            raise ValueError(
                f"repository ID {repo_id!r} is already registered for {existing.url!r}; "
                "use a different Repository ID instead of rebinding existing task/state history"
            )

    def validate_candidate(self, repo: ManagedRepo) -> ManagedRepo:
        if not REPO_ID_RE.fullmatch(repo.id):
            raise ValueError(f"unsafe repository id: {repo.id!r}")
        normalized = self.normalize_url(repo.url)
        branch = self._validate_branch_name(repo.branch)
        poll_seconds = self._validate_poll_seconds(repo.poll_seconds)
        task_glob = self._validate_task_glob(repo.task_glob)
        self.assert_registered_identity_compatible(repo.id, normalized)
        self.assert_local_clone_compatible(repo.id, normalized)
        if not repo.install_policy:
            remote = self.validate_remote(normalized, branch)
            if remote["empty"]:
                raise ValueError(
                    "empty repository requires initialization; keep Install/update "
                    "GPT_MUST_READ_BEFORE_DOING enabled for the first activation"
                )
        return ManagedRepo(
            id=repo.id,
            url=normalized,
            branch=branch,
            enabled=repo.enabled,
            poll_seconds=poll_seconds,
            task_glob=task_glob,
            enforce_policy=repo.enforce_policy,
            install_policy=repo.install_policy,
            scan_requested_at=repo.scan_requested_at,
            updated_at=repo.updated_at,
        )

    def upsert(
        self,
        *,
        repo_id: str,
        url: str,
        branch: str,
        enabled: bool = True,
        poll_seconds: int | None = None,
        task_glob: str = ".agent/tasks/*.md",
        enforce_policy: bool = True,
        install_policy: bool = True,
    ) -> ManagedRepo:
        repo_id = repo_id.strip()
        normalized = self.normalize_url(url)
        branch = self._validate_branch_name(branch)
        poll_seconds = self._validate_poll_seconds(poll_seconds)
        task_glob = self._validate_task_glob(task_glob)
        with self._lock:
            self.assert_registered_identity_compatible(repo_id, normalized)
            self.assert_local_clone_compatible(repo_id, normalized)
            repos, removed = self._load_snapshot()
            previous = repos.get(repo_id)
            removed.discard(repo_id)
            repo = ManagedRepo(
                id=repo_id,
                url=normalized,
                branch=branch,
                enabled=enabled,
                poll_seconds=poll_seconds,
                task_glob=task_glob,
                enforce_policy=enforce_policy,
                install_policy=install_policy,
                scan_requested_at=(previous.scan_requested_at if previous else time.time()),
                updated_at=time.time(),
            )
            repos[repo_id] = repo
            self._save_snapshot(repos, removed)
            return repo

    def set_enabled(self, repo_id: str, enabled: bool) -> ManagedRepo:
        with self._lock:
            effective = self.effective().get(repo_id)
            if effective is None:
                raise KeyError(repo_id)
            return self.upsert(
                repo_id=effective.id,
                url=effective.url,
                branch=effective.branch,
                enabled=enabled,
                poll_seconds=effective.poll_seconds,
                task_glob=effective.task_glob,
                enforce_policy=effective.enforce_policy,
                install_policy=effective.install_policy,
            )

    def request_scan(self, repo_id: str) -> ManagedRepo:
        with self._lock:
            effective = self.effective().get(repo_id)
            if effective is None:
                raise KeyError(repo_id)
            if not effective.enabled:
                raise ValueError("repository is disabled; enable it before requesting a scan")
            repos, removed = self._load_snapshot()
            repo = ManagedRepo(
                id=effective.id,
                url=effective.url,
                branch=effective.branch,
                enabled=True,
                poll_seconds=effective.poll_seconds,
                task_glob=effective.task_glob,
                enforce_policy=effective.enforce_policy,
                install_policy=effective.install_policy,
                scan_requested_at=time.time(),
                updated_at=time.time(),
            )
            repos[repo_id] = repo
            removed.discard(repo_id)
            self._save_snapshot(repos, removed)
            return repo

    def remove(self, repo_id: str) -> None:
        with self._lock:
            effective = self.effective()
            repos, removed = self._load_snapshot()
            if repo_id not in effective and repo_id not in repos:
                raise KeyError(repo_id)
            if repo_id not in repos:
                bootstrap = next((repo for repo in self.bootstrap if repo.id == repo_id), None)
                if bootstrap is not None:
                    repos[repo_id] = ManagedRepo(
                        id=bootstrap.id,
                        url=bootstrap.url,
                        branch=bootstrap.branch,
                        enabled=False,
                        poll_seconds=bootstrap.poll_seconds,
                        task_glob=bootstrap.task_glob,
                        enforce_policy=False,
                        install_policy=False,
                        updated_at=time.time(),
                    )
            removed.add(repo_id)
            self._save_snapshot(repos, removed)

    def policy_status(self, repo_root: Path) -> dict[str, Any]:
        policy = repo_root / POLICY_RELATIVE_PATH
        if not policy.is_file():
            return {"status": "missing", "version": POLICY_VERSION, "sha256": self.policy_hash}
        actual = sha256(policy.read_bytes()).hexdigest()
        if actual != self.policy_hash:
            return {
                "status": "outdated",
                "version": POLICY_VERSION,
                "sha256": self.policy_hash,
                "actual_sha256": actual,
            }
        meta_path = repo_root / POLICY_META_PATH
        if not meta_path.is_file():
            return {
                "status": "metadata-missing",
                "version": POLICY_VERSION,
                "sha256": self.policy_hash,
                "actual_sha256": actual,
            }
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
        if (
            not isinstance(meta, dict)
            or meta.get("rule") != POLICY_NAME
            or int(meta.get("version", 0) or 0) != POLICY_VERSION
            or meta.get("sha256") != self.policy_hash
        ):
            return {
                "status": "metadata-outdated",
                "version": POLICY_VERSION,
                "sha256": self.policy_hash,
                "actual_sha256": actual,
            }
        return {
            "status": "current",
            "version": POLICY_VERSION,
            "sha256": self.policy_hash,
            "actual_sha256": actual,
        }

    def validate_task_policy(self, repo_id: str, repo_root: Path, task_path: Path, task: Any) -> None:
        super().validate_task_policy(repo_id, repo_root, task_path, task)
        if not self.policy_required(repo_id):
            return

        repo = self.effective().get(repo_id)
        result_branch = _canonical_branch_name(getattr(task, "result_branch", ""))
        protected_branches = {
            _canonical_branch_name(getattr(task, "base_branch", None)),
            _canonical_branch_name(repo.branch if repo is not None else None),
        }
        protected_branches.discard("")
        if result_branch in protected_branches:
            raise ValueError(
                "managed task result_branch must be a separate branch and may not equal "
                "the configured/base source branch"
            )

    def validate_task_preflight(self, repo_id: str, repo_root: Path, task_path: Path):
        """Parse and fully validate a managed task before it can be queued.

        This is the single pre-delegation gate used by controller discovery and
        by authoring checks. It intentionally reuses the production parser and
        policy guard instead of approximating task validity with ad hoc scans.
        """
        from .policy_guard import validate_managed_task_safety
        from .task import parse_task

        task = parse_task(task_path)
        self.validate_task_policy(repo_id, repo_root, task_path, task)
        if self.policy_required(repo_id):
            validate_managed_task_safety(task_path, task)
        return task

    def commit_managed_task(
        self,
        repo_id: str,
        repo_root: Path,
        task_path: Path,
        *,
        message: str | None = None,
        push: bool = True,
    ) -> dict[str, str | bool]:
        """Validate, commit, and optionally push an authored managed task.

        This is the pre-delegation authoring entrypoint for `.agent/tasks/*.md`.
        It runs the same parser, policy validator, and managed safety guard used
        by controller discovery before any `git add`, commit, or push can make
        the task runnable by another controller.
        """
        root = Path(repo_root)
        path = Path(task_path)
        if not path.is_absolute():
            path = root / path
        path = path.resolve()
        root_resolved = root.resolve()
        if root_resolved != path and root_resolved not in path.parents:
            raise ValueError(f"task path escapes repository root: {path}")
        rel = path.relative_to(root_resolved).as_posix()
        if not rel.startswith(".agent/tasks/") or not rel.endswith(".md"):
            raise ValueError("managed task authoring is limited to .agent/tasks/*.md")

        task = self.validate_task_preflight(repo_id, root_resolved, path)
        self._run(["git", "add", "--", rel], cwd=root_resolved)
        changed = subprocess.run(
            ["git", "diff", "--cached", "--quiet", "--", rel],
            cwd=root_resolved,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode != 0
        if not changed:
            commit = self._run(["git", "rev-parse", "HEAD"], cwd=root_resolved).strip()
            return {"changed": False, "commit": commit, "pushed": False, "task_id": task.id}

        self._run(
            ["git", "commit", "-m", message or f"task: delegate {task.id}"],
            cwd=root_resolved,
            timeout=180,
        )
        commit = self._run(["git", "rev-parse", "HEAD"], cwd=root_resolved).strip()
        if push:
            repo = self.effective().get(repo_id)
            branch = repo.branch if repo is not None else task.base_branch
            self._run(["git", "push", "origin", f"HEAD:{branch}"], cwd=root_resolved, timeout=600)
        return {"changed": True, "commit": commit, "pushed": bool(push), "task_id": task.id}

    @staticmethod
    def _merge_root_policy(existing: str) -> str:
        block = f"{ROOT_MANAGED_START}\n{GPT_POLICY_TEXT.rstrip()}\n{ROOT_MANAGED_END}"
        if ROOT_MANAGED_START in existing and ROOT_MANAGED_END in existing:
            start = existing.index(ROOT_MANAGED_START)
            end = existing.index(ROOT_MANAGED_END, start) + len(ROOT_MANAGED_END)
            return existing[:start].rstrip() + ("\n\n" if existing[:start].strip() else "") + block + existing[end:]
        if existing.strip() == GPT_POLICY_TEXT.strip():
            return block + "\n"
        policy_body = GPT_POLICY_TEXT.rstrip()
        if MANAGED_MARKER in existing and policy_body in existing:
            return existing.replace(policy_body, block, 1)
        prefix = existing.rstrip()
        return (prefix + "\n\n" if prefix else "") + block + "\n"

    def _management_root(self) -> Path:
        root = self.workspace / "management"
        if root.is_symlink():
            raise ValueError(
                f"refusing symlinked Salamanda management directory: {root}"
            )
        root.mkdir(parents=True, exist_ok=True)
        if root.is_symlink():
            raise ValueError(
                f"refusing symlinked Salamanda management directory: {root}"
            )
        return root

    def _write_policy_files(self, root: Path) -> None:
        managed_policy = root / POLICY_RELATIVE_PATH
        managed_policy.parent.mkdir(parents=True, exist_ok=True)
        managed_policy.write_text(GPT_POLICY_TEXT, encoding="utf-8")

        meta = root / POLICY_META_PATH
        meta.write_text(
            json.dumps(
                {
                    "rule": POLICY_NAME,
                    "version": POLICY_VERSION,
                    "sha256": self.policy_hash,
                    "managed_by": "Salamanda",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        context = root / PROJECT_CONTEXT_PATH
        if not context.exists():
            context.parent.mkdir(parents=True, exist_ok=True)
            context.write_text(PROJECT_CONTEXT_TEMPLATE, encoding="utf-8")

        root_policy = root / ROOT_POLICY_PATH
        existing = (
            root_policy.read_text(encoding="utf-8", errors="replace")
            if root_policy.exists()
            else ""
        )
        root_policy.write_text(self._merge_root_policy(existing), encoding="utf-8")

    def initialize_empty_remote(self, repo: ManagedRepo) -> dict[str, Any]:
        repo = self.validate_candidate(repo)
        if not repo.install_policy:
            raise ValueError(
                "empty repository initialization requires Install/update GPT policy enabled"
            )

        snapshot = self._remote_snapshot(repo.url)
        if snapshot["heads"]:
            raise ValueError(
                "repository is no longer empty; validate it again before activation"
            )

        management_root = self._management_root()
        with tempfile.TemporaryDirectory(
            prefix=f"bootstrap-{repo.id}-", dir=management_root
        ) as tmp_name:
            root = Path(tmp_name)
            self._run(["git", "init"], cwd=root)
            self._run(["git", "checkout", "-b", repo.branch], cwd=root)
            self._run(["git", "config", "user.name", "Salamanda Manager"], cwd=root)
            self._run(
                ["git", "config", "user.email", "salamanda-manager@localhost"],
                cwd=root,
            )
            self._run(["git", "remote", "add", "origin", repo.url], cwd=root)

            readme = root / "README.md"
            readme.write_text(
                f"# {repo.id}\n\nRepository initialized by Salamanda.\n",
                encoding="utf-8",
            )
            self._write_policy_files(root)

            self._run(["git", "add", "-A", "--", "."], cwd=root)
            self._run(
                ["git", "commit", "-m", "chore: initialize repository for Salamanda"],
                cwd=root,
                timeout=180,
            )

            latest = self._remote_snapshot(repo.url)
            if latest["heads"]:
                raise ValueError(
                    "repository changed while Salamanda was preparing the initial commit; "
                    "nothing was pushed, validate it again"
                )

            self._run(
                ["git", "push", "origin", f"HEAD:refs/heads/{repo.branch}"],
                cwd=root,
                timeout=600,
            )
            commit = self._run(["git", "rev-parse", "HEAD"], cwd=root).strip()
            return {
                "changed": True,
                "initialized": True,
                "branch": repo.branch,
                "commit": commit,
                "sha256": self.policy_hash,
            }

    def install_policy_to_remote(self, repo: ManagedRepo) -> dict[str, Any]:
        repo = self.validate_candidate(repo)
        remote = self.validate_remote(repo.url, repo.branch)
        if remote["empty"]:
            return self.initialize_empty_remote(repo)

        management_root = self._management_root()
        with tempfile.TemporaryDirectory(prefix=f"policy-{repo.id}-", dir=management_root) as tmp_name:
            root = Path(tmp_name)
            self._run(
                ["git", "clone", "--filter=blob:none", "--no-tags", "--branch", repo.branch, repo.url, str(root)],
                timeout=600,
            )
            self._run(["git", "config", "user.name", "Salamanda Manager"], cwd=root)
            self._run(["git", "config", "user.email", "salamanda-manager@localhost"], cwd=root)

            self._write_policy_files(root)

            self._run(
                [
                    "git",
                    "add",
                    "-f",
                    "--",
                    POLICY_RELATIVE_PATH,
                    POLICY_META_PATH,
                    PROJECT_CONTEXT_PATH,
                    ROOT_POLICY_PATH,
                ],
                cwd=root,
            )
            changed = subprocess.run(
                ["git", "diff", "--cached", "--quiet"],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode != 0
            if changed:
                self._run(
                    ["git", "commit", "-m", f"chore: install Salamanda GPT policy v{POLICY_VERSION}"],
                    cwd=root,
                    timeout=180,
                )
                self._run(["git", "push", "origin", f"HEAD:{repo.branch}"], cwd=root, timeout=600)
            commit = self._run(["git", "rev-parse", "HEAD"], cwd=root).strip()
            return {
                "changed": changed,
                "initialized": False,
                "commit": commit,
                "sha256": self.policy_hash,
            }
