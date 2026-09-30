from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any
import json
import re
import subprocess
import tempfile
import tomllib

from .policy_v2 import (
    GPT_POLICY_TEXT,
    MANAGED_MARKER,
    POLICY_META_PATH,
    POLICY_NAME,
    POLICY_RELATIVE_PATH,
    POLICY_SHA256,
    POLICY_VERSION,
    PROJECT_CONTEXT_PATH,
    ROOT_POLICY_PATH,
    SALAMANDA_DETAIL_PATH,
    SALAMANDA_DETAIL_SHA256,
    SALAMANDA_DETAIL_TEXT,
)
from .repository_manager import (
    GPT_POLICY_TEXT as LEGACY_V1_POLICY_TEXT,
    PROJECT_CONTEXT_TEMPLATE,
    ManagedRepo,
)
from .repository_manager_v061 import (
    ROOT_MANAGED_END,
    ROOT_MANAGED_START,
    RepositoryRegistry as _RepositoryRegistryV061,
    _canonical_branch_name,
)


_LEGACY_V1_SHA256 = sha256(LEGACY_V1_POLICY_TEXT.encode("utf-8")).hexdigest()
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class RepositoryRegistry(_RepositoryRegistryV061):
    """Policy-v2 registry with a mandatory Salamanda operating manual for GPT."""

    @property
    def policy_hash(self) -> str:
        return POLICY_SHA256

    @property
    def detail_hash(self) -> str:
        return SALAMANDA_DETAIL_SHA256

    @property
    def policy_version(self) -> int:
        return POLICY_VERSION

    @staticmethod
    def _merge_root_policy(existing: str) -> str:
        block = f"{ROOT_MANAGED_START}\n{GPT_POLICY_TEXT.rstrip()}\n{ROOT_MANAGED_END}"
        if ROOT_MANAGED_START in existing and ROOT_MANAGED_END in existing:
            start = existing.index(ROOT_MANAGED_START)
            end = existing.index(ROOT_MANAGED_END, start) + len(ROOT_MANAGED_END)
            prefix = existing[:start].rstrip()
            suffix = existing[end:]
            return prefix + ("\n\n" if prefix else "") + block + suffix
        if existing.strip() in {GPT_POLICY_TEXT.strip(), LEGACY_V1_POLICY_TEXT.strip()}:
            return block + "\n"
        prefix = existing.rstrip()
        return (prefix + "\n\n" if prefix else "") + block + "\n"

    @staticmethod
    def _read_meta(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _migration_base_for_update(self, root: Path) -> str:
        existing = self._read_meta(root / POLICY_META_PATH)
        if int(existing.get("version", 0) or 0) == POLICY_VERSION:
            current = str(existing.get("migration_base_sha", "")).strip().lower()
            if _SHA_RE.fullmatch(current):
                return current
        value = self._run(["git", "rev-parse", "HEAD"], cwd=root).strip().lower()
        if not _SHA_RE.fullmatch(value):
            raise ValueError("cannot determine policy-v2 migration base commit")
        return value

    def _write_policy_files(self, root: Path, migration_base_sha: str | None = None) -> None:
        managed_policy = root / POLICY_RELATIVE_PATH
        managed_policy.parent.mkdir(parents=True, exist_ok=True)
        with managed_policy.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(GPT_POLICY_TEXT)

        detail = root / SALAMANDA_DETAIL_PATH
        detail.parent.mkdir(parents=True, exist_ok=True)
        with detail.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(SALAMANDA_DETAIL_TEXT)

        migration_base = str(migration_base_sha or "").strip().lower()
        if migration_base and not _SHA_RE.fullmatch(migration_base):
            raise ValueError("invalid policy-v2 migration_base_sha")

        meta = root / POLICY_META_PATH
        meta.write_text(
            json.dumps(
                {
                    "rule": POLICY_NAME,
                    "version": POLICY_VERSION,
                    "sha256": self.policy_hash,
                    "salamanda_detail_sha256": self.detail_hash,
                    "legacy_v1_sha256": _LEGACY_V1_SHA256,
                    "migration_base_sha": migration_base,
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

    def policy_status(self, repo_root: Path) -> dict[str, Any]:
        policy_path = repo_root / POLICY_RELATIVE_PATH
        detail_path = repo_root / SALAMANDA_DETAIL_PATH
        if not policy_path.is_file():
            return {
                "status": "missing",
                "version": POLICY_VERSION,
                "sha256": self.policy_hash,
                "salamanda_detail_sha256": self.detail_hash,
            }
        actual_policy = self._canonical_text_hash(policy_path)
        if actual_policy != self.policy_hash:
            return {
                "status": "outdated",
                "version": POLICY_VERSION,
                "sha256": self.policy_hash,
                "actual_sha256": actual_policy,
                "salamanda_detail_sha256": self.detail_hash,
            }
        if not detail_path.is_file():
            return {
                "status": "detail-missing",
                "version": POLICY_VERSION,
                "sha256": self.policy_hash,
                "actual_sha256": actual_policy,
                "salamanda_detail_sha256": self.detail_hash,
            }
        actual_detail = self._canonical_text_hash(detail_path)
        if actual_detail != self.detail_hash:
            return {
                "status": "detail-outdated",
                "version": POLICY_VERSION,
                "sha256": self.policy_hash,
                "actual_sha256": actual_policy,
                "salamanda_detail_sha256": self.detail_hash,
                "actual_salamanda_detail_sha256": actual_detail,
            }

        meta = self._read_meta(repo_root / POLICY_META_PATH)
        if (
            meta.get("rule") != POLICY_NAME
            or int(meta.get("version", 0) or 0) != POLICY_VERSION
            or meta.get("sha256") != self.policy_hash
            or meta.get("salamanda_detail_sha256") != self.detail_hash
            or meta.get("legacy_v1_sha256") != _LEGACY_V1_SHA256
        ):
            return {
                "status": "metadata-outdated",
                "version": POLICY_VERSION,
                "sha256": self.policy_hash,
                "actual_sha256": actual_policy,
                "salamanda_detail_sha256": self.detail_hash,
                "actual_salamanda_detail_sha256": actual_detail,
            }
        return {
            "status": "current",
            "version": POLICY_VERSION,
            "sha256": self.policy_hash,
            "actual_sha256": actual_policy,
            "salamanda_detail_sha256": self.detail_hash,
            "actual_salamanda_detail_sha256": actual_detail,
            "migration_base_sha": str(meta.get("migration_base_sha", "")),
        }

    @staticmethod
    def _task_policy_table(task_path: Path) -> dict[str, Any]:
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
        return policy

    def _legacy_task_is_grandfathered(self, repo_root: Path, task_path: Path) -> bool:
        meta = self._read_meta(repo_root / POLICY_META_PATH)
        migration_base = str(meta.get("migration_base_sha", "")).strip().lower()
        if not _SHA_RE.fullmatch(migration_base):
            return False
        try:
            relative = task_path.resolve().relative_to(repo_root.resolve())
        except ValueError:
            return False
        proc = subprocess.run(
            ["git", "log", "-1", "--format=%H", "--", str(relative)],
            cwd=repo_root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        task_commit = proc.stdout.strip().lower()
        if proc.returncode != 0 or not _SHA_RE.fullmatch(task_commit):
            return False
        ancestry = subprocess.run(
            ["git", "merge-base", "--is-ancestor", task_commit, migration_base],
            cwd=repo_root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        return ancestry.returncode == 0

    def validate_task_policy(self, repo_id: str, repo_root: Path, task_path: Path, task: Any) -> None:
        if not self.policy_required(repo_id):
            return
        status = self.policy_status(repo_root)
        if status["status"] != "current":
            raise ValueError(
                f"managed GPT policy is {status['status']}; update {POLICY_RELATIVE_PATH} and {SALAMANDA_DETAIL_PATH} before executing tasks"
            )

        policy = self._task_policy_table(task_path)
        if str(policy.get("rule", "")) != POLICY_NAME:
            raise ValueError(f"task policy.rule must be {POLICY_NAME!r}")
        if policy.get("acknowledged") is not True:
            raise ValueError("task policy.acknowledged must be true")

        version = int(policy.get("version", 0) or 0)
        if version == POLICY_VERSION:
            if str(policy.get("sha256", "")) != self.policy_hash:
                raise ValueError("task policy.sha256 does not match the active Salamanda policy v2")
            if str(policy.get("salamanda_detail_sha256", "")) != self.detail_hash:
                raise ValueError(
                    "task policy.salamanda_detail_sha256 does not match the active Salamanda GPT manual"
                )
        elif version == 1:
            if str(policy.get("sha256", "")) != _LEGACY_V1_SHA256:
                raise ValueError("legacy task policy.sha256 does not match Salamanda policy v1")
            if not self._legacy_task_is_grandfathered(repo_root, task_path):
                raise ValueError(
                    "policy v1 is accepted only for an unchanged task that existed before the repository migrated to policy v2; author a new task ID acknowledging v2"
                )
        else:
            raise ValueError(f"task policy.version must be {POLICY_VERSION} for newly authored tasks")

        if not getattr(task, "steps", ()):
            raise ValueError("managed tasks must use explicit [[steps]]; legacy agent mode is not allowed")
        if not getattr(task, "evaluators", ()):
            raise ValueError("managed tasks require at least one deterministic [[evaluators]] check")
        allowed = tuple(getattr(task, "allowed_paths", ()))
        if not allowed or allowed == ("**",) or "**" in allowed:
            raise ValueError("managed tasks must use explicit allowed_paths; unrestricted '**' is not allowed")

        repo = self.effective().get(repo_id)
        result_branch = _canonical_branch_name(getattr(task, "result_branch", ""))
        protected_branches = {
            _canonical_branch_name(getattr(task, "base_branch", None)),
            _canonical_branch_name(repo.branch if repo is not None else None),
        }
        protected_branches.discard("")
        if result_branch in protected_branches:
            raise ValueError(
                "managed task result_branch must be a separate branch and may not equal the configured/base source branch"
            )

        destructive_patterns = (
            "rm -rf",
            "git clean -fd",
            "git clean -df",
            "git reset --hard",
            "mkfs",
            "drop database",
            "truncate table",
        )
        joined = "\n".join(" ".join(step.argv).lower() for step in task.steps)
        destructive = any(pattern in joined for pattern in destructive_patterns)
        if destructive:
            authorized = policy.get("destructive_authorized") is True
            recovery = str(policy.get("recovery_plan", "")).strip()
            if not authorized or len(recovery) < 20:
                raise ValueError(
                    "destructive command detected: set policy.destructive_authorized=true and provide a concrete recovery_plan"
                )

    def initialize_empty_remote(self, repo: ManagedRepo) -> dict[str, Any]:
        result = super().initialize_empty_remote(repo)
        result.update(
            {
                "version": POLICY_VERSION,
                "sha256": self.policy_hash,
                "salamanda_detail_sha256": self.detail_hash,
            }
        )
        return result

    def install_policy_to_remote(self, repo: ManagedRepo) -> dict[str, Any]:
        repo = self.validate_candidate(repo)
        remote = self.validate_remote(repo.url, repo.branch)
        if remote["empty"]:
            return self.initialize_empty_remote(repo)

        management_root = self._management_root()
        with tempfile.TemporaryDirectory(prefix=f"policy-{repo.id}-", dir=management_root) as tmp_name:
            root = Path(tmp_name)
            self._run(
                [
                    "git",
                    "clone",
                    "--filter=blob:none",
                    "--no-tags",
                    "--branch",
                    repo.branch,
                    repo.url,
                    str(root),
                ],
                timeout=600,
            )
            self._run(["git", "config", "user.name", "Salamanda Manager"], cwd=root)
            self._run(
                ["git", "config", "user.email", "salamanda-manager@localhost"],
                cwd=root,
            )

            migration_base = self._migration_base_for_update(root)
            self._write_policy_files(root, migration_base)

            self._run(
                [
                    "git",
                    "add",
                    "-f",
                    "--",
                    POLICY_RELATIVE_PATH,
                    SALAMANDA_DETAIL_PATH,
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
                check=False,
            ).returncode != 0
            if changed:
                self._run(
                    [
                        "git",
                        "commit",
                        "-m",
                        f"chore: install Salamanda GPT policy v{POLICY_VERSION}",
                    ],
                    cwd=root,
                    timeout=180,
                )
                self._run(
                    ["git", "push", "origin", f"HEAD:{repo.branch}"],
                    cwd=root,
                    timeout=600,
                )
            commit = self._run(["git", "rev-parse", "HEAD"], cwd=root).strip()
            return {
                "changed": changed,
                "initialized": False,
                "version": POLICY_VERSION,
                "commit": commit,
                "sha256": self.policy_hash,
                "salamanda_detail_sha256": self.detail_hash,
                "migration_base_sha": migration_base,
            }
