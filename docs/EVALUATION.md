# Deterministic evaluation engine

Salamanda treats execution and evaluation as two separate stages.

A process exiting successfully is **not** enough to mark a task successful. ChatGPT defines the evidence that must exist, Salamanda executes the task, then deterministic evaluators verify that evidence before the result branch is published as completed.

The design borrows architectural ideas, not source code, from:

- SWE-bench: reproducible harnesses and evidence-backed grading.
- Harbor / Terminal-Bench: task execution separated from an independent verifier.
- Phoenix: structured evaluation records that are easy for a higher-level reasoning system to inspect.

The evaluator implementation uses only the Python standard library.

## Task example

```md
+++
id = "TRAIN-20260922-001"
status = "pending"
timeout_minutes = 480
allowed_paths = ["reports/**", "output/**"]
test_commands = ["python -m pytest -q"]

[[evaluators]]
id = "report-status"
type = "json_value"
severity = "error"
path = "reports/rescan_summary.json"
key = "status"
op = "eq"
expected = "complete"

[[evaluators]]
id = "processed-count"
type = "json_value"
severity = "error"
path = "reports/rescan_summary.json"
key = "processed"
op = "gte"
expected = 95000

[[evaluators]]
id = "csv-size"
type = "csv_rows"
severity = "warning"
path = "output/items.csv"
min_rows = 95000
+++

# Objective

Run the already-defined rescan pipeline and produce the requested reports.
```

A real task has exactly one TOML front-matter block followed by Markdown instructions.

## Verdict model

Each evaluator produces one status:

- `PASS`: the requested evidence was verified.
- `WARN`: a warning-severity expectation was not met.
- `FAIL`: an error-severity expectation was proven false.
- `UNKNOWN`: Salamanda could not prove the expectation, for example because a required evidence file is missing or malformed.

Overall verdict:

- any error-severity `FAIL` or `UNKNOWN` -> `FAIL`;
- otherwise any warning-severity `WARN` or `UNKNOWN` -> `WARN`;
- otherwise -> `PASS`.

This means a required check that cannot be evaluated is never silently treated as success.

## Supported evaluator types

### `file_exists`

Required fields:

- `path`

### `file_size`

Required fields:

- `path`

Optional fields:

- `min_bytes`
- `max_bytes`

### `json_value`

Required fields:

- `path`
- `expected`

Optional fields:

- `key`: dotted path such as `status`, `metrics.processed`, or `$.metrics.processed`; defaults to `$`.
- `op`: `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, or `contains`; defaults to `eq`.
- `publish_actual`: defaults to `false`. Numeric, boolean and null actual values remain visible; arbitrary strings/lists/objects are redacted from Git-published evidence unless this is explicitly set to `true`.

### `regex`

Required fields:

- `path`
- `pattern`

Optional fields:

- `expect_match`: defaults to `true`.
- `max_read_bytes`: defaults to 1,000,000 bytes.

### `glob_count`

Required fields:

- `pattern`

Optional fields:

- `min_count`
- `max_count`

### `csv_rows`

Required fields:

- `path`

Optional fields:

- `header`: defaults to `true`.
- `min_rows`
- `max_rows`

### `sha256`

Required fields:

- `path`
- `expected`

## Result evidence

Successful and warning-complete attempts write:

```text
.agent/results/<TASK-ID>.json
.agent/results/<TASK-ID>.summary.md
```

Step-mode results use schema 3 and include:

- immutable task hash;
- task/repository identity;
- execution backend and status;
- changed paths;
- per-step status/attempt/exit code;
- validation commands;
- evaluator verdict and per-check evidence.

Raw worker stdout stays local by default and is referenced through local artifacts rather than copied into GitHub results.

The Markdown summary is deliberately compact so ChatGPT can inspect the important evidence without loading raw logs first.

A `WARN` verdict produces `completed_with_warnings`. A required `FAIL` or `UNKNOWN` causes the step-mode task to publish `needs_gpt`; Salamanda does not blindly rerun the whole plan.

## Security

Evaluator paths:

- must be relative;
- cannot contain `..`;
- cannot resolve outside the task worktree, including through symlinks.

Evaluators do not execute arbitrary shell commands. Task validation commands remain controlled by Salamanda's existing command-prefix allowlist.

`json_value` redacts arbitrary actual values by default because evaluator evidence is published to GitHub. Use `publish_actual = true` only when GPT intentionally needs that exact value and the field is safe to publish.

## Next evaluation layers

The following fit the same interface but are intentionally not part of v0.2 yet:

- JUnit/pytest XML parsing;
- baseline/golden-dataset comparison;
- performance-regression comparison;
- changed-file mutation testing for high-risk tasks;
- durable heartbeat/checkpoint records for very long jobs.

Those should be added as deterministic verifier plugins rather than giving the executor permission to invent its own completion criteria.
