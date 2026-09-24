from __future__ import annotations

from pathlib import Path
from unittest.mock import patch
import json
import os
import subprocess
import tempfile
import threading
import unittest

from fastapi.testclient import TestClient

from salamanda.config import (
    AgentConfig,
    Config,
    ControllerConfig,
    ExecutionConfig,
    RepoConfig,
)
from salamanda.controller import Controller
from salamanda.managed_controller import ManagedController
from salamanda.managed_state import ManagedStateDB
from salamanda.repository_manager import (
    GPT_POLICY_TEXT,
    POLICY_META_PATH,
    POLICY_NAME,
    POLICY_RELATIVE_PATH,
    POLICY_VERSION,
)
from salamanda.repository_manager_v061 import (
    ROOT_MANAGED_END,
    ROOT_MANAGED_START,
    RepositoryRegistry,
    SafeGitRepo,
)
from salamanda.state import StateDB
from salamanda.webapp_v06 import create_app


def make_cfg(root: Path, repos: tuple[RepoConfig, ...] = ()) -> Config:
    return Config(
        controller=ControllerConfig(workspace_root=root),
        agent=AgentConfig(command=("python3", "-m", "salamanda.stub_agent")),
        execution=ExecutionConfig(resource_groups=(("default", 2),)),
        repos=repos,
    )


