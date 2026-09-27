from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import os
import tempfile
import threading
import unittest

from salamanda.config import ExecutionConfig, NodeConfig
from salamanda.multinode_acceptance import accept_remote_node, run_acceptance
from salamanda.remote_node import NodeAgentServer, NodeAgentState


class MultiNodeAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.token_name = "SALAMANDA_ACCEPTANCE_TEST_TOKEN"
        os.environ[self.token_name] = "acceptance-secret"
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.agent_node = NodeConfig(
            id="accept-linux",
            mode="remote-http",
            endpoint="http://127.0.0.1:1",
            token_env=self.token_name,
            os="linux",
            capabilities=("cpu", "acceptance"),
            cpu_cores=4,
            ram_mb=8192,
            reserve_ram_mb=0,
            priority=1,
            work_root=str(self.root / "agent"),
            listen_host="127.0.0.1",
            listen_port=0,
        )
        self.execution = ExecutionConfig(
            backend="direct",
            nodes=(self.agent_node,),
            remote_poll_seconds=0.05,
            remote_lost_grace_seconds=2,
            remote_request_timeout_seconds=2,
            max_bundle_bytes=2 * 1024 * 1024,
            max_sync_bytes=2 * 1024 * 1024,
        )
        cfg = SimpleNamespace(execution=self.execution)
        state = NodeAgentState(cfg, self.agent_node)
        self.server = NodeAgentServer(("127.0.0.1", 0), state)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.controller_node = replace(
            self.agent_node,
            endpoint=f"http://{host}:{port}",
        )
        self.controller_execution = replace(
            self.execution,
            nodes=(self.controller_node,),
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()
        os.environ.pop(self.token_name, None)

    def test_acceptance_executes_real_remote_process_and_syncs_delta(self):
        report = accept_remote_node(
            self.controller_execution,
            self.controller_node,
            timeout_seconds=10,
            verify_gpu_command=False,
        )
        self.assertTrue(report["ready"])
        self.assertEqual(report["checks"]["health"], "pass")
        self.assertEqual(report["checks"]["remote_spawn_and_sync"], "pass")
        jobs = list((self.root / "agent" / "jobs").iterdir())
        self.assertEqual(jobs, [], "acceptance jobs must be cleaned after verification")

    def test_run_acceptance_reports_unknown_requested_node_fail_closed(self):
        report = run_acceptance(
            self.controller_execution,
            node_ids=["missing-node"],
            timeout_seconds=2,
            verify_gpu_command=False,
        )
        self.assertFalse(report["ready"])
        self.assertEqual(report["nodes"][0]["node_id"], "missing-node")
        self.assertIn("not configured", report["nodes"][0]["error"])

    def test_runtime_os_mismatch_fails_before_execution(self):
        wrong = replace(self.controller_node, os="windows")
        execution = replace(self.controller_execution, nodes=(wrong,))
        report = accept_remote_node(
            execution,
            wrong,
            timeout_seconds=2,
            verify_gpu_command=False,
        )
        self.assertFalse(report["ready"])
        self.assertIn("runtime OS mismatch", report["error"])


if __name__ == "__main__":
    unittest.main()
