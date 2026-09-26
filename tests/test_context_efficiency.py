from __future__ import annotations

import json
from pathlib import Path

import pytest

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


def test_canonical_detection_covers_core_and_dispatch_paths() -> None:
    assert is_canonical_locator("repo://nguyen1234asdasd/GPT-CONTROL-CORE/BOOTSTRAP.md")
    assert is_canonical_locator("dispatch://work_orders/WO-X.json")
    assert is_canonical_locator("GPT-DISPATCH/CURRENT_SHIFT.json")
    assert not is_canonical_locator("repo://example/project/src/app.py")


def test_safe_optional_compressor_never_compresses_canonical() -> None:
    compressor = SafeOptionalCompressor(lambda text: "compressed")
    raw = "MUST NOT alter authority semantics"
    value, changed = compressor.compress(raw, "GPT-CONTROL-CORE/BOOTSTRAP.md")
    assert value == raw
    assert changed is False


def test_optional_compressor_falls_back_on_backend_failure() -> None:
    def explode(_: str) -> str:
        raise RuntimeError("backend unavailable")

    compressor = SafeOptionalCompressor(explode)
    raw = "ordinary historical report"
    assert compressor.compress(raw, "reports/history.md") == (raw, False)


def test_context_packer_is_deterministic_and_keeps_provenance() -> None:
    items = [
        ContextItem("src/b.py", "def beta():\n    return 2\n", priority=1),
        ContextItem("src/a.py", "def alpha():\n    return 1\n", priority=1),
    ]
    packer = ContextPacker(max_noncanonical_item_tokens=64)
    one = packer.pack("alpha", items, budget_tokens=256)
    two = packer.pack("alpha", items, budget_tokens=256)
    assert one.to_dict() == two.to_dict()
    assert one.items[0].locator == "src/a.py"
    assert len(one.items[0].digest) == 64


def test_context_packer_does_not_truncate_canonical_truth() -> None:
    canonical = ContextItem(
        "GPT-DISPATCH/work_orders/WO-X.json",
        "X" * 1200,
        kind="canonical",
    )
    other = ContextItem("notes.txt", "alpha " * 100, priority=10)
    pack = ContextPacker(max_noncanonical_item_tokens=64).pack(
        "alpha", [canonical, other], budget_tokens=128
    )
    # If the exact canonical object cannot fit, it is omitted for explicit raw
    # retrieval rather than being presented as a complete-but-truncated truth.
    assert canonical.locator in pack.omitted_locators
    assert not any(i.locator == canonical.locator and i.truncated for i in pack.items)


def test_noncanonical_item_can_be_bounded_with_raw_locator_and_digest() -> None:
    item = ContextItem("logs/huge.txt", "alpha\n" * 3000)
    pack = ContextPacker(max_noncanonical_item_tokens=64).pack(
        "alpha", [item], budget_tokens=256
    )
    assert pack.items
    assert pack.items[0].truncated is True
    assert "retrieve raw source by locator+sha256" in pack.items[0].text


def test_context_fail_open_returns_raw_on_internal_error(monkeypatch: pytest.MonkeyPatch) -> None:
    packer = ContextPacker()
    items = [ContextItem("src/a.py", "hello")]

    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(packer, "pack", fail)
    result = packer.pack_fail_open("hello", items, 256)
    assert result.fallback_used is True
    assert result.items[0].text == "hello"
    assert result.items[0].truncated is False


def test_repo_map_is_deterministic_and_budgeted(tmp_path: Path) -> None:
    (tmp_path / "z.py").write_text("class Zebra:\n    pass\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Project\n## Usage\n", encoding="utf-8")
    (tmp_path / "state.json").write_text(json.dumps({"b": 2, "a": 1}), encoding="utf-8")
    mapper = RepoMapper()
    one = mapper.build(tmp_path, budget_tokens=256)
    two = mapper.build(tmp_path, budget_tokens=256)
    assert one == two
    assert "a.py :: symbols=alpha" in one
    assert "z.py :: symbols=Zebra" in one
    assert "README.md :: headings=Project | Usage" in one
    assert "state.json :: keys=a, b" in one
    assert estimate_tokens(one) <= 256


def test_tool_output_compactor_preserves_errors_and_raw_identity() -> None:
    raw = "\n".join(["ok"] * 100 + ["ERROR test_x failed"] + ["done"] * 100)
    result = ToolOutputCompactor(head_lines=2, tail_lines=2, diagnostic_lines=5).compact(
        raw, "artifact://run/123/stdout.log"
    )
    assert "ERROR test_x failed" in result.compact_text
    assert result.raw_locator == "artifact://run/123/stdout.log"
    assert len(result.raw_sha256) == 64
    assert result.estimated_compact_tokens < result.estimated_raw_tokens


def test_tool_output_redacts_obvious_secret_material() -> None:
    raw = "Authorization: Bearer super-secret-token\nERROR request failed"
    result = ToolOutputCompactor().compact(raw, "artifact://stdout")
    assert "super-secret-token" not in result.compact_text
    assert "[REDACTED]" in result.compact_text


def test_trajectory_condenser_preserves_structured_state_and_recent_events() -> None:
    events = [
        {"goal": "finish T1", "decision": "use A", "completed": "step 1"},
        {"failure": "test failed", "evidence": "run://1"},
        {"blocker": "missing input", "next_action": "fetch input"},
    ]
    result = TrajectoryCondenser(keep_recent=2).condense(events)
    assert result.goal == "finish T1"
    assert result.decisions == ("use A",)
    assert result.completed == ("step 1",)
    assert result.failures == ("test failed",)
    assert result.blockers == ("missing input",)
    assert result.evidence == ("run://1",)
    assert result.next_action == "fetch input"
    assert len(result.recent_events) == 2
    assert result.source_event_count == 3


def test_temporal_memory_supersession_keeps_provenance() -> None:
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
    assert [f.fact_id for f in active] == ["f2"]
    dumped = json.loads(memory.dump_json())
    assert next(f for f in dumped if f["fact_id"] == "f1")["valid_to"] is not None


def test_token_ledger_groups_context_cost_by_source_class() -> None:
    ledger = TokenLedger()
    ledger.add_text("bootstrap", "GPT-CONTROL-CORE/BOOTSTRAP.md", "a" * 40)
    ledger.add_text("tool", "artifact://1", "b" * 80)
    summary = ledger.summary()
    assert summary["estimated_tokens"] == 30
    assert summary["by_source_class"] == {"bootstrap": 10, "tool": 20}


def test_model_router_uses_terra_only_on_supported_surfaces() -> None:
    router = ModelRouter()
    work = router.choose("work", risk="normal", complexity="normal")
    assert work.preferred_model == "gpt-5.6-terra"
    assert work.escalation_model == "gpt-5.6-sol"
    assert work.selectable is True

    hard = router.choose("api", risk="high", complexity="high")
    assert hard.preferred_model == "gpt-5.6-sol"

    scheduled = router.choose("scheduled_task")
    assert scheduled.preferred_model == "gpt-5.6-sol"
    assert scheduled.selectable is False
    assert "not selectable" in scheduled.reason


def test_engine_wires_telemetry_and_context_pack() -> None:
    engine = ContextEfficiencyEngine()
    pack = engine.build_pack(
        "alpha",
        [ContextItem("src/a.py", "def alpha(): pass", kind="repo")],
        budget_tokens=256,
    )
    assert pack.items
    assert engine.ledger.summary()["by_source_class"]["repo"] > 0