class RepositoryRegistryHardeningTests(unittest.TestCase):
    def test_rejects_bad_poll_glob_and_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            base = dict(
                repo_id="demo",
                url="https://github.com/example/demo.git",
                branch="main",
            )
            with self.assertRaisesRegex(ValueError, "poll_seconds"):
                registry.upsert(**base, poll_seconds=1)
            with self.assertRaisesRegex(ValueError, "task_glob"):
                registry.upsert(**base, task_glob="../tasks/*.md")
            with self.assertRaisesRegex(ValueError, "branch"):
                registry.upsert(**{**base, "branch": "bad..branch"})

    def test_retained_clone_cannot_be_rebound_to_another_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clone = root / "repos" / "demo"
            clone.mkdir(parents=True)
            subprocess.run(["git", "init", "-q"], cwd=clone, check=True)
            subprocess.run(
                ["git", "remote", "add", "origin", "https://github.com/example/old.git"],
                cwd=clone,
                check=True,
            )
            registry = RepositoryRegistry(root)
            with self.assertRaisesRegex(ValueError, "retained clone"):
                registry.upsert(
                    repo_id="demo",
                    url="https://github.com/example/new.git",
                    branch="main",
                )
            safe = SafeGitRepo(
                clone,
                "https://github.com/example/new.git",
                "main",
            )
            with self.assertRaisesRegex(Exception, "origin does not match"):
                safe.ensure_clone()

    def test_registered_id_cannot_be_rebound_before_clone_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            registry.upsert(
                repo_id="demo",
                url="https://github.com/example/old.git",
                branch="main",
            )
            self.assertFalse((Path(tmp) / "repos" / "demo").exists())
            with self.assertRaisesRegex(ValueError, "already registered"):
                registry.upsert(
                    repo_id="demo",
                    url="https://github.com/another-owner/new.git",
                    branch="main",
                )
            self.assertEqual(
                registry.get("demo").url,
                "https://github.com/example/old.git",
            )

    def test_root_policy_block_preserves_user_content_and_is_idempotent(self):
        original = "# Project rules\n\nKeep this user-owned rule.\n"
        merged = RepositoryRegistry._merge_root_policy(original)
        self.assertIn("Keep this user-owned rule.", merged)
        self.assertIn(ROOT_MANAGED_START, merged)
        self.assertIn(ROOT_MANAGED_END, merged)
        self.assertIn("# GPT MUST READ BEFORE DOING", merged)
        self.assertEqual(RepositoryRegistry._merge_root_policy(merged), merged)

    def test_policy_status_requires_matching_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = RepositoryRegistry(root)
            policy = root / POLICY_RELATIVE_PATH
            policy.parent.mkdir(parents=True)
            policy.write_text(GPT_POLICY_TEXT, encoding="utf-8")
            self.assertEqual(registry.policy_status(root)["status"], "metadata-missing")

            meta = root / POLICY_META_PATH
            meta.write_text(json.dumps({"rule": POLICY_NAME, "version": 0, "sha256": "bad"}), encoding="utf-8")
            self.assertEqual(registry.policy_status(root)["status"], "metadata-outdated")

            meta.write_text(
                json.dumps(
                    {
                        "rule": POLICY_NAME,
                        "version": POLICY_VERSION,
                        "sha256": registry.policy_hash,
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(registry.policy_status(root)["status"], "current")

    def test_registry_mutations_do_not_lose_parallel_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RepositoryRegistry(Path(tmp))
            errors: list[Exception] = []

            def add(name: str):
                try:
                    registry.upsert(
                        repo_id=name,
                        url=f"https://github.com/example/{name}.git",
                        branch="main",
                    )
                except Exception as exc:  # pragma: no cover - asserted below
                    errors.append(exc)

            threads = [threading.Thread(target=add, args=(f"repo{i}",)) for i in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertEqual(set(registry.effective()), {f"repo{i}" for i in range(8)})


class ManagedStateTests(unittest.TestCase):
    def test_suspension_blocks_atomic_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = ManagedStateDB(Path(tmp) / "state.sqlite3")
            try:
                state.upsert_discovered("demo", "TASK-1", "hash", "agent/TASK-1")
                state.set_repo_suspended("demo", True)
                self.assertIsNone(state.claim_task("demo", "TASK-1", 3))
                self.assertEqual(state.get_task("demo", "TASK-1").status, "pending")
                state.set_repo_suspended("demo", False)
                self.assertEqual(state.claim_task("demo", "TASK-1", 3), 1)
                self.assertEqual(state.get_task("demo", "TASK-1").status, "running")
            finally:
                state.close()


class ControllerHardeningTests(unittest.TestCase):
    def test_controller_can_idle_with_zero_repositories(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(Path(tmp))
            controller = Controller(cfg)
            try:
                self.assertEqual(controller.repos, {})
            finally:
                controller.close()

    def test_runtime_mount_guard_fails_closed_if_mount_disappears(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            controller = ManagedController(make_cfg(root))
            try:
                fake_mount = root / "not-a-real-mount"
                fake_mount.mkdir()
                controller._workspace_mountpoint = fake_mount
                with self.assertRaisesRegex(RuntimeError, "workspace mount disappeared"):
                    controller._assert_workspace_mount()
            finally:
                controller.close()

    def test_deferred_remove_is_retried_after_active_repo_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(
                root,
                (
                    RepoConfig(
                        id="demo",
                        url="https://github.com/example/demo.git",
                        branch="main",
                    ),
                ),
            )
            controller = ManagedController(cfg)
            try:
                controller.active_repos.add("demo")
                controller.registry.remove("demo")
                new_revision = controller.registry.revision()
                controller._sync_managed_repositories()
                self.assertIn("demo", controller.repos)
                self.assertNotEqual(controller._registry_revision, new_revision)

                controller.active_repos.clear()
                controller._sync_managed_repositories()
                self.assertNotIn("demo", controller.repos)
                self.assertEqual(controller._registry_revision, new_revision)
            finally:
                controller.close()

    def test_branch_change_invalidates_queued_snapshot_before_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_cfg(
                root,
                (
                    RepoConfig(
                        id="demo",
                        url="https://github.com/example/demo.git",
                        branch="main",
                    ),
                ),
            )
            controller = ManagedController(cfg)
            try:
                controller.state.upsert_discovered(
                    "demo", "TASK-STALE", "hash", "agent/TASK-STALE"
                )
                controller._task_specs[("demo", "TASK-STALE")] = object()

                controller.registry.upsert(
                    repo_id="demo",
                    url="https://github.com/example/demo.git",
                    branch="feature/safe-switch",
                )
                controller._sync_managed_repositories()

                self.assertEqual(
                    controller.repos["demo"].cfg.branch,
                    "feature/safe-switch",
                )
                self.assertNotIn(("demo", "TASK-STALE"), controller._task_specs)
                self.assertEqual(
                    controller.state.get_task("demo", "TASK-STALE").status,
                    "needs_gpt",
                )
                controller._dispatch()
                self.assertEqual(controller.active, {})
            finally:
                controller.close()


class RepositoryWebHardeningTests(unittest.TestCase):
    def _cfg(self, root: Path) -> Config:
        return make_cfg(
            root,
            (
                RepoConfig(
                    id="demo",
                    url="https://github.com/example/demo.git",
                    branch="main",
                ),
            ),
        )

    def test_repository_page_renders_without_request_query_parameter(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"SALAMANDA_WEB_ALLOWED_HOSTS": "testserver,localhost,127.0.0.1"},
        ):
            app = create_app(self._cfg(Path(tmp)))
            with TestClient(app) as client:
                response = client.get("/repositories")
                self.assertEqual(response.status_code, 200)
                self.assertIn("Repository Manager", response.text)

    def test_removed_repo_disappears_from_repository_and_overview_apis(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"SALAMANDA_WEB_ALLOWED_HOSTS": "testserver,localhost,127.0.0.1"},
        ):
            root = Path(tmp)
            cfg = self._cfg(root)
            state = StateDB(root / "state.sqlite3")
            try:
                state.update_repo("demo", "abc")
                state.upsert_discovered("demo", "TASK-1", "hash", "agent/TASK-1")
            finally:
                state.close()

            app = create_app(cfg)
            with TestClient(app) as client:
                before = client.get("/api/overview").json()
                self.assertEqual(before["counts"]["queued"], 1)
                self.assertEqual([row["id"] for row in before["repos"]], ["demo"])

                removed = client.post(
                    "/api/repositories/demo/remove",
                    headers={"X-Salamanda-Control": "1"},
                    json={},
                )
                self.assertEqual(removed.status_code, 200, removed.text)
                self.assertEqual(removed.json()["cancelled_queued_tasks"], 1)

                repositories = client.get("/api/repositories").json()["repositories"]
                self.assertEqual(repositories, [])
                after = client.get("/api/overview").json()
                self.assertEqual(after["repos"], [])
                self.assertEqual(after["counts"]["queued"], 0)

    def test_disabled_repo_cannot_scan_and_unmanaged_repo_cannot_update_policy(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"SALAMANDA_WEB_ALLOWED_HOSTS": "testserver,localhost,127.0.0.1"},
        ):
            app = create_app(self._cfg(Path(tmp)))
            with TestClient(app) as client:
                policy = client.post(
                    "/api/repositories/demo/policy/update",
                    headers={"X-Salamanda-Control": "1"},
                    json={},
                )
                self.assertEqual(policy.status_code, 409)

                disabled = client.post(
                    "/api/repositories/demo/disable",
                    headers={"X-Salamanda-Control": "1"},
                    json={},
                )
                self.assertEqual(disabled.status_code, 200, disabled.text)
                scan = client.post(
                    "/api/repositories/demo/scan",
                    headers={"X-Salamanda-Control": "1"},
                    json={},
                )
                self.assertEqual(scan.status_code, 409)


if __name__ == "__main__":
    unittest.main()
