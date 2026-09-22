# Task contract

Tasks are Markdown files with TOML front matter. Put them in `.agent/tasks/*.md` on the configured base branch.

## Required fields

- `id`: globally stable within that repository. Never recycle a completed ID.
- `status`: `pending`, `queued`, or `ready` for runnable work.
- `allowed_paths`: glob allowlist. Salamanda rejects edits outside this set.

## Strongly recommended fields

- `timeout_minutes`: hard timeout for the worker process.
- `base_branch`: branch used to create the worktree.
- `result_branch`: defaults to `agent/<id>`.
- `test_commands`: validation commands. By default Salamanda accepts only configured test command prefixes and rejects shell metacharacters.
- `commit_message`: final commit message.
- `[[evaluators]]`: deterministic evidence checks that decide whether the requested result was actually produced.

The Markdown body is the implementation/execution instruction. ChatGPT should include objective, exact constraints, required outputs, acceptance criteria, and any allowed contingency logic.

## Evaluator tables

Each evaluator requires:

- `id`: unique within the task.
- `type`: verifier type.
- `severity`: optional, `error` by default; use `warning` for non-blocking quality signals.

Example:

```toml
[[evaluators]]
id = "report-complete"
type = "json_value"
severity = "error"
path = "reports/result.json"
key = "status"
op = "eq"
expected = "complete"

[[evaluators]]
id = "enough-rows"
type = "csv_rows"
severity = "warning"
path = "reports/items.csv"
min_rows = 1000
```

See [EVALUATION.md](EVALUATION.md) for supported verifier types and exact verdict semantics.

## Result contract

The worker writes:

```text
.agent/results/<TASK-ID>.json
.agent/results/<TASK-ID>.summary.md
```

Result schema 2 contains task/repo IDs, immutable task hash, status, attempt number, timestamps, changed paths, validation commands, evaluator verdict/evidence, and a bounded tail of worker output.

Important rule: process exit code 0 is not sufficient evidence of completion when task evaluators are defined. Any error-severity evaluator returning `FAIL` **or `UNKNOWN` makes the attempt fail**.

A warning-only issue may produce `completed_with_warnings`.

Failed attempts are checkpointed when safe, retried with controller backoff, and expose the prior error to the next attempt.

## Large artifacts

Task files are capped at 512 KiB. Do not put datasets, model weights, videos, archives, or multi-gigabyte outputs directly in task Markdown or normal Git history. Store large artifacts in an appropriate artifact/object store or Git LFS when its limits fit, then put only the immutable reference/checksum in the task/result manifest.
