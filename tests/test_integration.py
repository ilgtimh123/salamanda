from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from salamanda.config import load_config
from salamanda.controller import Controller


def git(*args, cwd=None):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=True,
    ).stdout


@unittest.skipUnless(shutil.which("git"), "git required")
class IntegrationTests(unittest.TestCase):
    def test_one_task_pushes_evaluated_result_branch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            remote = root / "remote.git"
            seed = root / "seed"
            git("init", "--bare", str(remote))
            git("init", "-b", "main", str(seed))
            git("config", "user.name", "Test", cwd=seed)
            git("config", "user.email", "test@example.invalid", cwd=seed)
            (seed / ".agent" / "tasks").mkdir(parents=True)
            (seed / "README.md").write_text("seed\n", encoding="utf-8")
            (seed / ".agent" / "tasks" / "TEST-001.md").write_text(
                textwrap.dedent(
                    """\
                    +++
                    id = "TEST-001"
                    status = "pending"
                    timeout_minutes = 2
                    result_branch = "agent/TEST-001"
                    allowed_paths = ["src/**"]
                    test_commands = []
                    commit_message = "agent(TEST-001): finish"

                    [[evaluators]]
                    id = "result-exists"
                    type = "file_exists"
                    severity = "error"
                    path = "src/result.txt"
                    +++
                    # Objective
                    Create src/result.txt.
                    """
                ),
                encoding="utf-8",
            )
            git("add", "-A", cwd=seed)
            git("commit", "-m", "seed task", cwd=seed)
            git("remote", "add", "origin", str(remote), cwd=seed)
            git("push", "-u", "origin", "main", cwd=seed)
            git("symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)

            config = root / "config.toml"
            fake = Path(__file__).with_name("fake_agent.py").resolve()
            workspace = root / "workspace"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    poll_seconds = 300
                    max_parallel_tasks = 1
                    max_attempts = 1

                    [agent]
                    command = ["{sys.executable}", "{fake}"]
                    timeout_minutes = 2

                    [[repos]]
                    id = "demo"
                    url = "{remote}"
                    branch = "main"
                    """
                ),
                encoding="utf-8",
            )

            Controller(load_config(config)).run_once()

            verify = root / "verify"
            git("clone", "--branch", "agent/TEST-001", str(remote), str(verify))
            self.assertEqual(
                (verify / "src" / "result.txt").read_text(),
                "implemented by fake agent\n",
            )

            result_path = verify / ".agent" / "results" / "TEST-001.json"
            summary_path = verify / ".agent" / "results" / "TEST-001.summary.md"
            self.assertTrue(result_path.exists())
            self.assertTrue(summary_path.exists())

            payload = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], 2)
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["evaluation"]["verdict"], "PASS")
            self.assertEqual(
                payload["evaluation"]["results"][0]["id"],
                "result-exists",
            )


if __name__ == "__main__":
    unittest.main()
