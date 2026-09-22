from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

import salamanda.step_runner as step_runner


class StepRunnerTests(unittest.TestCase):
    def test_runner_persists_child_exit_before_wrapper_exits(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            result = root / "runner-result.json"
            spec = root / "execution.json"
            spec.write_text(
                json.dumps(
                    {
                        "worktree": str(root),
                        "cwd": ".",
                        "argv": [
                            sys.executable,
                            "-c",
                            "from pathlib import Path; "
                            "Path('child.txt').write_text('ok'); "
                            "raise SystemExit(7)",
                        ],
                        "result_path": str(result),
                        "env_extra": {},
                        "profile": {
                            "path_prepend": [],
                            "environment": {},
                            "env_file": None,
                        },
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(Path(step_runner.__file__)), str(spec)],
                cwd=root,
                check=False,
            )
            self.assertEqual(proc.returncode, 7)
            self.assertEqual((root / "child.txt").read_text(), "ok")
            payload = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], 1)
            self.assertEqual(payload["returncode"], 7)


if __name__ == "__main__":
    unittest.main()
