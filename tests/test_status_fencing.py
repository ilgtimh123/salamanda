from __future__ import annotations

from pathlib import Path
import json
import subprocess
import tempfile
import unittest

from salamanda.gitops import GitError, GitRepo


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=True,
    ).stdout


def make_remote(root: Path) -> Path:
    remote = root / "remote.git"
    seed = root / "seed"
    git("init", "--bare", str(remote))
    git("init", "-b", "main", str(seed))
    git("config", "user.name", "Test", cwd=seed)
    git("config", "user.email", "test@example.invalid", cwd=seed)
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    git("add", "README.md", cwd=seed)
    git("commit", "-m", "seed", cwd=seed)
    git("remote", "add", "origin", str(remote), cwd=seed)
    git("push", "-u", "origin", "main", cwd=seed)
    git("symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)
    return remote


def running_payload(*, observed_at: float, attempt: int = 1) -> dict:
    return {
        "schema": 1,
        "task_id": "TASK-FENCE",
        "task_status": "running",
        "step": {"id": "scan", "attempt": attempt, "status": "running"},
        "health": {
            "health_status": "HEALTHY",
            "observed_at": observed_at,
            "progress": attempt,
        },
    }


@unittest.skipUnless(
    subprocess.run(["which", "git"], stdout=subprocess.DEVNULL).returncode == 0,
    "git required",
)
class RemoteStatusFenceTests(unittest.TestCase):
    def test_older_health_event_cannot_replace_newer_remote_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            remote = make_remote(root)
            repo = GitRepo(root / "repo", str(remote), "main")

            repo.publish_status(
                "TASK-FENCE",
                running_payload(observed_at=200.0, attempt=2),
                "main",
                root / "status",
            )

            with self.assertRaisesRegex(GitError, "stale status publication refused"):
                repo.publish_status(
                    "TASK-FENCE",
                    running_payload(observed_at=100.0, attempt=1),
                    "main",
                    root / "status",
                )

            verify = root / "verify"
            git(
                "clone",
                "--branch",
                "status/TASK-FENCE",
                str(remote),
                str(verify),
            )
            stored = json.loads(
                (verify / ".agent" / "status" / "TASK-FENCE.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(stored["health"]["observed_at"], 200.0)
            self.assertEqual(stored["step"]["attempt"], 2)

    def test_terminal_status_dominates_late_running_callback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            remote = make_remote(root)
            repo = GitRepo(root / "repo", str(remote), "main")

            repo.publish_status(
                "TASK-FENCE",
                running_payload(observed_at=200.0, attempt=2),
                "main",
                root / "status",
            )
            terminal = {
                "schema": 1,
                "task_id": "TASK-FENCE",
                "task_status": "completed",
                "health": {
                    "health_status": "HEALTHY",
                    "observed_at": 300.0,
                    "progress": 10,
                },
            }
            repo.publish_status(
                "TASK-FENCE",
                terminal,
                "main",
                root / "status",
            )

            # Even a callback whose wall-clock event time is later must not
            # reopen a terminal task as running.
            with self.assertRaisesRegex(GitError, "stale status publication refused"):
                repo.publish_status(
                    "TASK-FENCE",
                    running_payload(observed_at=400.0, attempt=3),
                    "main",
                    root / "status",
                )


if __name__ == "__main__":
    unittest.main()
