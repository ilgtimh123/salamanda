from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from salamanda.context_efficiency import (
    ContextEfficiencyEngine,
    ContextItem,
    ContextPacker,
    MemoryFact,
    ModelRouter,
    RepoMapper,
    SafeOptionalCompressor,
    TemporalMemory,
    TokenLedger,
    ToolOutputCompactor,
    TrajectoryCondenser,
    estimate_tokens,
    is_canonical_locator,
)


class ContextEfficiencyTests(unittest.TestCase):
    def test_canonical_detection_covers_core_and_dispatch_paths(self) -> None:
        self.assertTrue(is_canonical_locator("repo://nguyen1234asdasd/GPT-CONTROL-CORE/BOOTSTRAP.md"))
        self.assertTrue(is_canonical_locator("dispatch://work_orders/WO-X.json"))
        self.assertTrue(is_canonical_locator("GPT-DISPATCH/CURRENT_SHIFT.json"))
        self.assertFalse(is_canonical_locator("repo://example/project/src/app.py"))

    def test_safe_optional_compressor_never_compresses_canonical(self) -> None:
        compressor = SafeOptionalCompressor(lambda text: "compressed")
        raw = "MUST NOT alter authority semantics"
        value, changed = compressor.compress(raw, "GPT-CONTROL-CORE/BOOTSTRAP.md")
        self.assertEqual(value, raw)
        self.assertFalse(changed)

    def test_optional_compressor_falls_back_on_backend_failure(self) -> None:
        def explode(_: str) -> str:
            raise RuntimeError("backend unavailable")

        compressor = SafeOptionalCompressor(explode)
        raw = "ordinary historical report"
        self.assertEqual(compressor.compress(raw, "reports/history.md"), (raw, False))

    def test_context_packer_is_deterministic_and_keeps_provenance(self) -> None:
        items = [
            ContextItem("src/b.py", "def beta():\n    return 2\n", priority=1),
            ContextItem("src/a.py", "def alpha():\n    return 1\n", priority=1),
        ]
        packer = ContextPacker(max_noncanonical_item_tokens=64)
        one = packer.pack("alpha", items, budget_tokens=256)
        two = packer.pack("alpha", items, budget_tokens=256)
        self.assertEqual(one.to_dict(), two.to_dict())
        self.assertEqual(one.items[0].locator, "src/a.py")
        self.assertEqual(len(one.items[0].digest), 64)

    def test_context_packer_does_not_truncate_canonical_truth(self) -> None:
        canonical = ContextItem(
            "GPT-DISPATCH/work_orders/WO-X.json",
            "X" * 1200,
            kind="canonical",
        )
        other = ContextItem("notes.txt", "alpha " * 100, priority=10)
        pack = ContextPacker(max_noncanonical_item_tokens=64).pack(
            "alpha", [canonical, other], budget_tokens=128
        )
        self.assertIn(canonical.locator, pack.omitted_locators)
        self.assertFalse(any(i.locator == canonical.locator and i.truncated for i in pack.items))

    def test_noncanonical_item_can_be_bounded_with_raw_locator_and_digest(self) -> None:
        item = ContextItem("logs/huge.txt", "alpha\n" * 3000)
        pack = ContextPacker(max_noncanonical_item_tokens=64).pack(
            "alpha", [item], budget_tokens=256
        )
        self.assertTrue(pack.items)
        self.assertTrue(pack.items[0].truncated)
        self.assertIn("retrieve raw source by locator+sha256", pack.items[0].text)

    def test_context_fail_open_returns_raw_on_internal_error(self) -> None:
        packer = ContextPacker()
        items = [ContextItem("src/a.py", "hello")]
        with patch.object(packer, "pack", side_effect=RuntimeError("boom")):
            result = packer.pack_fail_open("hello", items, 256)
        self.assertTrue(result.fallback_used)
        self.assertEqual(result.items[0].text, "hello")
        self.assertFalse(result.items[0].truncated)

    def test_repo_map_is_deterministic_and_budgeted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "z.py").write_text("class Zebra:\n    pass\n", encoding="utf-8")
            (root / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
            (root / "README.md").write_text("# Project\n## Usage\n", encoding="utf-8")
            (root / "state.json").write_text(json.dumps({"b": 2, "a": 1}), encoding="utf-8")
            mapper = RepoMapper()
            one = mapper.build(root, budget_tokens=256)
            two = mapper.build(root, budget_tokens=256)
        self.assertEqual(one, two)
        self.assertIn("a.py :: symbols=alpha", one)
        self.assertIn("z.py :: symbols=Zebra", one)
        self.assertIn("README.md :: headings=Project | Usage", one)
        self.assertIn("state.json :: keys=a, b", one)
        self.assertLessEqual(estimate_tokens(one), 256)

    def test_tool_output_compactor_preserves_errors_and_raw_identity(self) -> None:
        raw = "\n".join(["ok"] * 100 + ["ERROR test_x failed"] + ["done"] * 100)
        result = ToolOutputCompactor(head_lines=2, tail_lines=2, diagnostic_lines=5).compact(
            raw, "artifact://run/123/stdout.log"
        )
        self.assertIn("ERROR test_x failed", result.compact_text)
        self.assertEqual(result.raw_locator, "artifact://run/123/stdout.log")
        self.assertEqual(len(result.raw_sha256), 64)
        self.assertLess(result.estimated_compact_tokens, result.estimated_raw_tokens)

    def test_tool_output_redacts_obvious_secret_material(self) -> None:
        raw = "Authorization: Bearer super-secret-token\nERROR request failed"
        result = ToolOutputCompactor().compact(raw, "artifact://stdout")
        self.assertNotIn("super-secret-token", result.compact_text)
        self.assertIn("[REDACTED]", result.compact_text)

    def test_trajectory_condenser_preserves_structured_state_and_recent_events(self) -> None:
        events = [
            {"goal": "finish T1", "decision": "use A", "completed": "step 1"},
            {"failure": "test failed", "evidence": "run://1"},
            {"blocker": "missing input", "next_action": "fetch input"},
        ]
        result = TrajectoryCondenser(keep_recent=2).condense(events)
        self.assertEqual(result.goal, "finish T1")
        self.assertEqual(result.decisions, ("use A",))
        self.assertEqual(result.completed, ("step 1",))
        self.assertEqual(result.failures, ("test failed",))
        self.assertEqual(result.blockers, ("missing input",))
        self.assertEqual(result.evidence, ("run://1",))
        self.assertEqual(result.next_action, "fetch input")
        self.assertEqual(len(result.recent_events), 2)
        self.assertEqual(result.source_event_count, 3)

    def test_temporal_memory_supersession_keeps_provenance(self) -> None:
        memory = TemporalMemory()
        old = MemoryFact(
            fact_id="f1",
            subject="T74",
            predicate="state",
            value="IN_PROGRESS",
            source_locator="dispatch://work_orders/T74",
            valid_from="2026-09-26T10:00:00Z",
        )
        memory.add(old)
        new = MemoryFact(
            fact_id="f2",
            subject="T74",
            predicate="state",
            value="DONE",
            source_locator="dispatch://work_orders/T74@sha=abc",
            valid_from="2026-09-26T11:00:00Z",
            supersedes="f1",
        )
        memory.supersede("f1", new, "2026-09-26T11:00:00Z")
        active = memory.query("T74 state")
        self.assertEqual([f.fact_id for f in active], ["f2"])
        dumped = json.loads(memory.dump_json())
        self.assertIsNotNone(next(f for f in dumped if f["fact_id"] == "f1")["valid_to"])

    def test_token_ledger_groups_context_cost_by_source_class(self) -> None:
        ledger = TokenLedger()
        ledger.add_text("bootstrap", "GPT-CONTROL-CORE/BOOTSTRAP.md", "a" * 40)
        ledger.add_text("tool", "artifact://1", "b" * 80)
        summary = ledger.summary()
        self.assertEqual(summary["estimated_tokens"], 30)
        self.assertEqual(summary["by_source_class"], {"bootstrap": 10, "tool": 20})

    def test_model_router_uses_terra_only_on_supported_surfaces(self) -> None:
        router = ModelRouter()
        work = router.choose("work", risk="normal", complexity="normal")
        self.assertEqual(work.preferred_model, "gpt-5.6-terra")
        self.assertEqual(work.escalation_model, "gpt-5.6-sol")
        self.assertTrue(work.selectable)

        hard = router.choose("api", risk="high", complexity="high")
        self.assertEqual(hard.preferred_model, "gpt-5.6-sol")

        scheduled = router.choose("scheduled_task")
        self.assertEqual(scheduled.preferred_model, "gpt-5.6-sol")
        self.assertFalse(scheduled.selectable)
        self.assertIn("not selectable", scheduled.reason)

    def test_engine_wires_telemetry_and_context_pack(self) -> None:
        engine = ContextEfficiencyEngine()
        pack = engine.build_pack(
            "alpha",
            [ContextItem("src/a.py", "def alpha(): pass", kind="repo")],
            budget_tokens=256,
        )
        self.assertTrue(pack.items)
        self.assertGreater(engine.ledger.summary()["by_source_class"]["repo"], 0)


if __name__ == "__main__":
    unittest.main()
