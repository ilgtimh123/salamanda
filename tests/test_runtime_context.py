from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import unittest

from salamanda.config import RepoConfig
from salamanda.context_efficiency import sha256_text
from salamanda.runtime_context import (
    VerifiedContextResolver,
    build_compact_record,
    select_runtime_context,
)
from salamanda.task import TaskSpec
from salamanda.worker import _build_prompt


class RuntimeContextTests(unittest.TestCase):
    def test_canonical_context_always_returns_exact_raw(self) -> None:
        raw = '{"epoch":54,"status":"ACTIVE"}'
        record = build_compact_record(raw, "GPT-DISPATCH/CURRENT_SHIFT.json")
        selection = VerifiedContextResolver().resolve(
            raw, "GPT-DISPATCH/CURRENT_SHIFT.json", record
        )
        self.assertFalse(selection.used_compact)
        self.assertEqual(selection.reason, "CANONICAL_RAW")
        self.assertEqual(selection.text, raw)

    def test_missing_compact_falls_back_to_exact_raw(self) -> None:
        raw = "ordinary retry output"
        selection = VerifiedContextResolver().resolve(raw, "runtime://retry", None)
        self.assertFalse(selection.used_compact)
        self.assertEqual(selection.reason, "MISSING_COMPACT_RAW")
        self.assertEqual(selection.text, raw)

    def test_stale_source_digest_falls_back_to_current_raw(self) -> None:
        old = "ERROR stale epoch denied\nold detail"
        current = "ERROR stale epoch denied\nnew authoritative detail"
        record = build_compact_record(old, "runtime://retry")
        selection = VerifiedContextResolver().resolve(current, "runtime://retry", record)
        self.assertFalse(selection.used_compact)
        self.assertEqual(selection.reason, "STALE_SOURCE_RAW")
        self.assertEqual(selection.text, current)

    def test_corrupt_compact_digest_falls_back_to_raw(self) -> None:
        raw = "ERROR failed verifier\n" + "detail\n" * 100
        record = build_compact_record(raw, "runtime://retry")
        corrupt = replace(record, compact_text=record.compact_text + "tampered")
        selection = VerifiedContextResolver().resolve(raw, "runtime://retry", corrupt)
        self.assertFalse(selection.used_compact)
        self.assertEqual(selection.reason, "CORRUPT_COMPACT_RAW")
        self.assertEqual(selection.text, raw)

    def test_lossy_required_marker_falls_back_to_raw_even_with_valid_digest(self) -> None:
        marker = "ERROR stale authority denied"
        raw = "head\n" + marker + "\n" + "tail\n" * 20
        record = build_compact_record(raw, "runtime://retry", required_markers=(marker,))
        lossy_text = "head\ntail"
        lossy = replace(
            record,
            compact_text=lossy_text,
            compact_sha256=sha256_text(lossy_text),
        )
        selection = VerifiedContextResolver().resolve(raw, "runtime://retry", lossy)
        self.assertFalse(selection.used_compact)
        self.assertEqual(selection.reason, "LOSSY_REQUIRED_MARKER_RAW")
        self.assertEqual(selection.text, raw)

    def test_valid_compact_reduces_retry_context_and_preserves_diagnostics(self) -> None:
        raw = "\n".join(
            [f"ordinary trace {i} payload payload payload" for i in range(1200)]
            + ["ERROR stale epoch denied"]
            + [f"tail trace {i}" for i in range(1200)]
        )
        selection = select_runtime_context(raw, "runtime://retry", enabled=True)
        self.assertTrue(selection.used_compact)
        self.assertEqual(selection.reason, "VERIFIED_COMPACT")
        self.assertIn("ERROR stale epoch denied", selection.text)
        self.assertGreater(selection.reduction_ratio, 0.80)

    def test_worker_prompt_opt_in_compacts_only_previous_error(self) -> None:
        repo = RepoConfig(id="TST", url="https://example.invalid/repo.git")
        task = TaskSpec(
            id="CTX-001",
            status="ready",
            priority=1,
            timeout_minutes=None,
            base_branch=None,
            result_branch="agent/CTX-001",
            allowed_paths=("src/**",),
            test_commands=(),
            evaluators=(),
            steps=(),
            commit_message="ctx test",
            body="CANONICAL TASK BODY MUST REMAIN EXACT",
            source_path=Path(".agent/tasks/CTX-001.md"),
            spec_hash="abc123",
        )
        previous = "\n".join(
            [f"noise {i} xxxxxxxxxxxxxxxxxxxxxxxxxx" for i in range(1500)]
            + ["ERROR acceptance verifier failed"]
            + [f"tail {i}" for i in range(1500)]
        )
        baseline = _build_prompt(repo, task, 2, previous, context_efficiency_enabled=False)
        optimized = _build_prompt(repo, task, 2, previous, context_efficiency_enabled=True)
        self.assertIn(task.body, optimized)
        self.assertIn("ERROR acceptance verifier failed", optimized)
        self.assertIn("retry-context provenance", optimized)
        self.assertLess(len(optimized), len(baseline))


if __name__ == "__main__":
    unittest.main()
