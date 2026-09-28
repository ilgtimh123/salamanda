from __future__ import annotations

from pathlib import Path
import base64
import json
import os
import time
from typing import Any


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _receipt(payload: dict[str, Any]) -> dict[str, Any]:
    delta = payload.get("delta")
    changed_paths: list[str] = []
    deleted_paths: list[str] = []
    if isinstance(delta, dict):
        changed = delta.get("changed")
        deleted = delta.get("deleted")
        if isinstance(changed, list):
            for item in changed:
                if isinstance(item, dict):
                    changed_paths.append(str(item.get("path", "")))
        if isinstance(deleted, list):
            deleted_paths = [str(item) for item in deleted]
    return {
        "schema": 1,
        "status": payload.get("status"),
        "node_id": payload.get("node_id"),
        "job_id": payload.get("job_id"),
        "returncode": payload.get("returncode"),
        "timed_out": payload.get("timed_out"),
        "result": payload.get("result"),
        "sync_error": payload.get("sync_error"),
        "delta_present": isinstance(delta, dict),
        "changed_count": len(changed_paths),
        "deleted_count": len(deleted_paths),
        "changed_paths": changed_paths,
        "deleted_paths": deleted_paths,
        "observed_at": time.time(),
    }


def _verify_delta_applied(multinode_module, worktree: Path, delta: dict[str, Any]) -> None:
    changed = delta.get("changed")
    deleted = delta.get("deleted")
    if not isinstance(changed, list) or not isinstance(deleted, list):
        raise multinode_module.RemoteProtocolError("remote sync delta shape is invalid")

    root = worktree.resolve()
    for item in changed:
        if not isinstance(item, dict):
            raise multinode_module.RemoteProtocolError("remote changed-file entry is invalid")
        rel = multinode_module._safe_relative(str(item.get("path", "")))
        try:
            expected = base64.b64decode(str(item.get("content_b64", "")), validate=True)
        except Exception as exc:
            raise multinode_module.RemoteProtocolError(
                f"invalid remote file payload for {rel}"
            ) from exc
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            raise multinode_module.RemoteProtocolError(f"remote delta escapes worktree: {rel}")
        if not target.is_file():
            raise multinode_module.RemoteProtocolError(
                f"remote sync receipt lists {rel} but controller worktree file is missing"
            )
        if target.read_bytes() != expected:
            raise multinode_module.RemoteProtocolError(
                f"remote sync receipt/content mismatch for {rel}"
            )

    for value in deleted:
        rel = multinode_module._safe_relative(str(value))
        target = (root / rel).resolve()
        if target.exists():
            raise multinode_module.RemoteProtocolError(
                f"remote sync receipt lists deletion of {rel} but controller path still exists"
            )


def install() -> None:
    """Harden remote-output delivery without changing local execution semantics.

    A remote step configured with ``sync_back=true`` must not be promoted as a
    successful controller-visible execution unless the node exposes a completed
    result with a valid delta and the controller worktree actually contains the
    exact delta contents.  The bounded completion receipt is kept in the local
    attempt artifact directory so a failed transfer remains diagnosable and the
    normal plan-worker exception path preserves the remote job instead of
    cleaning it up after a false-success transition.
    """
    from . import multinode as multinode_module

    executor_cls = multinode_module.MultiNodeExecutor
    if getattr(executor_cls, "_SALAMANDA_REMOTE_OUTPUT_GUARD", False):
        return

    original_run_or_resume = executor_cls.run_or_resume

    def run_or_resume(
        self,
        *,
        worktree,
        step,
        timeout_seconds,
        log_path,
        env_extra,
        profile,
        unit_name,
        resume,
    ):
        result = original_run_or_resume(
            self,
            worktree=worktree,
            step=step,
            timeout_seconds=timeout_seconds,
            log_path=log_path,
            env_extra=env_extra,
            profile=profile,
            unit_name=unit_name,
            resume=resume,
        )

        if getattr(profile, "placement", "local") == "local" or not bool(
            getattr(profile, "sync_back", False)
        ):
            return result
        if not unit_name:
            raise multinode_module.RemoteProtocolError(
                "remote sync-back verification requires a durable job id"
            )

        placement_path = self._placement_path(Path(log_path))
        placement = self._load_placement(placement_path)
        if not isinstance(placement, dict) or not placement.get("node_id"):
            raise multinode_module.RemoteProtocolError(
                "remote sync-back verification cannot resolve persisted node placement"
            )
        node = self._node_by_id(str(placement["node_id"]))

        payload: dict[str, Any] | None = None
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                _, candidate = multinode_module.http_json(
                    node,
                    "GET",
                    f"/v1/jobs/{unit_name}",
                    timeout=self.config.remote_request_timeout_seconds,
                )
                payload = candidate
                break
            except Exception as exc:  # transient node serialization/network fault
                last_error = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))

        if payload is None:
            raise multinode_module.RemoteProtocolError(
                f"remote completion receipt unavailable after execution: {last_error}"
            )

        receipt_path = Path(log_path).parent / "remote-completion.json"
        _atomic_write_json(receipt_path, _receipt(payload))

        if str(payload.get("status", "")) != "completed":
            raise multinode_module.RemoteProtocolError(
                f"remote completion receipt has unexpected status {payload.get('status')!r}"
            )
        sync_error = payload.get("sync_error")
        if sync_error:
            raise multinode_module.RemoteProtocolError(
                f"remote job completed but sync-back failed: {sync_error}"
            )
        delta = payload.get("delta")
        if not isinstance(delta, dict):
            raise multinode_module.RemoteProtocolError(
                "remote job completed with sync_back=true but returned no controller-visible delta"
            )

        # The mature poll path normally applies the delta. Reapply it
        # idempotently, then verify exact bytes so a controller cannot promote a
        # remote exit-0 when the evidence never reached its worktree.
        multinode_module.apply_remote_delta(
            Path(worktree),
            delta,
            self.config.max_sync_bytes,
        )
        _verify_delta_applied(multinode_module, Path(worktree), delta)
        return result

    executor_cls.run_or_resume = run_or_resume
    executor_cls._SALAMANDA_REMOTE_OUTPUT_GUARD = True
