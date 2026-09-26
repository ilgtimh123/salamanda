# Salamanda Context Efficiency

## Goal

Reduce GPT input/tool/history usage without reducing reasoning authority or deleting evidence.

The invariant is:

> **select and index; do not replace canonical truth.**

Full raw sources remain retrievable. Canonical Core/Dispatch/control-law records are never lossy-compressed by this subsystem.

## Layers

| Layer | Salamanda implementation | External pattern/project |
|---|---|---|
| deterministic repository map | `RepoMapper` | Aider repo-map / Atlas pattern |
| selective context retrieval | `ContextPacker` | FastContext-style main-agent offload |
| project-policy raw authority | `PolicyAwareContextPacker` / `project_policy_locators` | catalog-driven authority binding |
| tool-output compaction | `ToolOutputCompactor` | RTK / context-compress pattern |
| trajectory compaction | `TrajectoryCondenser` | OpenHands condenser pattern |
| temporal provenance memory | `TemporalMemory` | Graphiti / Mem0 pattern |
| lossy document compression adapter | `SafeOptionalCompressor` | LLMLingua-style optional backend |
| token/context telemetry | `TokenLedger` | agent-cost-style observability |
| model routing advice | `ModelRouter` | Terra routine / Sol escalation |

These are implemented as local primitives first so production does not depend on a third-party service, API key, or model. External backends may be attached later behind the same safety invariants.

## Canonical no-loss rule

Locators matching Core/Dispatch/control-law sources are treated as canonical. Examples include:

- `GPT-CONTROL-CORE/...`
- `GPT-DISPATCH/...`
- `SYSTEM_MANIFEST.json`
- `BOOTSTRAP.md`
- `CURRENT_SHIFT.json`
- `requests/`, `work_orders/`, `checkpoints/`
- Core `protocols/` and `schemas/`

Project-local authoritative policy is also raw-required, but its identity is **not guessed from filenames**. The caller derives exact policy locators from the current `PROJECT_CATALOG.json` repository identity plus that project's current `policy_paths`, then supplies those locators to `PolicyAwareContextPacker` or `PolicyAwareSafeOptionalCompressor`. This keeps renamed/new policy files protected without adding project-specific filenames to the static Core/Dispatch marker list.

For raw-authoritative sources:

1. no lossy compressor is called;
2. a context budget may omit an oversized record, but it must not present a truncated record as complete truth;
3. the caller retrieves the exact raw source by locator when needed;
4. acceptance/evidence decisions continue to use immutable/raw evidence, not a summary;
5. an explicit `canonical=False` on a context item cannot downgrade a locator supplied by the current catalog as raw-required policy.

## Repository mapping

`RepoMapper` walks source structure deterministically and extracts bounded structural cues:

- top-level Python classes/functions;
- Markdown headings;
- top-level JSON keys;
- stable sorted file paths.

No LLM is required. This is intended to replace repeated exploratory reads of large repositories with a small navigation map.

## Context packing

`ContextPacker` scores candidate material using:

- query-term match;
- locator match;
- explicit priority;
- small canonical relevance bonus.

Every packed item includes its source locator and SHA-256 of the original text. Non-canonical large material may be bounded by a head/tail excerpt with an explicit raw-retrieval marker. Canonical material is exact or omitted.

For project policy, construct exact raw-required locators dynamically, for example:

```python
from salamanda.context_authority import PolicyAwareContextPacker, project_policy_locators

raw_required = project_policy_locators(
    "nguyen1234asdasd/aff",
    ["GPT_MUST_READ_BEFORE_DOING.md"],
)
packer = PolicyAwareContextPacker(raw_required_locators=raw_required)
```

The policy path in this example comes from the current catalog/policy metadata; the context layer does not infer policy authority from the filename.

## Tool-output compaction

`ToolOutputCompactor` keeps:

- bounded head/tail;
- diagnostic lines containing failures/errors/warnings/assertions/tracebacks;
- raw locator;
- raw SHA-256;
- raw vs compact estimated token counts.

Obvious credential/token/password/cookie patterns are redacted from the compact representation. Raw artifact retention remains the executor/evidence layer's responsibility.

## Trajectory condenser

Rather than replaying a full agent history, `TrajectoryCondenser` retains structured state:

- goal;
- decisions;
- completed work;
- failures;
- blockers;
- evidence references;
- next action;
- a bounded tail of recent raw events.

Raw trajectory/event storage is not deleted.

## Temporal/provenance memory

`TemporalMemory` is a lightweight local fallback. Each fact contains:

- subject/predicate/value;
- source locator;
- validity interval;
- supersession link;
- metadata.

It is an index, not authority. Retrieved facts point the worker back to canonical evidence before mutation/acceptance decisions.

A Graphiti or Mem0 backend can later be attached for richer semantic retrieval, provided it preserves provenance and never outranks canonical Dispatch.

## Optional LLMLingua-style compression

`SafeOptionalCompressor` accepts a callable backend but enforces two rules:

1. canonical sources bypass the backend;
2. backend failure/empty output returns the raw text.

For current project policy, use `PolicyAwareSafeOptionalCompressor` with exact catalog-derived raw-required locators. Use lossy compression only for long non-authoritative reports/history/documentation. Do not use it for Core law, current Work Orders, leases, authority, acceptance criteria, current project policy or security rules.

## Token telemetry

`TokenLedger` records approximate input contribution by source class. The estimator is intentionally simple and deterministic (`ceil(chars / 4)`) so it is useful for relative comparisons without binding Salamanda to one tokenizer.

Recommended per-shift categories:

- bootstrap/core;
- dispatch/current work;
- repository map;
- selected source;
- tool output;
- trajectory;
- historical/evidence;
- cached/reused context.

Measure baseline and optimized runs before claiming a percentage reduction.

## Model routing: GPT-5.6 Terra vs Sol

As of 2026-09-26, OpenAI documents GPT-5.6 Terra as a balance of capability and cost. Terra is selectable in **ChatGPT Work, Codex and the OpenAI API** for eligible plans/products. It is **not selectable in standard ChatGPT conversations**, so a standard ChatGPT Scheduled Task cannot force itself from Sol to Terra through prompt text or Salamanda configuration.

Recommended policy:

- **Terra**: routine repository navigation, summarization, deterministic-result interpretation, ordinary code changes, low/normal-risk Work/Codex/API tasks.
- **Sol**: ambiguous architecture, high-impact production changes, safety/security/auth decisions, difficult debugging, acceptance disputes, or escalation after Terra uncertainty/failure.
- **Standard Chat/Scheduled Task**: use whatever model the product surface supplies; do not spoof a model identity. Reduce usage primarily through context selection/compaction.

The `ModelRouter` class is advisory. It does not claim to switch the current ChatGPT conversation's model.

## Failure semantics

All context optimization is additive:

- packer failure -> exact raw context fallback;
- compressor failure -> raw text;
- memory miss -> canonical retrieval;
- oversized canonical/policy record -> explicit raw retrieval, never fake completeness;
- external backend unavailable -> native deterministic primitives;
- uncertainty -> escalate context/model rather than silently lower acceptance standards.

## Admission plan

1. Implement and test primitives in `salamanda`.
2. Measure context-size reduction on representative Factory tasks.
3. Add Testbed negative regressions proving canonical/evidence semantics cannot change.
4. Only then update Core bootstrap/control law through generation-coherent guarded promotion when law changes are actually required.
5. Keep the old raw path as a rollback/fallback path until production evidence supports removal (if ever).
