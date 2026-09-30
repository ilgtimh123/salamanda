from pathlib import Path
from unittest.mock import patch
import json
import tempfile
import textwrap
import unittest

from salamanda.config import load_config
from salamanda.dashboard import DashboardData
from salamanda.webapp import _control_request_allowed, create_app


class DashboardTests(unittest.TestCase):
    def _config(self, root: Path):
        path = root / "config.toml"
        workspace = (root / "workspace").as_posix()
        path.write_text(
            textwrap.dedent(
                f"""\
                [controller]
                workspace_root = "{workspace}"

                [execution]
                backend = "direct"

                [execution.resource_groups]
                default = 2
                cpu-heavy = 1

                [[repos]]
                id = "demo"
                url = "unused"
                """
            ),
            encoding="utf-8",
        )
        return load_config(path)

    def test_overview_attention_gpt_summary_and_controls(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = self._config(root)
            data = DashboardData(cfg)
            try:
                state = data.state
                state.upsert_discovered("demo", "TASK-1", "hash1", "agent/TASK-1", 90, "a" * 40)
                state.sync_steps("demo", "TASK-1", ("scan",))
                self.assertEqual(state.claim_task("demo", "TASK-1", 3), 1)
                state.mark_step_running("demo", "TASK-1", "scan", "salamanda-demo-TASK-1-scan.service")
                state.update_step_health(
                    "demo",
                    "TASK-1",
                    "scan",
                    "STALLED",
                    100.0,
                    json.dumps({
                        "health_status": "STALLED",
                        "progress_status": "UNCHANGED",
                        "progress": 50,
                        "total": 100,
                        "percent": 50.0,
                        "phase": "classify",
                        "reason": "progress unchanged",
                    }),
                )
                state.upsert_discovered("demo", "TASK-2", "hash2", "agent/TASK-2", 50, "b" * 40)
                state.upsert_discovered("demo", "TASK-3", "hash3", "agent/TASK-3", 50, "c" * 40)
                state.sync_steps("demo", "TASK-3", ("publish",))
                state.mark_publish_pending("demo", "TASK-3", "network", retry_after=600)
                state.upsert_discovered("demo", "TASK-5", "hash5", "agent/TASK-5", 50, "e" * 40)
                state.mark_lifecycle(
                    "demo",
                    "TASK-5",
                    "RESOURCE_WAIT",
                    "resource group 'gpu-heavy' is at capacity",
                )
                state.mark_status_publication_failed(
                    "demo",
                    "TASK-5",
                    "GitError",
                    "status push failed",
                )
                state.mark_discovery_rejected(
                    "demo",
                    "TASK-4",
                    "hash4",
                    source_sha="d" * 40,
                    source_path=".agent/tasks/TASK-4.md",
                    branch="agent/TASK-4",
                    stage="policy_validation",
                    error_class="ValueError",
                    error_message="destructive command detected",
                    retriable=False,
                )

                overview = data.overview()
                self.assertEqual(overview["counts"]["running"], 1)
                self.assertEqual(overview["counts"]["stalled"], 1)
                self.assertEqual(overview["counts"]["discovery_rejected"], 1)
                self.assertEqual(overview["counts"]["status_publication_failed"], 1)
                self.assertTrue(any(t["task_id"] == "TASK-1" for t in overview["attention"]))

                summary = data.gpt_summary()
                self.assertEqual(summary["stalled"][0]["task"], "TASK-1")
                self.assertEqual(summary["stalled"][0]["percent"], 50.0)
                self.assertEqual(summary["rejected"][0]["task"], "TASK-4")
                self.assertEqual(
                    summary["rejected"][0]["classification"],
                    "NEVER_DISPATCHED_REJECTED",
                )
                self.assertTrue(summary["rejected"][0]["terminal"])
                self.assertEqual(summary["rejected"][0]["stage"], "policy_validation")
                self.assertFalse(summary["rejected"][0]["retriable"])
                self.assertEqual(summary["telemetry_failures"][0]["task"], "TASK-5")
                self.assertEqual(
                    summary["telemetry_failures"][0]["classification"],
                    "STATUS_PUBLICATION_FAILED",
                )
                self.assertEqual(summary["resource_wait"][0]["task"], "TASK-5")
                self.assertEqual(
                    summary["resource_wait"][0]["classification"],
                    "RESOURCE_WAIT",
                )
                queued_or_running = {
                    item["task"]
                    for bucket in ("queue", "running", "publish_pending")
                    for item in summary[bucket]
                }
                self.assertNotIn("TASK-4", queued_or_running)

                data.pause_scheduler(True)
                self.assertTrue(state.is_scheduler_paused())
                data.pause_scheduler(False)
                self.assertFalse(state.is_scheduler_paused())
                self.assertTrue(data.cancel_task("demo", "TASK-2"))
                self.assertEqual(state.get_task("demo", "TASK-2").status, "cancelled")
                self.assertTrue(data.retry_publication("demo", "TASK-3"))
                self.assertEqual(state.get_task("demo", "TASK-3").next_retry_at, 0)
            finally:
                data.close()

    def test_artifact_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data = DashboardData(self._config(root))
            try:
                artifact = root / "workspace" / "artifacts" / "demo" / "TASK-1" / "scan" / "attempt-1" / "report.txt"
                artifact.parent.mkdir(parents=True)
                artifact.write_text("ok", encoding="utf-8")
                resolved = data.resolve_artifact("demo", "TASK-1", "scan/attempt-1/report.txt")
                self.assertEqual(resolved, artifact.resolve())
                with self.assertRaises(ValueError):
                    data.resolve_artifact("demo", "TASK-1", "../secret")
            finally:
                data.close()

    def test_fastapi_surface_contains_required_routes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = create_app(self._config(root))
            paths = {route.path for route in app.routes}
            for required in {
                "/",
                "/tasks",
                "/tasks/{repo_id}/{task_id}",
                "/attention",
                "/api/overview",
                "/api/gpt/summary",
                "/api/events",
                "/api/control/scheduler/pause",
                "/api/control/scheduler/resume",
            }:
                self.assertIn(required, paths)
            app.state.dashboard.close()

    def test_control_origin_policy(self):
        self.assertTrue(_control_request_allowed({
            "host": "127.0.0.1:8765",
            "origin": "http://127.0.0.1:8765",
        }))
        self.assertFalse(_control_request_allowed({
            "host": "127.0.0.1:8765",
            "origin": "https://evil.example",
        }))
        self.assertFalse(_control_request_allowed({"host": "127.0.0.1:8765"}))
        self.assertTrue(_control_request_allowed({
            "host": "127.0.0.1:8765",
            "x-salamanda-control": "1",
        }))

    def test_http_control_guard_and_trusted_host(self):
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as td, patch.dict(
            "os.environ",
            {"SALAMANDA_WEB_ALLOWED_HOSTS": "testserver,127.0.0.1,localhost"},
        ):
            root = Path(td)
            app = create_app(self._config(root))
            with TestClient(app) as client:
                self.assertEqual(client.get("/").status_code, 200)
                self.assertEqual(
                    client.get("/", headers={"host": "evil.example"}).status_code,
                    400,
                )
                self.assertEqual(
                    client.post("/api/control/scheduler/pause").status_code,
                    403,
                )
                self.assertEqual(
                    client.post(
                        "/api/control/scheduler/pause",
                        headers={"origin": "https://evil.example"},
                    ).status_code,
                    403,
                )
                allowed = client.post(
                    "/api/control/scheduler/pause",
                    headers={"origin": "http://testserver"},
                )
                self.assertEqual(allowed.status_code, 200)
                self.assertTrue(allowed.json()["scheduler_paused"])
                resumed = client.post(
                    "/api/control/scheduler/resume",
                    headers={"x-salamanda-control": "1"},
                )
                self.assertEqual(resumed.status_code, 200)
                self.assertFalse(resumed.json()["scheduler_paused"])


if __name__ == "__main__":
    unittest.main()
