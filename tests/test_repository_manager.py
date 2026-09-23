from pathlib import Path

import pytest

from salamanda.config import RepoConfig
from salamanda.repository_manager import (
    GPT_POLICY_TEXT,
    POLICY_NAME,
    POLICY_RELATIVE_PATH,
    POLICY_VERSION,
    RepositoryRegistry,
)
from salamanda.task import parse_task


def test_normalize_github_repository_url(tmp_path: Path):
    registry = RepositoryRegistry(tmp_path)
    assert registry.normalize_url("owner/project") == "https://github.com/owner/project.git"
    assert registry.normalize_url("https://github.com/owner/project") == "https://github.com/owner/project.git"
    assert registry.derive_id("https://github.com/owner/project.git") == "project"
    with pytest.raises(ValueError):
        registry.normalize_url("https://example.com/owner/project")


def test_managed_repo_overrides_bootstrap_and_can_disable(tmp_path: Path):
    bootstrap = (
        RepoConfig(id="demo", url="https://github.com/example/demo.git", branch="main"),
    )
    registry = RepositoryRegistry(tmp_path, bootstrap)
    assert registry.effective()["demo"].enabled is True
    assert registry.effective()["demo"].enforce_policy is False

    registry.upsert(
        repo_id="demo",
        url="https://github.com/example/demo.git",
        branch="dev",
        enabled=True,
        enforce_policy=True,
        install_policy=True,
    )
    assert registry.effective()["demo"].branch == "dev"
    assert registry.policy_required("demo") is True

    registry.set_enabled("demo", False)
    assert registry.effective()["demo"].enabled is False
    assert registry.effective_configs() == ()


def _write_valid_managed_task(root: Path, policy_hash: str, *, destructive: bool = False) -> Path:
    policy = root / POLICY_RELATIVE_PATH
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(GPT_POLICY_TEXT, encoding="utf-8")
    task = root / ".agent" / "tasks" / "TASK-001.md"
    task.parent.mkdir(parents=True, exist_ok=True)
    argv = '["rm", "-rf", "build/cache"]' if destructive else '["python3", "-c", "print(1)"]'
    destructive_meta = (
        'destructive_authorized = true\nrecovery_plan = "Backup exists and build/cache is reproducible from source."\n'
        if destructive
        else ""
    )
    task.write_text(
        f'''+++
id = "TASK-001"
status = "pending"
base_branch = "main"
result_branch = "agent/TASK-001"
allowed_paths = ["src/**"]
timeout_minutes = 5
commit_message = "test: managed task"

[policy]
rule = "{POLICY_NAME}"
version = {POLICY_VERSION}
sha256 = "{policy_hash}"
acknowledged = true
{destructive_meta}
[[steps]]
id = "run"
argv = {argv}
cwd = "."
resource_group = "default"
timeout_minutes = 2
idempotent = true
max_attempts = 1
success_exit_codes = [0]

[[evaluators]]
id = "proof"
type = "file_exists"
severity = "error"
path = "src/proof.txt"
+++

# OBJECTIVE
Run the exact deterministic test step.

# DO NOT TOUCH
Anything outside src.

# ON FAILURE
Return control to GPT with logs.
''',
        encoding="utf-8",
    )
    return task


def test_policy_acknowledgement_is_enforced(tmp_path: Path):
    registry = RepositoryRegistry(tmp_path)
    registry.upsert(
        repo_id="demo",
        url="https://github.com/example/demo.git",
        branch="main",
        enforce_policy=True,
        install_policy=True,
    )
    repo_root = tmp_path / "repo"
    task_path = _write_valid_managed_task(repo_root, registry.policy_hash)
    task = parse_task(task_path)
    registry.validate_task_policy("demo", repo_root, task_path, task)

    text = task_path.read_text(encoding="utf-8").replace("acknowledged = true", "acknowledged = false")
    task_path.write_text(text, encoding="utf-8")
    task = parse_task(task_path)
    with pytest.raises(ValueError, match="acknowledged"):
        registry.validate_task_policy("demo", repo_root, task_path, task)


def test_destructive_step_requires_explicit_recovery_plan(tmp_path: Path):
    registry = RepositoryRegistry(tmp_path)
    registry.upsert(
        repo_id="demo",
        url="https://github.com/example/demo.git",
        branch="main",
        enforce_policy=True,
        install_policy=True,
    )
    repo_root = tmp_path / "repo"
    task_path = _write_valid_managed_task(repo_root, registry.policy_hash, destructive=True)
    task = parse_task(task_path)
    registry.validate_task_policy("demo", repo_root, task_path, task)

    text = task_path.read_text(encoding="utf-8").replace(
        'destructive_authorized = true\nrecovery_plan = "Backup exists and build/cache is reproducible from source."\n',
        "",
    )
    task_path.write_text(text, encoding="utf-8")
    task = parse_task(task_path)
    with pytest.raises(ValueError, match="destructive command"):
        registry.validate_task_policy("demo", repo_root, task_path, task)
