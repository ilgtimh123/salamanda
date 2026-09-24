from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import subprocess
import tempfile
import unittest

from salamanda.policy_v2 import POLICY_SHA256, POLICY_VERSION, SALAMANDA_DETAIL_SHA256
from salamanda.repository_manager import GPT_POLICY_TEXT as LEGACY_V1_POLICY_TEXT
from salamanda.repository_manager_v062 import RepositoryRegistry
from salamanda.task import parse_task


LEGACY_V1_SHA256 = sha256(LEGACY_V1_POLICY_TEXT.encode("utf-8")).hexdigest()


class PolicyV2Tests(unittest.TestCase):
    def _git(self, root: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        if proc.returncode != 0:
            self.fail(f"git {' '.join(args)} failed: {proc.stdout}")
        return proc.stdout.strip()

    def _registry(self, workspace: Path) -> RepositoryRegistry:
        registry = RepositoryRegistry(workspace)
        registry.upsert(
            repo_id="demo",
            url="https://github.com/example/demo.git",
            branch="main",
            enforce_policy=True,
            install_policy=True,
        )
        return registry

    def _v2_task(self, path: Path, registry: RepositoryRegistry, task_id: str = "TASK-V2-001") -> None:
        path.write_text(
            f'''+++
id = "{task_id}"
status = "pending"
result_branch = "agent/{task_id}"
allowed_paths = ["reports/**"]

[policy]
rule = "GPT_MUST_READ_BEFORE_DOING"
version = {POLICY_VERSION}
sha256 = "{registry.policy_hash}"
salamanda_detail_sha256 = "{registry.detail_hash}"
acknowledged = true

[[steps]]
id = "run"
argv = ["python", "run.py"]

[[evaluators]]
id = "result"
type = "file_exists"
path = "reports/result.json"
+++
run
''',
            encoding="utf-8",
        )

    def _v1_task(self, path: Path, task_id: str) -> None:
        path.write_text(
            f'''+++
id = "{task_id}"
status = "pending"
result_branch = "agent/{task_id}"
allowed_paths = ["reports/**"]

[policy]
rule = "GPT_MUST_READ_BEFORE_DOING"
version = 1
sha256 = "{LEGACY_V1_SHA256}"
acknowledged = true

[[steps]]
id = "run"
argv = ["python", "run.py"]

[[evaluators]]
id = "result"
type = "file_exists"
path = "reports/result.json"
+++
run
''',
            encoding="utf-8",
        )

    def test_policy_status_requires_both_policy_and_detail_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            registry = self._registry(workspace)
            root = workspace / "repos" / "demo"
            root.mkdir(parents=True)
            registry._write_policy_files(root, "a" * 40)

            status = registry.policy_status(root)
            self.assertEqual(status["status"], "current")
            self.assertEqual(status["version"], 2)
            self.assertEqual(status["sha256"], POLICY_SHA256)
            self.assertEqual(status["salamanda_detail_sha256"], SALAMANDA_DETAIL_SHA256)
            self.assertEqual(status["migration_base_sha"], "a" * 40)

    def test_new_v2_task_must_acknowledge_manual_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            registry = self._registry(workspace)
            root = workspace / "repos" / "demo"
            tasks = root / ".agent" / "tasks"
            tasks.mkdir(parents=True)
            registry._write_policy_files(root, "a" * 40)
            task_path = tasks / "TASK-V2-001.md"
            self._v2_task(task_path, registry)
            registry.validate_task_policy("demo", root, task_path, parse_task(task_path))

            text = task_path.read_text(encoding="utf-8").replace(
                registry.detail_hash,
                "0" * 64,
            )
            task_path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "salamanda_detail_sha256"):
                registry.validate_task_policy("demo", root, task_path, parse_task(task_path))

    def test_legacy_v1_is_grandfathered_only_before_migration_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            registry = self._registry(workspace)
            root = workspace / "repos" / "demo"
            tasks = root / ".agent" / "tasks"
            tasks.mkdir(parents=True)
            self._git(root, "init", "-b", "main")
            self._git(root, "config", "user.name", "Test")
            self._git(root, "config", "user.email", "test@example.invalid")

            old_path = tasks / "TASK-V1-OLD.md"
            self._v1_task(old_path, "TASK-V1-OLD")
            self._git(root, "add", ".agent/tasks/TASK-V1-OLD.md")
            self._git(root, "commit", "-m", "add old task")
            migration_base = self._git(root, "rev-parse", "HEAD")

            registry._write_policy_files(root, migration_base)
            registry.validate_task_policy("demo", root, old_path, parse_task(old_path))

            new_path = tasks / "TASK-V1-NEW.md"
            self._v1_task(new_path, "TASK-V1-NEW")
            self._git(root, "add", "-A")
            self._git(root, "commit", "-m", "migrate policy and add new legacy task")

            with self.assertRaisesRegex(ValueError, "existed before"):
                registry.validate_task_policy("demo", root, new_path, parse_task(new_path))
            # The unchanged pre-migration task remains valid after later commits.
            registry.validate_task_policy("demo", root, old_path, parse_task(old_path))


if __name__ == "__main__":
    unittest.main()
