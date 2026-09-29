from __future__ import annotations

from pathlib import Path
import json
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

if "fcntl" not in sys.modules:
    try:
        import fcntl  # noqa: F401
    except ModuleNotFoundError:
        fcntl_stub = types.ModuleType("fcntl")
        fcntl_stub.LOCK_EX = 2
        fcntl_stub.LOCK_NB = 4
        fcntl_stub.LOCK_UN = 8
        fcntl_stub.flock = lambda _fd, _flags: None
        sys.modules["fcntl"] = fcntl_stub

from salamanda.config import AgentConfig, Config, ControllerConfig, ExecutionConfig, RepoConfig
from salamanda.managed_controller import ManagedController
from salamanda.repository_manager import (
    GPT_POLICY_TEXT,
    POLICY_META_PATH,
    POLICY_NAME,
    POLICY_RELATIVE_PATH,
    POLICY_VERSION,
    ManagedRepo,
)


class _FakeGit:
    def __init__(self, root: Path, sha: str = "a" * 40):
        self.root = root
        self.sha = sha

    def fetch_and_ff(self) -> str:
        return self.sha


def _config(root: Path) -> Config:
    return Config(
        controller=ControllerConfig(workspace_root=root),
        agent=AgentConfig(command=("python3", "-m", "salamanda.stub_agent")),
        execution=ExecutionConfig(),
        repos=(
            RepoConfig(
                id="demo",
                url="https://github.com/example/demo.git",
                branch="main",
            ),
        ),
    )


def _install_policy(controller: ManagedController, repo_root: Path) -> None:
    managed = ManagedRepo(
        id="demo",
        url="https://github.com/example/demo.git",
        branch="main",
        enabled=True,
        enforce_policy=True,
        install_policy=True,
    )
    controller.registry._save_snapshot({"demo": managed}, set())
    policy = repo_root / POLICY_RELATIVE_PATH
    policy.parent.mkdir(parents=True, exist_ok=True)
    with policy.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(GPT_POLICY_TEXT)
    (repo_root / POLICY_META_PATH).write_text(
        json.dumps(
            {
                "rule": POLICY_NAME,
                "version": POLICY_VERSION,
                "sha256": controller.registry.policy_hash,
            }
        ),
        encoding="utf-8",
    )


def _write_task(path: Path, *, destructive: bool) -> None:
    argv = (
        '["python3", "-c", "from pathlib import Path; Path(\'out.zip\').unlink(missing_ok=True)"]'
        if destructive
        else '["python3", "-c", "print(\'zipfile.ZipFile(path, mode=w) replaces the archive\')"]'
    )
    path.write_text(
        f'''+++
id = "TASK-ZIP-001"
status = "pending"
result_branch = "agent/TASK-ZIP-001"
allowed_paths = ["reports/TASK-ZIP-001/**"]
commit_message = "test: zip task"

[policy]
rule = "{POLICY_NAME}"
version = {POLICY_VERSION}
sha256 = "{{policy_hash}}"
acknowledged = true

[[steps]]
id = "package"
argv = {argv}
cwd = "."
resource_group = "default"
idempotent = true
max_attempts = 1
success_exit_codes = [0]

[[evaluators]]
id = "manifest"
type = "file_exists"
severity = "error"
path = "reports/TASK-ZIP-001/transport_manifest.json"
+++
Package a review ZIP.
''',
        encoding="utf-8",
    )


class DiscoveryRejectionTests(unittest.TestCase):
    def test_invalid_destructive_task_is_durable_rejected_before_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mount_patch = patch.object(type(root), "is_mount", return_value=True)
            mount_patch.start()
            controller = ManagedController(_config(root))
            try:
                repo_root = root / "repos" / "demo"
                task_path = repo_root / ".agent" / "tasks" / "TASK-ZIP-001.md"
                task_path.parent.mkdir(parents=True)
                _install_policy(controller, repo_root)
                _write_task(task_path, destructive=True)
                task_path.write_text(
                    task_path.read_text(encoding="utf-8").replace(
                        "{policy_hash}", controller.registry.policy_hash
                    ),
                    encoding="utf-8",
                )

                rr = controller.repos["demo"]
                rr.git = _FakeGit(repo_root)
                controller.scan_repo(rr)

                row = controller.state.get_task("demo", "TASK-ZIP-001")
                self.assertEqual(row.status, "discovery_rejected")
                self.assertEqual(row.source_sha, "a" * 40)
                self.assertEqual(row.source_path, ".agent/tasks/TASK-ZIP-001.md")
                self.assertEqual(row.rejection_stage, "policy_validation")
                self.assertEqual(row.rejection_error_class, "ValueError")
                self.assertEqual(row.retriable, 0)
                self.assertIn("destructive command detected", row.last_error or "")
                self.assertEqual(controller.state.list_ready(3), [])
                self.assertEqual(controller.state.list_steps("demo", "TASK-ZIP-001"), [])
                controller._dispatch()
                self.assertEqual(controller.active, {})
            finally:
                controller.close()
                mount_patch.stop()

    def test_fixed_same_task_id_can_progress_without_duplicate_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mount_patch = patch.object(type(root), "is_mount", return_value=True)
            mount_patch.start()
            controller = ManagedController(_config(root))
            try:
                repo_root = root / "repos" / "demo"
                task_path = repo_root / ".agent" / "tasks" / "TASK-ZIP-001.md"
                task_path.parent.mkdir(parents=True)
                _install_policy(controller, repo_root)
                rr = controller.repos["demo"]
                rr.git = _FakeGit(repo_root)

                _write_task(task_path, destructive=True)
                task_path.write_text(
                    task_path.read_text(encoding="utf-8").replace(
                        "{policy_hash}", controller.registry.policy_hash
                    ),
                    encoding="utf-8",
                )
                controller.scan_repo(rr)
                rejected = controller.state.get_task("demo", "TASK-ZIP-001")
                self.assertEqual(rejected.status, "discovery_rejected")

                _write_task(task_path, destructive=False)
                task_path.write_text(
                    task_path.read_text(encoding="utf-8").replace(
                        "{policy_hash}", controller.registry.policy_hash
                    ),
                    encoding="utf-8",
                )
                rr.git.sha = "b" * 40
                controller.scan_repo(rr)

                row = controller.state.get_task("demo", "TASK-ZIP-001")
                self.assertEqual(row.status, "pending")
                self.assertEqual(row.source_sha, "b" * 40)
                self.assertNotEqual(row.spec_hash, rejected.spec_hash)
                self.assertEqual(row.last_error, None)
                self.assertEqual(row.rejection_stage, None)
                self.assertEqual(
                    [step.step_id for step in controller.state.list_steps("demo", "TASK-ZIP-001")],
                    ["package"],
                )
                controller.scan_repo(rr)
                self.assertEqual(
                    [step.step_id for step in controller.state.list_steps("demo", "TASK-ZIP-001")],
                    ["package"],
                )
            finally:
                controller.close()
                mount_patch.stop()


if __name__ == "__main__":
    unittest.main()
