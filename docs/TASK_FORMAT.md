# Task contract

Tasks are Markdown files with TOML front matter stored under `.agent/tasks/*.md`.

GPT should treat a task as an immutable executable playbook.

## Identity

Required:

```toml
id = "TRAIN-20260923-001"
status = "pending"
```

Once Salamanda has registered an ID, do not edit and reuse that ID. A content-hash change under the same ID becomes `spec_conflict`.

Use a new ID for a revised instruction.

## Source commit

For the normal repository branch, no extra field is required: Salamanda automatically pins the discovery commit SHA.

This means a task queued at commit A still executes against A even if the branch advances to B before dispatch.

Use `base_branch` only when GPT intentionally wants a different branch baseline.

## Common task fields

```toml
priority = 80
timeout_minutes = 480
base_branch = "main"
result_branch = "agent/TRAIN-20260923-001"
allowed_paths = ["scripts/**", "reports/**", "output/**"]
commit_message = "agent(TRAIN-20260923-001): complete rescan"
```

Higher `priority` is scheduled before lower-priority ready work. Recovery of already-running plans still takes precedence over new ready work.

## Step mode

Preferred tasks define one or more `[[steps]]`.

```toml
[[steps]]
id = "rescan"
argv = ["python", "scripts/rescan.py", "--all", "--resume"]
cwd = "."
profile = "training"
resource_group = "cpu-heavy"
timeout_minutes = 480
idempotent = true
max_attempts = 2
retry_delay_seconds = 30
success_exit_codes = [0]
```

### `argv`

Use a string array.

Do not encode `cd`, pipes or `&&` into a shell string. Use `cwd` and multiple steps/dependencies instead.

### `cwd`

Must be a safe relative directory inside the task worktree.

### `profile`

References local machine configuration such as PATH/venv/environment/secret env file.

The task contains only the profile name.

### `resource_group`

References a configured concurrency class such as:

- `default`
- `cpu-heavy`
- `disk-heavy`
- `network`

### `idempotent`

This is a safety declaration, not a performance hint.

Set `true` only if repeating the step after an uncertain controller/process failure is safe.

If a non-idempotent running step loses all durable execution evidence, Salamanda stops with `needs_gpt`.

### `max_attempts`

Maximum step execution attempts.

Automatic retry additionally requires `idempotent = true`.

### `success_exit_codes`

Defaults to `[0]`.

A diagnostic/probe step may intentionally define multiple successful outcomes:

```toml
success_exit_codes = [0, 10]
```

## Dependencies

```toml
[[steps]]
id = "unit"
argv = ["python", "-m", "pytest", "-q"]

[[steps]]
id = "integration"
argv = ["python", "tests/integration.py"]
depends_on = ["unit"]
```

Dependencies must exist and the graph must be acyclic.

A dependent step starts only after dependencies are `succeeded` or explicitly `skipped`.

## Predeclared decision tree

For short tasks GPT can plan contingencies ahead of time.

```toml
[[steps]]
id = "probe"
argv = ["python", "probe.py"]
success_exit_codes = [0, 10]

[[steps]]
id = "normal"
argv = ["python", "normal.py"]
depends_on = ["probe"]
when = { step = "probe", exit_codes = [0] }

[[steps]]
id = "repair"
argv = ["python", "repair.py"]
depends_on = ["probe"]
when = { step = "probe", exit_codes = [10] }
```

A conditional source must also be listed in `depends_on`.

If the exit code does not match, the branch step is recorded as `skipped`.

Salamanda does not invent an unlisted recovery branch.

## Validation commands

Legacy validation commands remain available:

```toml
test_commands = ["python -m pytest -q"]
```

They are controlled by the configured prefix allowlist and shell-metacharacter restrictions.

For new designs, prefer normal deterministic execution steps plus explicit evaluators where possible.

## Evaluators

Example:

```toml
[[evaluators]]
id = "complete"
type = "json_value"
severity = "error"
path = "reports/rescan_summary.json"
key = "status"
op = "eq"
expected = "complete"

[[evaluators]]
id = "enough-items"
type = "json_value"
severity = "error"
path = "reports/rescan_summary.json"
key = "processed"
op = "gte"
expected = 95000
```

See [EVALUATION.md](EVALUATION.md).

## Failure semantics

Unexpected or unsafe conditions should converge to `needs_gpt`.

Examples:

- unknown runtime profile;
- executable missing;
- cwd invalid;
- dependency not in a terminal acceptable state;
- non-idempotent execution handle lost;
- attempts exhausted;
- changed path outside allowed scope;
- validation failure;
- evaluator failure;
- missing/corrupt local publication evidence.

Raw stdout remains local by default.

The result manifest contains a compact reason and references local artifacts instead of copying potentially sensitive logs into Git.

## Result schema

Step-mode terminal results use schema 3:

```text
.agent/results/<TASK-ID>.json
.agent/results/<TASK-ID>.summary.md
```

The result includes:

- task ID/hash;
- repository ID;
- execution backend;
- final status;
- task attempt;
- changed paths;
- per-step status/attempt/exit code;
- validation/evaluation evidence;
- compact failure reason when applicable.

## Publication semantics

Execution completion and Git publication are separate phases.

After evaluation, Salamanda stages a durable local outbox record and moves the task to `publish_pending`.

If GitHub is unavailable, it retries **publication only**.

It never reruns an already-completed step merely because a Git push failed. If delivery keeps failing, retry cadence is reduced rather than stopping result delivery.

## Large artifacts

Do not put large datasets, videos, model weights or huge logs in task files or ordinary Git history.

Store only references/checksums and keep large artifacts in suitable local/object storage.
