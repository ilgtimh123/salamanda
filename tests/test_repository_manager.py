from pathlib import Path
import tempfile
import unittest

from salamanda.config import RepoConfig
from salamanda.repository_manager import (
    GPT_POLICY_TEXT,
    POLICY_NAME,
    POLICY_RELATIVE_PATH,
    POLICY_VERSION,
    RepositoryRegistry,
)
from salamanda.task import parse_task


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


class RepositoryManagerTests(unittest.TestCase):
    def test_normalize_github_repository_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            self.assertEqual(
                registry.normalize_url("owner/project"),
                "https://github.com/owner/project.git",
            )
            self.assertEqual(
                registry.normalize_url("https://github.com/owner/project"),
                "https://github.com/owner/project.git",
            )
            self.assertEqual(
                registry.derive_id("https://github.com/owner/project.git"),
                "project",
            )
            with self.assertRaises(ValueError):
                registry.normalize_url("https://example.com/owner/project")

    def test_managed_repo_overrides_bootstrap_and_can_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            bootstrap = (
                RepoConfig(id="demo", url="https://github.com/example/demo.git", branch="main"),
            )
            registry = RepositoryRegistry(Path(tmp), bootstrap)
            self.assertTrue(registry.effective()["demo"].enabled)
            self.assertFalse(registry.effective()["demo"].enforce_policy)

            registry.upsert(
                repo_id="demo",
                url="https://github.com/example/demo.git",
                branch="dev",
                enabled=True,
                enforce_policy=True,
                install_policy=True,
            )
            self.assertEqual(registry.effective()["demo"].branch, "dev")
            self.assertTrue(registry.policy_required("demo"))

            registry.set_enabled("demo", False)
            self.assertFalse(registry.effective()["demo"].enabled)
            self.assertEqual(registry.effective_configs(), ())

    def test_remove_bootstrap_repo_disappears_and_reactivation_clears_tombstone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bootstrap = (
                RepoConfig(id="demo", url="https://github.com/example/demo.git", branch="main"),
            )
            clone = root / "repos" / "demo"
            clone.mkdir(parents=True)
            marker = clone / "keep.txt"
            marker.write_text("keep", encoding="utf-8")

            registry = RepositoryRegistry(root, bootstrap)
            self.assertIn("demo", registry.effective())

            registry.remove("demo")
            self.assertNotIn("demo", registry.effective())
            self.assertIsNone(registry.get("demo"))
            self.assertEqual(registry.effective_configs(), ())
            self.assertTrue(marker.exists(), "Remove must not delete the local clone")

            registry.upsert(
                repo_id="demo",
                url="https://github.com/example/demo.git",
                branch="main",
                enabled=True,
                enforce_policy=True,
                install_policy=True,
            )
            self.assertIn("demo", registry.effective())
            self.assertTrue(registry.effective()["demo"].enabled)
            self.assertTrue(registry.policy_required("demo"))

    def test_remove_nonbootstrap_managed_repo_disappears(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            registry.upsert(
                repo_id="demo",
                url="https://github.com/example/demo.git",
                branch="main",
                enabled=True,
                enforce_policy=True,
                install_policy=True,
            )
            self.assertIn("demo", registry.effective())
            registry.remove("demo")
            self.assertNotIn("demo", registry.effective())
            with self.assertRaises(KeyError):
                registry.remove("demo")

    def test_policy_acknowledgement_is_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = RepositoryRegistry(root)
            registry.upsert(
                repo_id="demo",
                url="https://github.com/example/demo.git",
                branch="main",
                enforce_policy=True,
                install_policy=True,
            )
            repo_root = root / "repo"
            task_path = _write_valid_managed_task(repo_root, registry.policy_hash)
            task = parse_task(task_path)
            registry.validate_task_policy("demo", repo_root, task_path, task)

            text = task_path.read_text(encoding="utf-8").replace(
                "acknowledged = true", "acknowledged = false"
            )
            task_path.write_text(text, encoding="utf-8")
            task = parse_task(task_path)
            with self.assertRaisesRegex(ValueError, "acknowledged"):
                registry.validate_task_policy("demo", repo_root, task_path, task)

    def test_destructive_step_requires_explicit_recovery_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = RepositoryRegistry(root)
            registry.upsert(
                repo_id="demo",
                url="https://github.com/example/demo.git",
                branch="main",
                enforce_policy=True,
                install_policy=True,
            )
            repo_root = root / "repo"
            task_path = _write_valid_managed_task(
                repo_root, registry.policy_hash, destructive=True
            )
            task = parse_task(task_path)
            registry.validate_task_policy("demo", repo_root, task_path, task)

            text = task_path.read_text(encoding="utf-8").replace(
                'destructive_authorized = true\nrecovery_plan = "Backup exists and build/cache is reproducible from source."\n',
                "",
            )
            task_path.write_text(text, encoding="utf-8")
            task = parse_task(task_path)
            with self.assertRaisesRegex(ValueError, "destructive command"):
                registry.validate_task_policy("demo", repo_root, task_path, task)


if __name__ == "__main__":
    unittest.main()
