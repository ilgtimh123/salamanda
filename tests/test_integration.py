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


def seed_remote(root: Path, task_text: str) -> Path:
    remote = root / "remote.git"
    seed = root / "seed"
    git("init", "--bare", str(remote))
    git("init", "-b", "main", str(seed))
    git("config", "user.name", "Test", cwd=seed)
    git("config", "user.email", "test@example.invalid", cwd=seed)
    (seed / ".agent" / "tasks").mkdir(parents=True)
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    (seed / ".agent" / "tasks" / "TEST-001.md").write_text(
        task_text,
        encoding="utf-8",
    )
    git("add", "-A", cwd=seed)
    git("commit", "-m", "seed task", cwd=seed)
    git("remote", "add", "origin", str(remote), cwd=seed)
    git("push", "-u", "origin", "main", cwd=seed)
    git("symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)
    return remote


@unittest.skipUnless(shutil.which("git"), "git required")
class IntegrationTests(unittest.TestCase):
    def test_legacy_agent_task_pushes_evaluated_result_branch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            remote = seed_remote(
                root,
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
            )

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
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["schema"], 2)
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["evaluation"]["verdict"], "PASS")

    def test_step_plan_runs_without_agent_and_pushes_schema3_result(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            python_code = (
                "from pathlib import Path; "
                "p=Path('src/result.txt'); p.parent.mkdir(parents=True, exist_ok=True); "
                "p.write_text('from deterministic step\\n')"
            )
            task = textwrap.dedent(
                f"""\
                +++
                id = "TEST-001"
                status = "pending"
                timeout_minutes = 2
                result_branch = "agent/TEST-001"
                allowed_paths = ["src/**"]
                test_commands = []
                commit_message = "task(TEST-001): deterministic"

                [[steps]]
                id = "write-result"
                argv = [{json.dumps(sys.executable)}, "-c", {json.dumps(python_code)}]
                cwd = "."
                idempotent = true
                max_attempts = 1

                [[steps]]
                id = "inspect-result"
                argv = [{json.dumps(sys.executable)}, "-c", "from pathlib import Path; assert Path('src/result.txt').exists()"]
                depends_on = ["write-result"]
                idempotent = true
                max_attempts = 1

                [[evaluators]]
                id = "result-exists"
                type = "file_exists"
                severity = "error"
                path = "src/result.txt"
                +++
                # Objective
                Execute the exact deterministic step plan.
                """
            )
            remote = seed_remote(root, task)
            workspace = root / "workspace"
            config = root / "config.toml"
            config.write_text(
                textwrap.dedent(
                    f"""\
                    [controller]
                    workspace_root = "{workspace}"
                    poll_seconds = 300
                    max_parallel_tasks = 1
                    max_attempts = 1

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
                (verify / "src" / "result.txt").read_text(encoding="utf-8"),
                "from deterministic step\n",
            )
            payload = json.loads(
                (verify / ".agent" / "results" / "TEST-001.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(payload["schema"], 3)
            self.assertEqual(payload["execution_mode"], "steps")
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["evaluation"]["verdict"], "PASS")
            self.assertEqual(
                [step["status"] for step in payload["steps"]],
                ["succeeded", "succeeded"],
            )


if __name__ == "__main__":
    unittest.main()
