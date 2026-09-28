from __future__ import annotations

from pathlib import Path
import base64
import tempfile
import unittest

from salamanda import multinode
from salamanda.remote_output_guard import _receipt, _verify_delta_applied


def _delta(path: str, content: bytes):
    return {
        "changed": [
            {
                "path": path,
                "mode": 0o644,
                "content_b64": base64.b64encode(content).decode("ascii"),
            }
        ],
        "deleted": [],
    }


class RemoteOutputGuardTests(unittest.TestCase):
    def test_remote_output_guard_is_installed(self) -> None:
        self.assertTrue(
            getattr(multinode.MultiNodeExecutor, "_SALAMANDA_REMOTE_OUTPUT_GUARD", False)
        )

    def test_receipt_is_bounded_and_does_not_copy_remote_payload(self) -> None:
        payload = {
            "status": "completed",
            "node_id": "win-gpu",
            "job_id": "job-123",
            "returncode": 0,
            "timed_out": False,
            "result": "success",
            "sync_error": None,
            "output_tail": "sensitive-or-large-output",
            "delta": _delta("reports/capability/result.json", b'{"ok":true}'),
        }
        receipt = _receipt(payload)
        self.assertIs(receipt["delta_present"], True)
        self.assertEqual(receipt["changed_paths"], ["reports/capability/result.json"])
        self.assertEqual(receipt["changed_count"], 1)
        self.assertNotIn("output_tail", receipt)
        self.assertNotIn("content_b64", str(receipt))

    def test_verify_delta_applied_accepts_exact_controller_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            content = b'{"ok":true}'
            path = root / "reports" / "capability" / "result.json"
            path.parent.mkdir(parents=True)
            path.write_bytes(content)
            _verify_delta_applied(
                multinode,
                root,
                _delta("reports/capability/result.json", content),
            )

    def test_verify_delta_applied_rejects_missing_controller_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaisesRegex(
                multinode.RemoteProtocolError,
                "controller worktree file is missing",
            ):
                _verify_delta_applied(
                    multinode,
                    Path(temp_dir),
                    _delta("reports/capability/result.json", b'{"ok":true}'),
                )

    def test_verify_delta_applied_rejects_byte_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = root / "reports" / "capability" / "result.json"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"wrong")
            with self.assertRaisesRegex(multinode.RemoteProtocolError, "content mismatch"):
                _verify_delta_applied(
                    multinode,
                    root,
                    _delta("reports/capability/result.json", b'{"ok":true}'),
                )


if __name__ == "__main__":
    unittest.main()
