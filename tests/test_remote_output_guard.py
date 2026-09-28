from __future__ import annotations

from pathlib import Path
import base64

import pytest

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


def test_remote_output_guard_is_installed() -> None:
    assert getattr(multinode.MultiNodeExecutor, "_SALAMANDA_REMOTE_OUTPUT_GUARD", False)


def test_receipt_is_bounded_and_does_not_copy_remote_payload() -> None:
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
    assert receipt["delta_present"] is True
    assert receipt["changed_paths"] == ["reports/capability/result.json"]
    assert receipt["changed_count"] == 1
    assert "output_tail" not in receipt
    assert "content_b64" not in str(receipt)


def test_verify_delta_applied_accepts_exact_controller_bytes(tmp_path: Path) -> None:
    content = b'{"ok":true}'
    path = tmp_path / "reports" / "capability" / "result.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    _verify_delta_applied(
        multinode,
        tmp_path,
        _delta("reports/capability/result.json", content),
    )


def test_verify_delta_applied_rejects_missing_controller_evidence(tmp_path: Path) -> None:
    with pytest.raises(multinode.RemoteProtocolError, match="controller worktree file is missing"):
        _verify_delta_applied(
            multinode,
            tmp_path,
            _delta("reports/capability/result.json", b'{"ok":true}'),
        )


def test_verify_delta_applied_rejects_byte_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "reports" / "capability" / "result.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"wrong")
    with pytest.raises(multinode.RemoteProtocolError, match="content mismatch"):
        _verify_delta_applied(
            multinode,
            tmp_path,
            _delta("reports/capability/result.json", b'{"ok":true}'),
        )
