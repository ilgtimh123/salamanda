from __future__ import annotations

import json

from salamanda.context_authority import (
    PolicyAwareContextPacker,
    PolicyAwareSafeOptionalCompressor,
    is_authoritative_locator,
    project_policy_locators,
)
from salamanda.context_efficiency import ContextItem, is_canonical_locator
from salamanda.runtime_context import build_compact_record, select_runtime_context


def run() -> dict:
    repo = "nguyen1234asdasd/aff"
    policy_path = "GPT_MUST_READ_BEFORE_DOING.md"
    locator = f"repo://{repo}/{policy_path}"
    raw_required = project_policy_locators(repo, [policy_path])
    raw = "AUTHORITATIVE PROJECT POLICY\n" + ("must obey current project policy\n" * 80)
    cases: list[dict] = []

    def case(name: str, ok: bool, observed) -> None:
        cases.append({"name": name, "pass": bool(ok), "observed": observed})

    static = is_canonical_locator(locator)
    case("project_policy_not_filename_hardcoded", static is False, static)

    authority = is_authoritative_locator(locator, raw_required_locators=raw_required)
    case("catalog_policy_is_raw_authoritative", authority, authority)

    compact = build_compact_record(raw, locator)
    runtime = select_runtime_context(
        raw, locator, enabled=True, cached_record=compact, authoritative=True
    )
    case(
        "runtime_context_authoritative_raw",
        runtime.text == raw and not runtime.used_compact and runtime.reason == "AUTHORITATIVE_RAW",
        {"raw_equal": runtime.text == raw, "used_compact": runtime.used_compact, "reason": runtime.reason},
    )

    pack = PolicyAwareContextPacker(
        max_noncanonical_item_tokens=64,
        raw_required_locators=raw_required,
    ).pack(
        "project policy",
        [ContextItem(locator, raw, kind="project_policy", canonical=False)],
        budget_tokens=1024,
    )
    item = pack.items[0] if pack.items else None
    case(
        "catalog_policy_cannot_be_downgraded_or_truncated",
        bool(item and item.canonical and not item.truncated and item.text == raw),
        None if item is None else {
            "canonical": item.canonical,
            "truncated": item.truncated,
            "raw_equal": item.text == raw,
        },
    )

    oversized = "RAW POLICY\n" + ("critical authority detail\n" * 500)
    oversized_pack = PolicyAwareContextPacker(
        max_noncanonical_item_tokens=64,
        raw_required_locators=raw_required,
    ).pack(
        "policy",
        [ContextItem(locator, oversized, kind="project_policy")],
        budget_tokens=128,
    )
    case(
        "oversized_policy_omitted_not_truncated",
        not oversized_pack.items and locator in oversized_pack.omitted_locators,
        {
            "item_count": len(oversized_pack.items),
            "omitted": locator in oversized_pack.omitted_locators,
        },
    )

    compressor = PolicyAwareSafeOptionalCompressor(
        lambda _text: "lossy summary",
        raw_required_locators=raw_required,
    )
    compressed, changed = compressor.compress(raw, locator)
    case(
        "lossy_compressor_bypasses_catalog_policy",
        compressed == raw and changed is False,
        {"raw_equal": compressed == raw, "changed": changed},
    )

    ordinary = f"repo://{repo}/src/app.py"
    ordinary_auth = is_authoritative_locator(ordinary, raw_required_locators=raw_required)
    case("ordinary_source_not_promoted", ordinary_auth is False, ordinary_auth)

    traversal_rejected = False
    try:
        project_policy_locators(repo, ["../outside.md"])
    except ValueError:
        traversal_rejected = True
    case("policy_path_traversal_rejected", traversal_rejected, traversal_rejected)

    passed = sum(1 for item in cases if item["pass"])
    return {
        "schema_version": "1.0.0",
        "suite": "T75_PROJECT_POLICY_RAW_AUTHORITY",
        "passed": passed,
        "total": len(cases),
        "overall_result": "PASS" if passed == len(cases) else "FAIL",
        "cases": cases,
    }


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    raise SystemExit(0 if result["overall_result"] == "PASS" else 1)
