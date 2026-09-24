from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from salamanda.config import AgentConfig, Config, ControllerConfig, ExecutionConfig, RepoConfig
from salamanda.managed_controller import ManagedController
from salamanda.managed_state import ManagedStateDB
from salamanda.repository_manager import (
    GPT_POLICY_TEXT,
    POLICY_META_PATH,
    POLICY_NAME,
    POLICY_RELATIVE_PATH,
    POLICY_VERSION,
)
from salamanda.repository_manager_v061 import RepositoryRegistry, SafeGitRepo
from salamanda.task import parse_task
from salamanda.webapp_v06 import create_app


def make_cfg(root: Path) -> Config:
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


class RegistryIdentityAuditTests(unittest.TestCase):
    def test_removed_repo_keeps_identity_tombstone_without_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = RepositoryRegistry(root)
            registry.upsert(
                repo_id="demo",
                url="https://github.com/example/old.git",
                branch="main",
            )
            self.assertFalse((root / "repos" / "demo").exists())

            registry.remove("demo")
            self.assertNotIn("demo", registry.effective())

            with self.assertRaisesRegex(ValueError, "already registered"):
                registry.upsert(
                    repo_id="demo",
                    url="https://github.com/example/new.git",
                    branch="main",
                )

            restored = registry.upsert(
                repo_id="demo",
                url="https://github.com/example/old.git",
                branch="main",
            )
            self.assertEqual(restored.url, "https://github.com/example/old.git")
            self.assertIn("demo", registry.effective())

    def test_clone_root_symlink_is_rejected_before_git_operations(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            root = Path(tmp)
            clone_root = root / "repos" / "demo"
            clone_root.parent.mkdir(parents=True)
            clone_root.symlink_to(Path(outside), target_is_directory=True)

            registry = RepositoryRegistry(root)
            with self.assertRaisesRegex(ValueError, "symlink"):
                registry.upsert(
                    repo_id="demo",
                    url="https://github.com/example/demo.git",
                    branch="main",
                )

            safe = SafeGitRepo(
                clone_root,
                "https://github.com/example/demo.git",
                "main",
            )
            with self.assertRaisesRegex(Exception, "symlink"):
                safe.ensure_clone()

    def test_clone_parent_symlink_is_rejected_before_git_operations(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            root = Path(tmp)
            repos_root = root / "repos"
            repos_root.symlink_to(Path(outside), target_is_directory=True)
            clone_root = repos_root / "demo"

            registry = RepositoryRegistry(root)
            with self.assertRaisesRegex(ValueError, "symlink"):
                registry.upsert(
                    repo_id="demo",
                    url="https://github.com/example/demo.git",
                    branch="main",
                )

            safe = SafeGitRepo(
                clone_root,
                "https://github.com/example/demo.git",
                "main",
            )
            with self.assertRaisesRegex(Exception, "symlink"):
                safe.ensure_clone()


class TaskBranchAuditTests(unittest.TestCase):
    def _write_task(self, root: Path, extra: str) -> Path:
        path = root / "TASK.md"
        path.write_text(
            "+++\n"
            'id = "TASK-001"\n'
            + extra
            + "+++\n"
            + "Audit branch validation.\n",
            encoding="utf-8",
        )
        return path

    def test_invalid_result_branch_is_rejected_before_git_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_task(Path(tmp), 'result_branch = "bad~branch"\n')
            with self.assertRaisesRegex(ValueError, "result_branch"):
                parse_task(path)

    def test_invalid_base_branch_is_rejected_before_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_task(Path(tmp), 'base_branch = "bad^branch"\n')
            with self.assertRaisesRegex(ValueError, "base_branch"):
                parse_task(path)


class ManagedResultBranchAuditTests(unittest.TestCase):
    def _policy_fixture(self, root: Path):
        registry = RepositoryRegistry(root)
        registry.upsert(
            repo_id="demo",
            url="https://github.com/example/demo.git",
            branch="main",
            enabled=True,
            enforce_policy=True,
            install_policy=True,
        )
        repo_root = root / "repo"
        policy_path = repo_root / POLICY_RELATIVE_PATH
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(GPT_POLICY_TEXT, encoding="utf-8")
        meta_path = repo_root / POLICY_META_PATH
        meta_path.write_text(
            json.dumps(
                {
                    "rule": POLICY_NAME,
                    "version": POLICY_VERSION,
                    "sha256": registry.policy_hash,
                }
            ),
            encoding="utf-8",
        )
        task_path = repo_root / ".agent" / "tasks" / "TASK-001.md"
        task_path.parent.mkdir(parents=True, exist_ok=True)
        task_path.write_text(
            "+++\n"
            'id = "TASK-001"\n'
            "[policy]\n"
            f'rule = "{POLICY_NAME}"\n'
            f"version = {POLICY_VERSION}\n"
            f'sha256 = "{registry.policy_hash}"\n'
            "acknowledged = true\n"
            "+++\n",
            encoding="utf-8",
        )
        return registry, repo_root, task_path

    @staticmethod
    def _task(result_branch: str, base_branch: str | None = None):
        return SimpleNamespace(
            result_branch=result_branch,
            base_branch=base_branch,
            allowed_paths=("src/**",),
            evaluators=(SimpleNamespace(id="check"),),
            steps=(SimpleNamespace(argv=("python3", "-c", "print(1)")),),
        )

    def test_managed_result_branch_cannot_equal_configured_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry, repo_root, task_path = self._policy_fixture(Path(tmp))
            with self.assertRaisesRegex(ValueError, "separate branch"):
                registry.validate_task_policy(
                    "demo",
                    repo_root,
                    task_path,
                    self._task("main"),
                )

    def test_managed_result_branch_cannot_equal_explicit_base_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry, repo_root, task_path = self._policy_fixture(Path(tmp))
            with self.assertRaisesRegex(ValueError, "separate branch"):
                registry.validate_task_policy(
                    "demo",
                    repo_root,
                    task_path,
                    self._task("feature/source", "feature/source"),
                )

    def test_managed_result_branch_allows_separate_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry, repo_root, task_path = self._policy_fixture(Path(tmp))
            registry.validate_task_policy(
                "demo",
                repo_root,
                task_path,
                self._task("agent/TASK-001"),
            )


class MountGuardAuditTests(unittest.TestCase):
    def test_dispatch_fails_closed_when_mount_disappears(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            controller = ManagedController(make_cfg(root))
            try:
                fake_mount = root / "not-a-real-mount"
                fake_mount.mkdir()
                controller._workspace_mountpoint = fake_mount
                with self.assertRaisesRegex(RuntimeError, "workspace mount disappeared"):
                    controller._dispatch()
            finally:
                controller.close()

    def test_reap_fails_closed_when_mount_disappears(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            controller = ManagedController(make_cfg(root))
            try:
                fake_mount = root / "not-a-real-mount"
                fake_mount.mkdir()
                controller._workspace_mountpoint = fake_mount
                with self.assertRaisesRegex(RuntimeError, "workspace mount disappeared"):
                    controller._reap()
            finally:
                controller.close()


class DashboardMutationAuditTests(unittest.TestCase):
    def _managed_registry(self, root: Path) -> RepositoryRegistry:
        registry = RepositoryRegistry(root, make_cfg(root).repos)
        registry.upsert(
            repo_id="demo",
            url="https://github.com/example/demo.git",
            branch="main",
            enabled=True,
            enforce_policy=True,
            install_policy=True,
        )
        return registry

    def test_policy_update_suspends_before_remote_push(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"SALAMANDA_WEB_ALLOWED_HOSTS": "testserver,localhost,127.0.0.1"},
        ):
            root = Path(tmp)
            self._managed_registry(root)
            state = ManagedStateDB(root / "state.sqlite3")
            try:
                state.upsert_discovered("demo", "TASK-1", "hash", "agent/TASK-1")
            finally:
                state.close()

            observed_claims: list[int | None] = []

            def fake_install(_self, _repo):
                probe = ManagedStateDB(root / "state.sqlite3")
                try:
                    observed_claims.append(probe.claim_task("demo", "TASK-1", 3))
                finally:
                    probe.close()
                return {"changed": False, "commit": "abc", "sha256": "test"}

            app = create_app(make_cfg(root))
            with patch.object(RepositoryRegistry, "install_policy_to_remote", fake_install):
                with TestClient(app) as client:
                    response = client.post(
                        "/api/repositories/demo/policy/update",
                        headers={"X-Salamanda-Control": "1"},
                        json={},
                    )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(observed_claims, [None])

            state = ManagedStateDB(root / "state.sqlite3")
            try:
                self.assertFalse(state.is_repo_suspended("demo"))
                self.assertEqual(state.get_task("demo", "TASK-1").status, "pending")
            finally:
                state.close()

    def test_policy_update_scan_failure_after_remote_operation_stays_suspended(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"SALAMANDA_WEB_ALLOWED_HOSTS": "testserver,localhost,127.0.0.1"},
        ):
            root = Path(tmp)
            self._managed_registry(root)
            app = create_app(make_cfg(root))

            with patch.object(
                RepositoryRegistry,
                "install_policy_to_remote",
                return_value={"changed": True, "commit": "abc", "sha256": "test"},
            ), patch.object(
                RepositoryRegistry,
                "request_scan",
                side_effect=ValueError("synthetic scan failure"),
            ):
                with TestClient(app) as client:
                    response = client.post(
                        "/api/repositories/demo/policy/update",
                        headers={"X-Salamanda-Control": "1"},
                        json={},
                    )
            self.assertEqual(response.status_code, 400, response.text)

            state = ManagedStateDB(root / "state.sqlite3")
            try:
                self.assertTrue(state.is_repo_suspended("demo"))
            finally:
                state.close()

    def test_activate_failure_after_remote_operation_stays_suspended(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"SALAMANDA_WEB_ALLOWED_HOSTS": "testserver,localhost,127.0.0.1"},
        ):
            root = Path(tmp)
            app = create_app(make_cfg(root))
            remote = {
                "url": "https://github.com/example/demo.git",
                "id": "demo",
                "branch": "main",
                "head_sha": "abc",
            }

            with patch.object(RepositoryRegistry, "validate_remote", return_value=remote), patch.object(
                RepositoryRegistry,
                "install_policy_to_remote",
                return_value={"changed": True, "commit": "abc", "sha256": "test"},
            ), patch.object(
                RepositoryRegistry,
                "upsert",
                side_effect=OSError("synthetic registry failure"),
            ):
                with TestClient(app) as client:
                    response = client.post(
                        "/api/repositories/activate",
                        headers={"X-Salamanda-Control": "1"},
                        json={
                            "id": "demo",
                            "url": "https://github.com/example/demo.git",
                            "branch": "main",
                            "enforce_policy": True,
                            "install_policy": True,
                        },
                    )
            self.assertEqual(response.status_code, 400, response.text)

            state = ManagedStateDB(root / "state.sqlite3")
            try:
                self.assertTrue(state.is_repo_suspended("demo"))
            finally:
                state.close()

    def test_repository_api_exposes_fail_closed_suspension(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"SALAMANDA_WEB_ALLOWED_HOSTS": "testserver,localhost,127.0.0.1"},
        ):
            root = Path(tmp)
            self._managed_registry(root)
            state = ManagedStateDB(root / "state.sqlite3")
            try:
                state.set_repo_suspended("demo", True)
            finally:
                state.close()

            app = create_app(make_cfg(root))
            with TestClient(app) as client:
                response = client.get("/api/repositories")
            self.assertEqual(response.status_code, 200, response.text)
            row = next(item for item in response.json()["repositories"] if item["id"] == "demo")
            self.assertTrue(row["suspended"])

    def test_enable_failure_after_registry_commit_stays_suspended(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"SALAMANDA_WEB_ALLOWED_HOSTS": "testserver,localhost,127.0.0.1"},
        ):
            root = Path(tmp)
            registry = self._managed_registry(root)
            registry.set_enabled("demo", False)
            state = ManagedStateDB(root / "state.sqlite3")
            try:
                state.set_repo_suspended("demo", True)
            finally:
                state.close()

            app = create_app(make_cfg(root))
            with patch.object(
                RepositoryRegistry,
                "request_scan",
                side_effect=ValueError("synthetic scan failure"),
            ):
                with TestClient(app) as client:
                    response = client.post(
                        "/api/repositories/demo/enable",
                        headers={"X-Salamanda-Control": "1"},
                        json={},
                    )
            self.assertEqual(response.status_code, 409, response.text)

            state = ManagedStateDB(root / "state.sqlite3")
            try:
                self.assertTrue(state.is_repo_suspended("demo"))
            finally:
                state.close()


if __name__ == "__main__":
    unittest.main()
