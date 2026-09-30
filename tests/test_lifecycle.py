from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from salamanda.lifecycle import publish_task_lifecycle_status
from salamanda.state import StateDB


class _FakeRepo:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.calls = []

    def publish_status(self, task_id, payload, base_ref, status_root):
        self.calls.append((task_id, payload, base_ref, Path(status_root)))
        if self.fail:
            raise RuntimeError("push rejected")
        return f"status/{task_id}"


class LifecyclePublicationTests(unittest.TestCase):
    def _objects(self, root: Path):
        cfg = SimpleNamespace(
            execution=SimpleNamespace(backend="direct"),
            controller=SimpleNamespace(workspace_root=root),
        )
        repo_cfg = SimpleNamespace(id="demo", branch="main")
        task = SimpleNamespace(
            id="TASK-LIFE",
            spec_hash="hash",
            result_branch="agent/TASK-LIFE",
            base_branch=None,
        )
        return cfg, repo_cfg, task

    def test_lifecycle_publish_success_is_durable_and_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = StateDB(root / "state.sqlite3")
            try:
                state.upsert_discovered(
                    "demo",
                    "TASK-LIFE",
                    "hash",
                    "agent/TASK-LIFE",
                    source_sha="a" * 40,
                )
                cfg, repo_cfg, task = self._objects(root)
                repo = _FakeRepo()
                publish_task_lifecycle_status(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    repo=repo,
                    task=task,
                    state=state,
                    stage="QUEUED",
                    detail="claimed",
                )
                publish_task_lifecycle_status(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    repo=repo,
                    task=task,
                    state=state,
                    stage="QUEUED",
                    detail="claimed",
                )
                lifecycle = state.get_lifecycle("demo", "TASK-LIFE")
                self.assertEqual(lifecycle["lifecycle_stage"], "QUEUED")
                self.assertEqual(lifecycle["status_publication_status"], "ok")
                self.assertEqual(len(repo.calls), 1)
                self.assertEqual(repo.calls[0][1]["lifecycle_stage"], "QUEUED")
            finally:
                state.close()

    def test_lifecycle_publish_failure_is_factory_visible(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = StateDB(root / "state.sqlite3")
            try:
                state.upsert_discovered(
                    "demo",
                    "TASK-LIFE",
                    "hash",
                    "agent/TASK-LIFE",
                    source_sha="a" * 40,
                )
                cfg, repo_cfg, task = self._objects(root)
                publish_task_lifecycle_status(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    repo=_FakeRepo(fail=True),
                    task=task,
                    state=state,
                    stage="DISPATCHED",
                    detail="worker submitted",
                )
                lifecycle = state.get_lifecycle("demo", "TASK-LIFE")
                self.assertEqual(lifecycle["lifecycle_stage"], "DISPATCHED")
                self.assertEqual(lifecycle["status_publication_status"], "failed")
                self.assertEqual(lifecycle["status_publication_error_class"], "RuntimeError")
                self.assertIn("push rejected", lifecycle["status_publication_error"])
            finally:
                state.close()

    def test_scan_validation_does_not_downgrade_terminal_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = StateDB(root / "state.sqlite3")
            try:
                state.upsert_discovered(
                    "demo",
                    "TASK-LIFE",
                    "hash",
                    "agent/TASK-LIFE",
                    source_sha="a" * 40,
                )
                state.mark_needs_gpt("demo", "TASK-LIFE", "payload import failed")
                cfg, repo_cfg, task = self._objects(root)
                repo = _FakeRepo()
                publish_task_lifecycle_status(
                    cfg=cfg,
                    repo_cfg=repo_cfg,
                    repo=repo,
                    task=task,
                    state=state,
                    stage="VALIDATED",
                    detail="managed task parsed and policy preflight accepted",
                )
                lifecycle = state.get_lifecycle("demo", "TASK-LIFE")
                self.assertEqual(lifecycle["lifecycle_stage"], "EXECUTION_FAILED")
                self.assertEqual(lifecycle["lifecycle_detail"], "payload import failed")
                self.assertEqual(repo.calls, [])
            finally:
                state.close()


if __name__ == "__main__":
    unittest.main()
