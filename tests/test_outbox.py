from pathlib import Path
import tempfile
import unittest

from salamanda.config import (
    AgentConfig,
    Config,
    ControllerConfig,
    ExecutionConfig,
    RepoConfig,
    RuntimeProfile,
)
from salamanda.outbox import Publication, ResultOutbox
from salamanda.plan_worker import _publish_staged
from salamanda.state import StateDB
from salamanda.task import parse_task


class OutboxTests(unittest.TestCase):
    def test_stage_load_and_remove_publication(self):
        with tempfile.TemporaryDirectory() as td:
            outbox = ResultOutbox(Path(td) / "outbox")
            publication = Publication(
                final_status="completed",
                payload={"task_id": "TASK-1", "status": "completed"},
                summary="done\n",
                commit_message="task: done",
                preserve_worktree_changes=True,
            )
            path = outbox.stage("repo", "TASK-1", publication)
            self.assertTrue(path.exists())
            loaded = outbox.load("repo", "TASK-1")
            self.assertEqual(loaded, publication)
            self.assertEqual(loaded.publish_attempts, 0)
            self.assertEqual(
                outbox.record_publish_failure("repo", "TASK-1"),
                1,
            )
            self.assertEqual(
                outbox.load("repo", "TASK-1").publish_attempts,
                1,
            )
            outbox.remove("repo", "TASK-1")
            self.assertIsNone(outbox.load("repo", "TASK-1"))


class FailingPublishRepo:
    @staticmethod
    def changed_paths(worktree):
        return []

    @staticmethod
    def validate_paths(paths, allowed_paths):
        return []

    @staticmethod
    def write_result(worktree, task_id, payload):
        path = worktree / ".agent" / "results" / f"{task_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
        return path

    @staticmethod
    def commit_and_push(worktree, branch, message):
        raise RuntimeError("simulated GitHub outage")


class PublicationRetryTests(unittest.TestCase):
    def test_delivery_exhaustion_stays_publish_pending_and_never_reexecutes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task_path = root / "TASK.md"
            task_path.write_text(
                """+++
id = "TASK-PUBLISH"
status = "pending"
allowed_paths = ["src/**"]

[[steps]]
id = "noop"
argv = ["true"]
+++
body
""",
                encoding="utf-8",
            )
            task = parse_task(task_path)
            repo_cfg = RepoConfig(id="repo", url="unused")
            cfg = Config(
                controller=ControllerConfig(
                    workspace_root=root / "workspace",
                    max_attempts=2,
                    retry_backoff_seconds=(0,),
                ),
                agent=AgentConfig(command=("true",)),
                execution=ExecutionConfig(backend="direct"),
                profiles=(RuntimeProfile(name="default"),),
                repos=(repo_cfg,),
            )
            state = StateDB(root / "state.sqlite3")
            outbox = ResultOutbox(root / "outbox")
            worktree = root / "worktree"
            worktree.mkdir()
            try:
                state.upsert_discovered(
                    "repo",
                    task.id,
                    task.spec_hash,
                    task.result_branch,
                    task.priority,
                )
                state.sync_steps("repo", task.id, ("noop",))
                self.assertEqual(
                    state.claim_task("repo", task.id, 2),
                    1,
                )
                execution_attempts = state.get_task(
                    "repo",
                    task.id,
                ).attempts
                outbox.stage(
                    "repo",
                    task.id,
                    Publication(
                        final_status="completed",
                        payload={
                            "task_id": task.id,
                            "status": "completed",
                        },
                        summary="done\n",
                        commit_message="task: done",
                        preserve_worktree_changes=True,
                    ),
                )
                state.mark_publish_pending("repo", task.id)

                for _ in range(3):
                    result = _publish_staged(
                        cfg=cfg,
                        repo_cfg=repo_cfg,
                        repo=FailingPublishRepo(),
                        task=task,
                        state=state,
                        outbox=outbox,
                        worktree=worktree,
                        branch=task.result_branch,
                    )
                    self.assertFalse(result.completed)

                row = state.get_task("repo", task.id)
                self.assertEqual(row.status, "publish_pending")
                self.assertEqual(row.attempts, execution_attempts)
                self.assertEqual(
                    outbox.load("repo", task.id).publish_attempts,
                    3,
                )
            finally:
                state.close()


if __name__ == "__main__":
    unittest.main()
