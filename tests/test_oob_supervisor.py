from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "scripts" / "salamanda_oob_supervisor.py"
SPEC = importlib.util.spec_from_file_location("salamanda_oob_supervisor_test_module", MODULE_PATH)
assert SPEC and SPEC.loader
oob = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = oob
SPEC.loader.exec_module(oob)


class OOBSupervisorTests(unittest.TestCase):
    def cfg(self, root: Path):
        return oob.SupervisorConfig(
            host_id="server-linux",
            dispatch_repo="https://example.invalid/GPT-DISPATCH.git",
            dispatch_branch="main",
            work_root=root / "state",
            poll_seconds=15.0,
            allowed_roots=(root.resolve(),),
            allowed_exec=("git",),
            allowed_services=("salamanda.service",),
            max_output_bytes=10000,
            git_timeout_seconds=30,
            default_timeout_seconds=30,
        )

    def command(self, root: Path, now: dt.datetime | None = None):
        now = now or dt.datetime.now(dt.timezone.utc)
        return {
            "schema_version": "1.0.0",
            "operation_id": "SAL-OOB-TEST-001",
            "target_host": "server-linux",
            "nonce": "0123456789abcdef0123456789abcdef",
            "created_at": now.isoformat(),
            "expires_at": (now + dt.timedelta(minutes=10)).isoformat(),
            "action": "runtime_probe",
            "effect_class": "read_only",
            "idempotency": "safe_retry",
            "timeout_seconds": 30,
            "cwd": str(root),
            "authorization": {"explicit": False},
        }

    def test_runtime_probe_accepts_target_ttl_and_root(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = self.cfg(root)
            now = dt.datetime.now(dt.timezone.utc)
            parsed = oob.validate_command(self.command(root, now), cfg, now=now)
            self.assertEqual(parsed.operation_id, "SAL-OOB-TEST-001")
            self.assertEqual(parsed.action, "runtime_probe")
            self.assertEqual(parsed.idempotency, "safe_retry")

    def test_expired_command_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = self.cfg(root)
            now = dt.datetime.now(dt.timezone.utc)
            cmd = self.command(root, now - dt.timedelta(hours=2))
            with self.assertRaisesRegex(oob.OOBError, "expired"):
                oob.validate_command(cmd, cfg, now=now)

    def test_wrong_host_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = self.cfg(root)
            now = dt.datetime.now(dt.timezone.utc)
            cmd = self.command(root, now)
            cmd["target_host"] = "win-gpu"
            with self.assertRaisesRegex(oob.OOBError, "target_host"):
                oob.validate_command(cmd, cfg, now=now)

    def test_mutation_requires_explicit_authorization_and_no_retry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = self.cfg(root)
            now = dt.datetime.now(dt.timezone.utc)
            cmd = self.command(root, now)
            cmd.update({
                "action": "service_restart",
                "effect_class": "service_control",
                "service": "salamanda.service",
                "authorization": {"explicit": False},
                "idempotency": "no_retry",
            })
            with self.assertRaisesRegex(oob.OOBError, "authorization"):
                oob.validate_command(cmd, cfg, now=now)

            cmd["authorization"] = {"explicit": True}
            cmd["idempotency"] = "safe_retry"
            with self.assertRaisesRegex(oob.OOBError, "no_retry"):
                oob.validate_command(cmd, cfg, now=now)

    def test_generic_exec_is_allowlisted(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = self.cfg(root)
            now = dt.datetime.now(dt.timezone.utc)
            cmd = self.command(root, now)
            cmd.update({
                "action": "exec",
                "effect_class": "bounded_exec",
                "authorization": {"explicit": True},
                "idempotency": "no_retry",
                "argv": ["definitely-not-allowlisted", "--version"],
            })
            with self.assertRaisesRegex(oob.OOBError, "allowlisted"):
                oob.validate_command(cmd, cfg, now=now)

    def test_cwd_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = self.cfg(root)
            now = dt.datetime.now(dt.timezone.utc)
            cmd = self.command(root, now)
            cmd["cwd"] = str(root.parent)
            with self.assertRaisesRegex(oob.OOBError, "outside allowed roots"):
                oob.validate_command(cmd, cfg, now=now)

    def test_result_branch_is_deterministic_and_sanitized(self):
        branch = oob.result_branch("server-linux", "SAL-OOB-TEST-001")
        self.assertEqual(branch, "oob-result/server-linux/SAL-OOB-TEST-001")

    def test_redaction_masks_common_secret_shapes(self):
        text = "Authorization: Bearer abcdefghijklmnop token=supersecret ghp_ABCDEFGHIJKLMNOPQRST"
        redacted = oob.redact_output(text)
        self.assertNotIn("abcdefghijklmnop", redacted)
        self.assertNotIn("supersecret", redacted)
        self.assertNotIn("ghp_ABCDEFGHIJKLMNOPQRST", redacted)


if __name__ == "__main__":
    unittest.main()
