from __future__ import annotations

from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from salamanda.repository_manager import ManagedRepo
from salamanda.repository_manager_v061 import (
    POLICY_META_PATH,
    POLICY_RELATIVE_PATH,
    PROJECT_CONTEXT_PATH,
    ROOT_POLICY_PATH,
    RepositoryRegistry,
)


class EmptyRepositoryBootstrapTests(unittest.TestCase):
    def test_validate_remote_accepts_truly_empty_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            with patch.object(registry, "_run", return_value="") as run:
                result = registry.validate_remote(
                    "https://github.com/example/empty.git"
                )

            self.assertTrue(result["empty"])
            self.assertTrue(result["requires_initialization"])
            self.assertEqual(result["status"], "empty")
            self.assertEqual(result["branch"], "main")
            self.assertEqual(result["head_sha"], "")
            run.assert_called_once()

    def test_validate_remote_keeps_existing_default_branch(self):
        output = (
            "ref: refs/heads/master\tHEAD\n"
            "0123456789abcdef0123456789abcdef01234567\tHEAD\n"
            "0123456789abcdef0123456789abcdef01234567\trefs/heads/master\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            with patch.object(registry, "_run", return_value=output):
                result = registry.validate_remote(
                    "https://github.com/example/existing.git"
                )

            self.assertFalse(result["empty"])
            self.assertEqual(result["status"], "ready")
            self.assertEqual(result["branch"], "master")
            self.assertEqual(
                result["head_sha"],
                "0123456789abcdef0123456789abcdef01234567",
            )

    def test_validate_remote_does_not_treat_missing_branch_as_empty(self):
        output = (
            "ref: refs/heads/master\tHEAD\n"
            "0123456789abcdef0123456789abcdef01234567\tHEAD\n"
            "0123456789abcdef0123456789abcdef01234567\trefs/heads/master\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            with patch.object(registry, "_run", return_value=output):
                with self.assertRaisesRegex(ValueError, "branch 'main' does not exist"):
                    registry.validate_remote(
                        "https://github.com/example/existing.git",
                        "main",
                    )

    def test_empty_repository_requires_initialization_on_first_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            repo = ManagedRepo(
                id="empty",
                url="https://github.com/example/empty.git",
                branch="main",
                install_policy=False,
            )
            with patch.object(
                registry,
                "validate_remote",
                return_value={"empty": True},
            ):
                with self.assertRaisesRegex(ValueError, "requires initialization"):
                    registry.validate_candidate(repo)

    def test_install_policy_bootstraps_empty_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            repo = ManagedRepo(
                id="empty",
                url="https://github.com/example/empty.git",
                branch="main",
                install_policy=True,
                enforce_policy=True,
            )
            commands: list[tuple[list[str], Path | None]] = []
            snapshots = 0
            files_seen = False

            def fake_run(cmd, *, cwd=None, timeout=120):
                nonlocal snapshots, files_seen
                commands.append((list(cmd), cwd))
                if cmd[:4] == ["git", "ls-remote", "--symref", repo.url]:
                    snapshots += 1
                    return ""
                if cmd[:2] == ["git", "add"]:
                    self.assertIsNotNone(cwd)
                    root = Path(cwd)
                    self.assertTrue((root / "README.md").is_file())
                    self.assertTrue((root / POLICY_RELATIVE_PATH).is_file())
                    self.assertTrue((root / POLICY_META_PATH).is_file())
                    self.assertTrue((root / PROJECT_CONTEXT_PATH).is_file())
                    self.assertTrue((root / ROOT_POLICY_PATH).is_file())
                    files_seen = True
                    return ""
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n"
                return ""

            with patch.object(registry, "_run", side_effect=fake_run):
                result = registry.install_policy_to_remote(repo)

            self.assertTrue(files_seen)
            self.assertTrue(result["initialized"])
            self.assertTrue(result["changed"])
            self.assertEqual(result["branch"], "main")
            self.assertEqual(
                result["commit"],
                "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            )
            self.assertGreaterEqual(snapshots, 3)
            self.assertIn(
                ["git", "push", "origin", "HEAD:refs/heads/main"],
                [cmd for cmd, _cwd in commands],
            )

    def test_bootstrap_aborts_if_remote_changes_before_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            repo = ManagedRepo(
                id="empty",
                url="https://github.com/example/empty.git",
                branch="main",
                install_policy=True,
                enforce_policy=True,
            )
            ls_remote_calls = 0
            commands: list[list[str]] = []

            def fake_run(cmd, *, cwd=None, timeout=120):
                nonlocal ls_remote_calls
                commands.append(list(cmd))
                if cmd[:4] == ["git", "ls-remote", "--symref", repo.url]:
                    ls_remote_calls += 1
                    if ls_remote_calls >= 3:
                        return (
                            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                            "\trefs/heads/main\n"
                        )
                    return ""
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n"
                return ""

            with patch.object(registry, "_run", side_effect=fake_run):
                with self.assertRaisesRegex(ValueError, "changed while Salamanda"):
                    registry.install_policy_to_remote(repo)

            self.assertNotIn(
                ["git", "push", "origin", "HEAD:refs/heads/main"],
                commands,
            )


if __name__ == "__main__":
    unittest.main()
