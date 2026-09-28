from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "salamanda_oob_supervisor.py"
SPEC = importlib.util.spec_from_file_location("salamanda_oob_supervisor", SCRIPT)
assert SPEC and SPEC.loader
OOB = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = OOB
SPEC.loader.exec_module(OOB)


class OOBHostSupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.cfg = OOB.SupervisorConfig(
            host_id="server-linux",
            dispatch_repo="https://github.com/example/dispatch.git",
            dispatch_branch="main",
            work_root=self.root / "state",
            poll_seconds=1.0,
            allowed_roots=(self.root,),
            allowed_exec=(sys.executable,),
            allowed_services=("salamanda.service",),
            max_output_bytes=4096,
            git_timeout_seconds=5,
            default_timeout_seconds=30,
        )
        now = dt.datetime.now(dt.timezone.utc)
        self.now = now
        self.base = {
            "schema_version": OOB.SCHEMA_VERSION,
            "operation_id": "OOB-TEST-001",
            "target_host": "server-linux",
            "nonce": "0123456789abcdef0123456789abcdef",
            "created_at": (now - dt.timedelta(seconds=5)).isoformat(),
            "expires_at": (now + dt.timedelta(minutes=5)).isoformat(),
            "action": "runtime_probe",
            "effect_class": "read_only",
            "cwd": str(self.root),
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_valid_read_only_probe(self) -> None:
        cmd = OOB.validate_command(dict(self.base), self.cfg, now=self.now)
        self.assertEqual(cmd.operation_id, "OOB-TEST-001")
        self.assertEqual(cmd.idempotency, "safe_retry")
        self.assertFalse(cmd.authorization_explicit)

    def test_wrong_target_fails_closed(self) -> None:
        raw = dict(self.base, target_host="win-gpu")
        with self.assertRaisesRegex(OOB.OOBError, "target_host"):
            OOB.validate_command(raw, self.cfg, now=self.now)

    def test_expired_command_fails_closed(self) -> None:
        raw = dict(
            self.base,
            created_at=(self.now - dt.timedelta(minutes=10)).isoformat(),
            expires_at=(self.now - dt.timedelta(minutes=1)).isoformat(),
        )
        with self.assertRaisesRegex(OOB.OOBError, "expired"):
            OOB.validate_command(raw, self.cfg, now=self.now)

    def test_service_restart_requires_explicit_authorization(self) -> None:
        raw = dict(
            self.base,
            action="service_restart",
            effect_class="service_control",
            service="salamanda.service",
        )
        with self.assertRaisesRegex(OOB.OOBError, "authorization.explicit"):
            OOB.validate_command(raw, self.cfg, now=self.now)

    def test_mutating_effect_must_be_no_retry(self) -> None:
        raw = dict(
            self.base,
            action="service_restart",
            effect_class="service_control",
            service="salamanda.service",
            authorization={"explicit": True},
            idempotency="safe_retry",
        )
        with self.assertRaisesRegex(OOB.OOBError, "idempotency=no_retry"):
            OOB.validate_command(raw, self.cfg, now=self.now)

    def test_generic_exec_always_requires_explicit_authorization(self) -> None:
        raw = dict(
            self.base,
            action="exec",
            effect_class="read_only",
            argv=[sys.executable, "--version"],
        )
        with self.assertRaisesRegex(OOB.OOBError, "generic exec"):
            OOB.validate_command(raw, self.cfg, now=self.now)

    def test_cwd_outside_allowlist_fails_closed(self) -> None:
        raw = dict(self.base, cwd=str(self.root.parent / "outside-oob-root"))
        with self.assertRaisesRegex(OOB.OOBError, "outside allowed roots"):
            OOB.validate_command(raw, self.cfg, now=self.now)

    def test_secret_redaction(self) -> None:
        text = "Authorization: Bearer abcdefghijklmnop token=super-secret ghp_1234567890abcdefghij"
        redacted = OOB.redact_output(text)
        self.assertNotIn("super-secret", redacted)
        self.assertNotIn("ghp_1234567890abcdefghij", redacted)
        self.assertIn("<redacted>", redacted)

    def test_result_branch_is_identity_bound(self) -> None:
        self.assertEqual(
            OOB.result_branch("server-linux", "OOB-TEST-001"),
            "oob-result/server-linux/OOB-TEST-001",
        )


if __name__ == "__main__":
    unittest.main()
