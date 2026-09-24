from pathlib import Path
import json
import tempfile
import unittest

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
    def __init__(self, root: Path):
        self.root = root

    def fetch_and_ff(self) -> str:
        return "a" * 40


class ManagedPolicyTransitionTests(unittest.TestCase):
    def test_adopting_policy_invalidates_already_queued_unmanaged_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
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
            controller = ManagedController(cfg)
            try:
                repo_root = root / "repos" / "demo"
                task_path = repo_root / ".agent" / "tasks" / "TASK-001.md"
                task_path.parent.mkdir(parents=True)
                task_path.write_text(
                    '''+++
id = "TASK-001"
status = "pending"
allowed_paths = ["src/**"]

[[steps]]
id = "run"
argv = ["python3", "-c", "print(1)"]
cwd = "."
resource_group = "default"
idempotent = true
max_attempts = 1
success_exit_codes = [0]

[[evaluators]]
id = "proof"
type = "file_exists"
severity = "error"
path = "src/proof.txt"
+++
Old unmanaged task.
''',
                    encoding="utf-8",
                )
                rr = controller.repos["demo"]
                rr.git = _FakeGit(repo_root)
                controller.scan_repo(rr)
                self.assertEqual(controller.state.get_task("demo", "TASK-001").status, "pending")
                self.assertIn(("demo", "TASK-001"), controller._task_specs)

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
                policy.write_text(GPT_POLICY_TEXT, encoding="utf-8")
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

                controller.scan_repo(rr)
                self.assertEqual(controller.state.get_task("demo", "TASK-001").status, "needs_gpt")
                self.assertNotIn(("demo", "TASK-001"), controller._task_specs)
            finally:
                controller.close()


if __name__ == "__main__":
    unittest.main()
