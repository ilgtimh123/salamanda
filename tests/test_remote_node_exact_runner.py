from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import os
import tempfile
import time
import unittest

from salamanda.config import ExecutionConfig, NodeConfig
from salamanda.multinode import build_worktree_bundle
from salamanda.remote_node import NodeAgentState, _pid_alive


class ExactRemoteRunnerLaunchTests(unittest.TestCase):
    def test_submit_launches_exact_runner_file_and_persists_provenance(self):
        token_name = "SALAMANDA_EXACT_RUNNER_TEST_TOKEN"
        os.environ[token_name] = "test-token-value"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            node_root = root / "node"
            source = root / "source"
            source.mkdir()
            (source / "seed.txt").write_text("seed", encoding="utf-8")

            node = NodeConfig(
                id="win-test",
                mode="remote-http",
                endpoint="http://127.0.0.1:8781",
                token_env=token_name,
                os="windows",
                capabilities=("cpu",),
                cpu_cores=4,
                ram_mb=8192,
                reserve_ram_mb=0,
                work_root=str(node_root),
            )
            execution = ExecutionConfig(
                nodes=(node,),
                max_bundle_bytes=4 * 1024 * 1024,
                max_sync_bytes=4 * 1024 * 1024,
            )
            cfg = SimpleNamespace(execution=execution)
            state = NodeAgentState(cfg, node)
            self.assertTrue(
                getattr(NodeAgentState, "_SALAMANDA_EXACT_RUNNER_LAUNCH", False)
            )

            payload = {
                "schema": 1,
                "job_id": "exact-runner-test-job",
                "argv": ["python", "-c", "print('ok')"],
                "cwd": ".",
                "timeout_seconds": 30,
                "environment": {},
                "path_prepend": [],
                "resources": {
                    "cpu_cores": 1,
                    "ram_mb": 0,
                    "gpu": False,
                    "vram_mb": 0,
                    "gpu_slots": 0,
                },
                "sync_back": True,
                "max_sync_bytes": execution.max_sync_bytes,
                "bundle_b64": build_worktree_bundle(source, execution.max_bundle_bytes),
            }

            with patch("salamanda.remote_node.subprocess.Popen") as popen:
                popen.return_value.pid = 4321
                status, response = state.submit(payload)

            self.assertEqual(status, 202)
            self.assertEqual(response["pid"], 4321)
            args = popen.call_args.args[0]
            self.assertEqual(args[0], os.sys.executable)
            self.assertEqual(Path(args[1]).name, "remote_job_runner.py")
            self.assertNotIn("-m", args)

            job_root = node_root / "jobs" / "exact-runner-test-job"
            launch = json.loads((job_root / "launch.json").read_text(encoding="utf-8"))
            request = json.loads((job_root / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(launch["launch_mode"], "exact-source-file")
            self.assertEqual(launch["runner_source"], args[1])
            self.assertEqual(request["runner_source"], args[1])
            self.assertEqual(request["runner_python"], os.sys.executable)

    @unittest.skipUnless(os.name == "nt", "Windows PID liveness uses WinAPI")
    def test_windows_pid_liveness_does_not_use_invalid_os_kill_probe(self):
        self.assertTrue(_pid_alive(os.getpid()))
        self.assertFalse(_pid_alive(999_999_999))

    def test_dead_launcher_waits_for_result_until_timeout_window_expires(self):
        token_name = "SALAMANDA_EXACT_RUNNER_TEST_TOKEN"
        os.environ[token_name] = "test-token-value"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            node = NodeConfig(
                id="win-test",
                mode="remote-http",
                endpoint="http://127.0.0.1:8781",
                token_env=token_name,
                os="windows",
                capabilities=("cpu",),
                cpu_cores=4,
                ram_mb=8192,
                reserve_ram_mb=0,
                work_root=str(root / "node"),
            )
            cfg = SimpleNamespace(
                execution=ExecutionConfig(
                    nodes=(node,),
                    max_bundle_bytes=4 * 1024 * 1024,
                    max_sync_bytes=4 * 1024 * 1024,
                )
            )
            state = NodeAgentState(cfg, node)
            job_root = state.job_dir("dead-launcher-waiting-result")
            job_root.mkdir(parents=True)
            now = time.time()
            (job_root / "request.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "job_id": "dead-launcher-waiting-result",
                        "accepted_at": now - 20,
                        "timeout_seconds": 120,
                    }
                ),
                encoding="utf-8",
            )
            (job_root / "launch.json").write_text(
                json.dumps({"pid": 999_999_999, "launched_at": now - 20}),
                encoding="utf-8",
            )
            (job_root / "process.json").write_text(
                json.dumps({"pid": 999_999_999, "started_at": now - 20}),
                encoding="utf-8",
            )

            status = state.job_status("dead-launcher-waiting-result")

            self.assertIsNotNone(status)
            self.assertEqual(status["status"], "running")
            self.assertEqual(status["detail"], "waiting for remote runner result")

    def test_dead_launcher_becomes_lost_after_timeout_window_expires(self):
        token_name = "SALAMANDA_EXACT_RUNNER_TEST_TOKEN"
        os.environ[token_name] = "test-token-value"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            node = NodeConfig(
                id="win-test",
                mode="remote-http",
                endpoint="http://127.0.0.1:8781",
                token_env=token_name,
                os="windows",
                capabilities=("cpu",),
                cpu_cores=4,
                ram_mb=8192,
                reserve_ram_mb=0,
                work_root=str(root / "node"),
            )
            cfg = SimpleNamespace(
                execution=ExecutionConfig(
                    nodes=(node,),
                    max_bundle_bytes=4 * 1024 * 1024,
                    max_sync_bytes=4 * 1024 * 1024,
                )
            )
            state = NodeAgentState(cfg, node)
            job_root = state.job_dir("dead-launcher-expired")
            job_root.mkdir(parents=True)
            now = time.time()
            (job_root / "request.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "job_id": "dead-launcher-expired",
                        "accepted_at": now - 200,
                        "timeout_seconds": 30,
                    }
                ),
                encoding="utf-8",
            )
            (job_root / "launch.json").write_text(
                json.dumps({"pid": 999_999_999, "launched_at": now - 200}),
                encoding="utf-8",
            )
            (job_root / "process.json").write_text(
                json.dumps({"pid": 999_999_999, "started_at": now - 200}),
                encoding="utf-8",
            )

            status = state.job_status("dead-launcher-expired")

            self.assertIsNotNone(status)
            self.assertEqual(status["status"], "lost")

    def test_job_status_reports_remote_health_file(self):
        token_name = "SALAMANDA_EXACT_RUNNER_TEST_TOKEN"
        os.environ[token_name] = "test-token-value"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            node = NodeConfig(
                id="win-test",
                mode="remote-http",
                endpoint="http://127.0.0.1:8781",
                token_env=token_name,
                os="windows",
                capabilities=("cpu",),
                cpu_cores=4,
                ram_mb=8192,
                reserve_ram_mb=0,
                work_root=str(root / "node"),
            )
            cfg = SimpleNamespace(
                execution=ExecutionConfig(
                    nodes=(node,),
                    max_bundle_bytes=4 * 1024 * 1024,
                    max_sync_bytes=4 * 1024 * 1024,
                )
            )
            state = NodeAgentState(cfg, node)
            job_root = state.job_dir("remote-health-visible")
            health_path = job_root / "workspace" / "reports" / "health.json"
            health_path.parent.mkdir(parents=True)
            health_path.write_text(
                json.dumps({"processed": 4, "total": 74}),
                encoding="utf-8",
            )
            now = time.time()
            (job_root / "request.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "job_id": "remote-health-visible",
                        "accepted_at": now,
                        "timeout_seconds": 120,
                        "health": {"path": "reports/health.json"},
                    }
                ),
                encoding="utf-8",
            )
            (job_root / "launch.json").write_text(
                json.dumps({"pid": os.getpid(), "launched_at": now}),
                encoding="utf-8",
            )

            status = state.job_status("remote-health-visible")

            self.assertIsNotNone(status)
            self.assertEqual(status["status"], "running")
            self.assertEqual(status["remote_health"]["status"], "ok")
            self.assertEqual(
                status["remote_health"]["payload"],
                {"processed": 4, "total": 74},
            )


if __name__ == "__main__":
    unittest.main()
