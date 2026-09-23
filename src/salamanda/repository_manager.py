from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import json
import shlex
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib

from .config import RepoConfig


POLICY_NAME = "GPT_MUST_READ_BEFORE_DOING"
POLICY_VERSION = 1
POLICY_RELATIVE_PATH = ".agent/policy/GPT_MUST_READ_BEFORE_DOING.md"
POLICY_META_PATH = ".agent/policy/POLICY.json"
PROJECT_CONTEXT_PATH = ".agent/PROJECT_CONTEXT.md"
ROOT_POLICY_PATH = "GPT_MUST_READ_BEFORE_DOING.md"
MANAGED_MARKER = "<!-- SALAMANDA-MANAGED-GPT-POLICY -->"
REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

GPT_POLICY_TEXT = f"""{MANAGED_MARKER}
# GPT MUST READ BEFORE DOING

Policy: `{POLICY_NAME}`  
Version: `{POLICY_VERSION}`

This repository is managed by Salamanda. GPT is the reasoning layer. Salamanda is the deterministic executor.

Before creating or changing any Salamanda task, GPT MUST:

1. Read this file completely.
2. Read `.agent/PROJECT_CONTEXT.md` when present.
3. Read project-specific instructions such as `AGENTS.md`, `README_FOR_GPT.md`, `CONTRIBUTING.md`, and relevant documentation before acting.
4. Inspect the current repository state and source revision before writing the task.
5. Never delegate vague reasoning to Salamanda. Do not submit instructions such as `fix this`, `continue`, `improve it`, or `run the project` without a deterministic execution plan.
6. Use structured `[[steps]]`; each step must specify exact argv, cwd, resource group, timeout, retry behavior, and accepted exit codes.
7. Restrict `allowed_paths` to the minimum required paths. Do not use unrestricted `**` for a managed task.
8. Define deterministic `[[evaluators]]`. Process exit code 0 alone is not completion.
9. State the objective, assumptions, expected outputs, paths that must not be touched, and failure handling in the task body.
10. Pin or state the base branch/revision and use a separate result branch for changes.
11. If repository state conflicts with the assumptions, stop and return control to GPT instead of guessing.
12. Never silently destroy data. Commands such as `rm -rf`, `git clean -fd`, `git reset --hard`, filesystem formatting, or destructive database operations require explicit authorization plus a written recovery plan in the task policy metadata.
13. Before declaring completion, GPT must inspect Salamanda's result, evaluator outcomes, logs, and produced artifacts.
14. Every task must be reproducible from its written task specification.

## Required task acknowledgement

Every enforced task must include this TOML table in its front matter:

```toml
[policy]
rule = "{POLICY_NAME}"
version = {POLICY_VERSION}
sha256 = "<exact policy sha256 shown in .agent/policy/POLICY.json>"
acknowledged = true
```

For an explicitly authorized destructive task, the table must additionally contain:

```toml
destructive_authorized = true
recovery_plan = "<concrete recovery/backup/rollback plan>"
```

Salamanda rejects tasks that do not acknowledge the exact active policy version/hash or that omit deterministic steps/evaluators.
"""

def _registry_locked(method):
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapped


PROJECT_CONTEXT_TEMPLATE = """# PROJECT CONTEXT

This file is project-specific and may be edited by the project owner or GPT.

## Purpose

Describe what this repository does.

## Environment

Describe runtime, operating system, hardware, external services, and deployment constraints.

## Important constraints

List rules that must remain true while modifying or executing this project.

## Validation

List the project's preferred tests, checks, and acceptance criteria.
"""


@dataclass(frozen=True)
class ManagedRepo:
    id: str
    url: str
    branch: str = "main"
    enabled: bool = True
    poll_seconds: int | None = None
    task_glob: str = ".agent/tasks/*.md"
    enforce_policy: bool = True
    install_policy: bool = True
    agent_command: tuple[str, ...] | None = None
    scan_requested_at: float = 0.0
    updated_at: float = 0.0

    def to_repo_config(self) -> RepoConfig:
        return RepoConfig(
            id=self.id,
            url=self.url,
            branch=self.branch,
            enabled=self.enabled,
            poll_seconds=self.poll_seconds,
            task_glob=self.task_glob,
            agent_command=self.agent_command,
        )


