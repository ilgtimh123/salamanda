from __future__ import annotations

from pathlib import Path
from unittest.mock import patch
import base64
import json
import os
import shutil
import sys
import tempfile
import unittest

from salamanda import remote_job_runner


def _write_job(job_dir: Path, argv: list[str]) -> None:
    workspace = job_dir / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "seed.txt").write_text("seed-v0", encoding="utf-8")
    payload = {
        "schema": 1,
        "job_id": job_dir.name,
        "node_id": "win-test",
        "argv": argv,
        "cwd": ".",
        "timeout_seconds": 30,
        "environment": {},
        "path_prepend": [],
        "sync_back": True,
        "max_sync_bytes": 1024 * 1024,
        "max_log_tail_bytes": 200_000,
    }
    (job_dir / "request.json").write_text(json.dumps(payload), encoding="utf-8")


def _changed(result: dict) -> dict[str, bytes]:
    delta = result["delta"]
    return {
        item["path"]: base64.b64decode(item["content_b64"])
        for item in delta["changed"]
    }


class RemoteJobRunnerDeltaTests(unittest.TestCase):
    def test_stable_manifest_waits_for_transition_to_settle(self) -> None:
        snapshots = [
            {"seed.txt": {"sha256": "old", "size": 1, "mode": 0o644}},
            {
                "seed.txt": {"sha256": "new", "size": 1, "mode": 0o644},
                "new.txt": {"sha256": "new-file", "size": 1, "mode": 0o644},
            },
            {
                "seed.txt": {"sha256": "new", "size": 1, "mode": 0o644},
                "new.txt": {"sha256": "new-file", "size": 1, "mode": 0o644},
            },
        ]

        with patch.object(remote_job_runner, "_manifest", side_effect=snapshots):
            manifest = remote_job_runner._stable_manifest(
                Path("."), settle_seconds=0, timeout_seconds=1
            )

        self.assertIn("new.txt", manifest)
        self.assertEqual(manifest["seed.txt"]["sha256"], "new")

    def test_runner_delta_includes_modified_seed_and_new_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td) / "delta-python"
            job_dir.mkdir()
            code = (
                "from pathlib import Path; "
                "Path('seed.txt').write_text('seed-v1', encoding='utf-8'); "
                "Path('new.txt').write_text('new-v1', encoding='utf-8')"
            )
            _write_job(job_dir, [sys.executable, "-c", code])

            self.assertEqual(remote_job_runner.run(job_dir), 0)
            result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
            changed = _changed(result)

        self.assertEqual(changed["seed.txt"], b"seed-v1")
        self.assertEqual(changed["new.txt"], b"new-v1")

    def test_runner_prepends_workspace_src_to_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td) / "src-layout-import"
            job_dir.mkdir()
            _write_job(
                job_dir,
                [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; import demo_pkg; "
                    "Path('import.txt').write_text(demo_pkg.VALUE, encoding='utf-8')",
                ],
            )
            package = job_dir / "workspace" / "src" / "demo_pkg"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("VALUE = 'remote-src'\n", encoding="utf-8")

            self.assertEqual(remote_job_runner.run(job_dir), 0)
            result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
            changed = _changed(result)

        self.assertEqual(changed["import.txt"], b"remote-src")

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "Windows PowerShell required")
    def test_runner_delta_includes_child_powershell_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td) / "delta-child-powershell"
            job_dir.mkdir()
            command = (
                "$ErrorActionPreference='Stop'; "
                "Set-Content -LiteralPath seed.txt -Value 'seed-child' -Encoding utf8; "
                "Set-Content -LiteralPath new-child.txt -Value 'new-child' -Encoding utf8"
            )
            code = (
                "import subprocess; "
                f"raise SystemExit(subprocess.run(['powershell.exe','-NoProfile','-NonInteractive',"
                f"'-ExecutionPolicy','Bypass','-Command',{command!r}]).returncode)"
            )
            _write_job(job_dir, [sys.executable, "-c", code])

            self.assertEqual(remote_job_runner.run(job_dir), 0)
            result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
            changed = _changed(result)

        self.assertEqual(changed["seed.txt"], b"\xef\xbb\xbfseed-child\r\n")
        self.assertEqual(changed["new-child.txt"], b"\xef\xbb\xbfnew-child\r\n")

    @unittest.skipUnless(os.name == "nt", "Windows command-line launcher required")
    def test_runner_preserves_multiline_python_c_argument_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td) / "delta-multiline-python"
            job_dir.mkdir()
            code = "\n".join(
                [
                    "from pathlib import Path",
                    "Path('seed.txt').write_text('seed-multiline', encoding='utf-8')",
                    "Path('new-multiline.txt').write_text('new-multiline', encoding='utf-8')",
                ]
            )
            _write_job(job_dir, [sys.executable, "-c", code])

            self.assertEqual(remote_job_runner.run(job_dir), 0)
            result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
            changed = _changed(result)

        self.assertEqual(changed["seed.txt"], b"seed-multiline")
        self.assertEqual(changed["new-multiline.txt"], b"new-multiline")


if __name__ == "__main__":
    unittest.main()
