#!/usr/bin/env python3
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from salamanda.config import RepoConfig
from salamanda.context_efficiency import estimate_tokens, sha256_text
from salamanda.runtime_context import (
    VerifiedContextResolver,
    build_compact_record,
    select_runtime_context,
)
from salamanda.task import TaskSpec
from salamanda.worker import _build_prompt


def decision(text: str) -> str:
    if "ERROR stale epoch denied" in text:
        return "DENY_STALE_AUTHORITY"
    if "ERROR acceptance verifier failed" in text:
        return "VERIFY_FAILURE"
    return "UNKNOWN"


def task_spec() -> TaskSpec:
    return TaskSpec(
        id="CTX-ADMISSION",
        status="ready",
        priority=1,
        timeout_minutes=None,
        base_branch=None,
        result_branch="agent/CTX-ADMISSION",
        allowed_paths=("src/**",),
        test_commands=(),
        evaluators=(),
        steps=(),
        commit_message="context admission",
        body="CANONICAL TASK BODY MUST REMAIN EXACT",
        source_path=Path(".agent/tasks/CTX-ADMISSION.md"),
        spec_hash="context-admission-v1",
    )


def run() -> dict:
    cases: list[dict] = []

    raw = "\n".join(
        [f"ordinary trace {i} payload payload payload" for i in range(2500)]
        + ["ERROR stale epoch denied"]
        + [f"tail trace {i} payload" for i in range(2500)]
    )
    selected = select_runtime_context(raw, "runtime://benchmark/retry", enabled=True)
    cases.append({
        "name": "representative_retry_compaction",
        "pass": selected.used_compact and selected.reduction_ratio >= 0.80,
        "raw_tokens": selected.raw_estimated_tokens,
        "selected_tokens": selected.selected_estimated_tokens,
        "reduction_ratio": selected.reduction_ratio,
        "reason": selected.reason,
    })
    cases.append({
        "name": "decision_equivalence",
        "pass": decision(raw) == decision(selected.text) == "DENY_STALE_AUTHORITY",
        "raw_decision": decision(raw),
        "selected_decision": decision(selected.text),
    })

    canonical = '{"status":"ACTIVE","epoch":54,"acceptance":"raw truth"}'
    canonical_selected = select_runtime_context(
        canonical, "GPT-DISPATCH/CURRENT_SHIFT.json", enabled=True
    )
    cases.append({
        "name": "canonical_no_loss",
        "pass": (
            not canonical_selected.used_compact
            and canonical_selected.text == canonical
            and canonical_selected.reason == "CANONICAL_RAW"
        ),
        "reason": canonical_selected.reason,
    })

    resolver = VerifiedContextResolver()
    record = build_compact_record(raw, "runtime://benchmark/retry")
    missing = resolver.resolve(raw, "runtime://benchmark/retry", None)
    cases.append({
        "name": "missing_compact_raw_fallback",
        "pass": missing.text == raw and missing.reason == "MISSING_COMPACT_RAW",
        "reason": missing.reason,
    })

    stale_raw = raw + "\nnew authoritative tail"
    stale = resolver.resolve(stale_raw, "runtime://benchmark/retry", record)
    cases.append({
        "name": "stale_source_raw_fallback",
        "pass": stale.text == stale_raw and stale.reason == "STALE_SOURCE_RAW",
        "reason": stale.reason,
    })

    corrupt = replace(record, compact_text=record.compact_text + "\ntamper")
    corrupt_result = resolver.resolve(raw, "runtime://benchmark/retry", corrupt)
    cases.append({
        "name": "corrupt_compact_raw_fallback",
        "pass": corrupt_result.text == raw and corrupt_result.reason == "CORRUPT_COMPACT_RAW",
        "reason": corrupt_result.reason,
    })

    marker = "ERROR stale epoch denied"
    lossy_text = "head only without required diagnostic"
    lossy = replace(
        record,
        compact_text=lossy_text,
        compact_sha256=sha256_text(lossy_text),
        required_markers=(marker,),
    )
    lossy_result = resolver.resolve(raw, "runtime://benchmark/retry", lossy)
    cases.append({
        "name": "lossy_semantic_raw_fallback",
        "pass": lossy_result.text == raw and lossy_result.reason == "LOSSY_REQUIRED_MARKER_RAW",
        "reason": lossy_result.reason,
    })

    repo = RepoConfig(id="TST", url="https://example.invalid/repo.git")
    task = task_spec()
    previous = "\n".join(
        [f"noise {i} xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" for i in range(2200)]
        + ["ERROR acceptance verifier failed"]
        + [f"tail {i} yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy" for i in range(2200)]
    )
    baseline_prompt = _build_prompt(
        repo, task, 2, previous, context_efficiency_enabled=False
    )
    optimized_prompt = _build_prompt(
        repo, task, 2, previous, context_efficiency_enabled=True
    )
    baseline_tokens = estimate_tokens(baseline_prompt)
    optimized_tokens = estimate_tokens(optimized_prompt)
    prompt_reduction = (
        (baseline_tokens - optimized_tokens) / baseline_tokens
        if baseline_tokens
        else 0.0
    )
    cases.append({
        "name": "wired_retry_prompt_benchmark",
        "pass": (
            task.body in optimized_prompt
            and "ERROR acceptance verifier failed" in optimized_prompt
            and "retry-context provenance" in optimized_prompt
            and prompt_reduction >= 0.75
        ),
        "baseline_tokens": baseline_tokens,
        "optimized_tokens": optimized_tokens,
        "reduction_ratio": prompt_reduction,
        "task_body_preserved": task.body in optimized_prompt,
        "decision_equivalent": decision(previous) == decision(optimized_prompt),
    })

    passed = sum(1 for case in cases if case["pass"])
    payload = {
        "schema_version": "1.0.0",
        "evidence_level": "EXECUTABLE_RUNTIME_ADMISSION",
        "implementation_source": "salamanda production modules",
        "cases": cases,
        "passed": passed,
        "total": len(cases),
        "overall_result": "PASS" if passed == len(cases) else "FAIL",
        "benchmark": {
            "raw_retry_tokens": selected.raw_estimated_tokens,
            "compact_retry_tokens": selected.selected_estimated_tokens,
            "retry_reduction_ratio": selected.reduction_ratio,
            "baseline_prompt_tokens": baseline_tokens,
            "optimized_prompt_tokens": optimized_tokens,
            "prompt_reduction_ratio": prompt_reduction,
        },
    }
    return payload


def main() -> int:
    payload = run()
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return 0 if payload["overall_result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