class RepositoryRegistry:
    def __init__(self, workspace: Path, bootstrap: tuple[RepoConfig, ...] = ()) -> None:
        self.workspace = Path(workspace)
        self.path = self.workspace / "managed_repositories.json"
        self.bootstrap = tuple(bootstrap)
        self._lock = threading.RLock()
        self.workspace.mkdir(parents=True, exist_ok=True)

    @property
    def policy_hash(self) -> str:
        return sha256(GPT_POLICY_TEXT.encode("utf-8")).hexdigest()

    @staticmethod
    def normalize_url(value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("repository URL is required")
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
            value = f"https://github.com/{value}"
        parsed = urlparse(value)
        if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
            raise ValueError("only https://github.com/<owner>/<repo> repositories are supported")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) != 2:
            raise ValueError("repository URL must identify exactly one GitHub repository")
        owner, repo = parts
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(
            r"[A-Za-z0-9_.-]+(?:\.git)?", repo
        ):
            raise ValueError("repository owner/name contains unsupported characters")
        if repo.endswith(".git"):
            repo = repo[:-4]
        if not owner or not repo:
            raise ValueError("invalid repository URL")
        return f"https://github.com/{owner}/{repo}.git"

    @staticmethod
    def derive_id(url: str) -> str:
        repo = url.rstrip("/").rsplit("/", 1)[-1]
        if repo.endswith(".git"):
            repo = repo[:-4]
        candidate = re.sub(r"[^A-Za-z0-9._-]+", "-", repo).strip("-.")[:64]
        if not REPO_ID_RE.fullmatch(candidate):
            raise ValueError(f"cannot derive a safe repository id from {url!r}")
        return candidate

    @staticmethod
    def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 120) -> str:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            env=os.environ.copy(),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stdout[-8000:]}")
        return proc.stdout

    def validate_remote(self, value: str, branch: str | None = None) -> dict[str, str]:
        url = self.normalize_url(value)
        output = self._run(["git", "ls-remote", "--symref", url, "HEAD"], timeout=60)
        default_branch = ""
        head_sha = ""
        for line in output.splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                default_branch = line.split("ref: refs/heads/", 1)[1].split("\t", 1)[0]
            elif line.endswith("\tHEAD") and not line.startswith("ref:"):
                head_sha = line.split("\t", 1)[0]
        chosen = (branch or default_branch or "main").strip()
        check = subprocess.run(
            ["git", "check-ref-format", "--branch", chosen],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        if check.returncode != 0:
            raise ValueError(f"unsafe or invalid branch name: {chosen!r}")
        if branch:
            branch_output = self._run(["git", "ls-remote", "--heads", url, chosen], timeout=60)
            if not branch_output.strip():
                raise ValueError(f"branch {chosen!r} does not exist or is inaccessible")
        return {
            "url": url,
            "id": self.derive_id(url),
            "branch": chosen,
            "head_sha": head_sha,
        }

    def _read_registry_payload(self) -> dict[str, Any]:
        with self._lock:
            if not self.path.exists():
                return {}
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}

    def _load_managed(self) -> dict[str, ManagedRepo]:
        raw = self._read_registry_payload()
        items = raw.get("repositories", [])
        result: dict[str, ManagedRepo] = {}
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
                    agent_command=(
                        tuple(str(value) for value in item["agent_command"])
                        if isinstance(item.get("agent_command"), list)
                        and all(isinstance(value, str) for value in item["agent_command"])
                        else None
                    ),
                    scan_requested_at=float(item.get("scan_requested_at", 0.0)),
                    updated_at=float(item.get("updated_at", 0.0)),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if REPO_ID_RE.fullmatch(repo.id):
                result[repo.id] = repo
        return result

    def _load_removed(self) -> set[str]:
        raw = self._read_registry_payload()
        items = raw.get("removed", [])
        if not isinstance(items, list):
            return set()
        return {
            str(item)
            for item in items
            if isinstance(item, str) and REPO_ID_RE.fullmatch(item)
        }

    def _save_managed(
        self,
        repos: dict[str, ManagedRepo],
        removed: set[str] | None = None,
    ) -> None:
        if removed is None:
            removed = self._load_removed()
        payload = {
            "schema": 2,
            "updated_at": time.time(),
            "repositories": [asdict(repos[key]) for key in sorted(repos)],
            "removed": sorted(removed),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def revision(self) -> tuple[int, int]:
        try:
            stat = self.path.stat()
            return stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return 0, 0

    def effective(self) -> dict[str, ManagedRepo]:
        removed = self._load_removed()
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
                agent_command=repo.agent_command,
                updated_at=0.0,
            )
            for repo in self.bootstrap
            if repo.id not in removed
        }
        for repo_id, repo in self._load_managed().items():
            if repo_id not in removed:
                result[repo_id] = repo
        return result

    def effective_configs(self) -> tuple[RepoConfig, ...]:
        return tuple(repo.to_repo_config() for repo in self.effective().values() if repo.enabled)

    def get(self, repo_id: str) -> ManagedRepo | None:
        return self.effective().get(repo_id)

    def policy_required(self, repo_id: str) -> bool:
        repo = self.effective().get(repo_id)
        return bool(repo and repo.enabled and repo.enforce_policy)

    @_registry_locked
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
        if not REPO_ID_RE.fullmatch(repo_id):
            raise ValueError(f"unsafe repository id: {repo_id!r}")
        normalized = self.normalize_url(url)
        repos = self._load_managed()
        removed = self._load_removed()
        removed.discard(repo_id)
        previous = repos.get(repo_id)
        bootstrap = next((item for item in self.bootstrap if item.id == repo_id), None)
        inherited_agent_command = (
            previous.agent_command
            if previous is not None
            else (bootstrap.agent_command if bootstrap is not None else None)
        )
        repo = ManagedRepo(
            id=repo_id,
            url=normalized,
            branch=branch.strip() or "main",
            enabled=enabled,
            poll_seconds=poll_seconds,
            task_glob=task_glob or ".agent/tasks/*.md",
            enforce_policy=enforce_policy,
            install_policy=install_policy,
            agent_command=inherited_agent_command,
            scan_requested_at=(previous.scan_requested_at if previous else time.time()),
            updated_at=time.time(),
        )
        repos[repo_id] = repo
        self._save_managed(repos, removed)
        return repo

    @_registry_locked
    def set_enabled(self, repo_id: str, enabled: bool) -> ManagedRepo:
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

    @_registry_locked
    def request_scan(self, repo_id: str) -> ManagedRepo:
        effective = self.effective().get(repo_id)
        if effective is None:
            raise KeyError(repo_id)
        repos = self._load_managed()
        repo = ManagedRepo(
            id=effective.id,
            url=effective.url,
            branch=effective.branch,
            enabled=effective.enabled,
            poll_seconds=effective.poll_seconds,
            task_glob=effective.task_glob,
            enforce_policy=effective.enforce_policy,
            install_policy=effective.install_policy,
            agent_command=effective.agent_command,
            scan_requested_at=time.time(),
            updated_at=time.time(),
        )
        repos[repo_id] = repo
        self._save_managed(repos)
        return repo

    @_registry_locked
    def remove(self, repo_id: str) -> None:
        effective = self.effective()
        repos = self._load_managed()
        if repo_id not in effective and repo_id not in repos:
            raise KeyError(repo_id)
        removed = self._load_removed()
        repos.pop(repo_id, None)
        removed.add(repo_id)
        self._save_managed(repos, removed)

    def policy_status(self, repo_root: Path) -> dict[str, Any]:
        policy = repo_root / POLICY_RELATIVE_PATH
        if not policy.is_file():
            return {"status": "missing", "version": POLICY_VERSION, "sha256": self.policy_hash}
        actual = sha256(policy.read_bytes()).hexdigest()
        return {
            "status": "current" if actual == self.policy_hash else "outdated",
            "version": POLICY_VERSION,
            "sha256": self.policy_hash,
            "actual_sha256": actual,
        }

    @staticmethod
    def _managed_write_path(root: Path, relative: str) -> Path:
        """Return a managed policy path only when it cannot escape the clone.

        Git repositories may contain symlinks. Refuse symlinked parent
        components and symlink targets before the policy installer reads or
        writes any Salamanda-managed file.
        """
        rel = Path(relative)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise ValueError(f"unsafe managed policy path: {relative!r}")

        root_real = root.resolve(strict=True)
        current = root
        for part in rel.parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"managed policy path crosses symlink: {relative!r}")
            if current.exists() and not current.is_dir():
                raise ValueError(f"managed policy parent is not a directory: {relative!r}")
            current.mkdir(exist_ok=True)
            resolved_parent = current.resolve(strict=True)
            if resolved_parent != root_real and root_real not in resolved_parent.parents:
                raise ValueError(f"managed policy path escapes clone: {relative!r}")

        target = root / rel
        if target.is_symlink():
            raise ValueError(f"managed policy target is a symlink: {relative!r}")
        if target.exists() and not target.is_file():
            raise ValueError(f"managed policy target is not a regular file: {relative!r}")
        resolved_target = target.resolve(strict=False)
        if resolved_target != root_real and root_real not in resolved_target.parents:
            raise ValueError(f"managed policy path escapes clone: {relative!r}")
        return target

    def install_policy_to_remote(self, repo: ManagedRepo) -> dict[str, Any]:
        management_root = self.workspace / "management"
        management_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f"policy-{repo.id}-", dir=management_root) as tmp_name:
            root = Path(tmp_name)
            self._run(
                ["git", "clone", "--filter=blob:none", "--no-tags", "--branch", repo.branch, repo.url, str(root)],
                timeout=600,
            )
            self._run(["git", "config", "user.name", "Salamanda Manager"], cwd=root)
            self._run(["git", "config", "user.email", "salamanda-manager@localhost"], cwd=root)

            managed_policy = self._managed_write_path(root, POLICY_RELATIVE_PATH)
            managed_policy.write_text(GPT_POLICY_TEXT, encoding="utf-8")

            meta = self._managed_write_path(root, POLICY_META_PATH)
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

            context = self._managed_write_path(root, PROJECT_CONTEXT_PATH)
            if not context.exists():
                context.write_text(PROJECT_CONTEXT_TEMPLATE, encoding="utf-8")

            root_policy = self._managed_write_path(root, ROOT_POLICY_PATH)
            if not root_policy.exists():
                root_policy.write_text(GPT_POLICY_TEXT, encoding="utf-8")
            else:
                existing = root_policy.read_text(encoding="utf-8", errors="replace")
                if MANAGED_MARKER in existing:
                    root_policy.write_text(GPT_POLICY_TEXT, encoding="utf-8")

            self._run(
                [
                    "git",
                    "add",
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
            return {"changed": changed, "commit": commit, "sha256": self.policy_hash}

    @staticmethod
    def _argv_is_destructive(argv: tuple[str, ...] | list[str]) -> bool:
        if not argv:
            return False
        exe = Path(str(argv[0])).name.lower()
        args = [str(value) for value in argv[1:]]
        lower = [value.lower() for value in args]

        if exe == "rm":
            flags = "".join(value[1:] for value in lower if value.startswith("-") and not value.startswith("--"))
            recursive = "r" in flags or "R" in flags or any(
                value in {"--recursive"} for value in lower
            )
            force = "f" in flags or any(value == "--force" for value in lower)
            return recursive and force
        if exe == "git" and lower:
            if lower[0] == "clean":
                flags = lower[1:]
                has_force = any(value in {"-f", "--force"} or (value.startswith("-") and "f" in value[1:]) for value in flags)
                has_delete = any(value in {"-d", "--dirs"} or (value.startswith("-") and "d" in value[1:]) for value in flags)
                return has_force and has_delete
            if lower[0] == "reset":
                return any(value == "--hard" or value.startswith("--hard=") for value in lower[1:])
        if exe.startswith("mkfs"):
            return True
        if exe in {"command", "sudo", "doas", "nohup", "nice"}:
            rest = list(args)
            while rest and rest[0].startswith("-"):
                rest.pop(0)
            return RepositoryRegistry._argv_is_destructive(rest)
        if exe == "env":
            rest = list(args)
            while rest and (rest[0].startswith("-") or "=" in rest[0]):
                rest.pop(0)
            return RepositoryRegistry._argv_is_destructive(rest)
        if exe in {"bash", "sh", "zsh", "dash"}:
            for i, value in enumerate(lower):
                if value in {"-c", "--command"} and i + 1 < len(args):
                    script = args[i + 1]
                    # Shell syntax is too rich to safely normalize with shlex
                    # alone (`true; rm -rf`, newlines, command wrappers, eval,
                    # substitutions, etc.). Managed shell scripts that mention
                    # a destructive command family therefore require explicit
                    # destructive authorization. This intentionally favors a
                    # safe false-positive over an authorization bypass.
                    lowered_script = script.lower()
                    destructive_words = (
                        "rm ", "rm\t", "rm\n", "git clean", "git reset",
                        "mkfs", "drop database", "truncate table",
                    )
                    if any(word in lowered_script for word in destructive_words):
                        return True
                    try:
                        lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
                        lexer.whitespace_split = True
                        tokens = list(lexer)
                    except ValueError:
                        return True
                    return any(
                        RepositoryRegistry._argv_is_destructive([token])
                        for token in tokens
                        if token not in {"&&", ";", "||", "|", "&", "(" , ")"}
                    )
        joined = " ".join([exe, *lower])
        return "drop database" in joined or "truncate table" in joined

    def validate_task_policy(self, repo_id: str, repo_root: Path, task_path: Path, task: Any) -> None:
        if not self.policy_required(repo_id):
            return
        status = self.policy_status(repo_root)
        if status["status"] != "current":
            raise ValueError(
                f"managed GPT policy is {status['status']}; update {POLICY_RELATIVE_PATH} before executing tasks"
            )

        text = task_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        try:
            end = next(i for i in range(1, len(lines)) if lines[i].strip() == "+++")
        except StopIteration as exc:
            raise ValueError("cannot read task policy metadata") from exc
        meta = tomllib.loads("\n".join(lines[1:end]))
        policy = meta.get("policy")
        if not isinstance(policy, dict):
            raise ValueError("task is missing required [policy] acknowledgement")
        if str(policy.get("rule", "")) != POLICY_NAME:
            raise ValueError(f"task policy.rule must be {POLICY_NAME!r}")
        if int(policy.get("version", 0)) != POLICY_VERSION:
            raise ValueError(f"task policy.version must be {POLICY_VERSION}")
        if str(policy.get("sha256", "")) != self.policy_hash:
            raise ValueError("task policy.sha256 does not match the active Salamanda policy")
        if policy.get("acknowledged") is not True:
            raise ValueError("task policy.acknowledged must be true")
        if getattr(task, "test_commands", ()):
            raise ValueError(
                "managed tasks may not use shell test_commands; express validation as explicit steps and evaluators"
            )
        raw_steps = meta.get("steps")
        if not isinstance(raw_steps, list):
            raise ValueError("managed tasks must declare [[steps]] explicitly")
        required_step_keys = {
            "id", "argv", "cwd", "resource_group", "timeout_minutes",
            "idempotent", "max_attempts", "success_exit_codes",
        }
        for index, raw_step in enumerate(raw_steps):
            if not isinstance(raw_step, dict):
                raise ValueError(f"managed steps[{index}] must be a TOML table")
            missing = sorted(required_step_keys - set(raw_step))
            if missing:
                raise ValueError(
                    f"managed step {raw_step.get('id', index)!r} must explicitly declare: "
                    + ", ".join(missing)
                )
            if int(raw_step.get("max_attempts", 1)) > 1 and "retry_delay_seconds" not in raw_step:
                raise ValueError("managed retryable steps must explicitly declare retry_delay_seconds")
        if not getattr(task, "steps", ()):
            raise ValueError("managed tasks must use explicit [[steps]]; legacy agent mode is not allowed")
        if not getattr(task, "evaluators", ()):
            raise ValueError("managed tasks require at least one deterministic [[evaluators]] check")
        allowed = tuple(getattr(task, "allowed_paths", ()))
        if not allowed or allowed == ("**",) or "**" in allowed:
            raise ValueError("managed tasks must use explicit allowed_paths; unrestricted '**' is not allowed")

        destructive = any(
            self._argv_is_destructive(step.argv) for step in task.steps
        )
        if destructive:
            authorized = policy.get("destructive_authorized") is True
            recovery = str(policy.get("recovery_plan", "")).strip()
            if not authorized or len(recovery) < 20:
                raise ValueError(
                    "destructive command detected: set policy.destructive_authorized=true and provide a concrete recovery_plan"
                )
