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
profile = "cpu-any"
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

References trusted runtime configuration. The task contains only the profile name; physical node addresses, secrets and hardware inventory stay in Salamanda configuration.

A profile may be local-only or may declare multi-node placement requirements. Typical production profiles are:

- `default`: existing local Linux execution;
- `cpu-any`: CPU work may run on any compatible online node, normally preferring the server;
- `gpu-win`: CUDA work requiring the Windows RTX node;
- `gpu-win-heavy`: larger VRAM/RAM requirement;
- `browser-win`: Windows desktop/browser capability.

Example GPU step:

```toml
[[steps]]
id = "vision"
argv = ["python", "scripts/infer.py"]
profile = "gpu-win-heavy"
resource_group = "gpu-heavy"
idempotent = true
max_attempts = 2
```

GPT should describe **what the step needs** by choosing a profile, not hard-code an IP address or manually decide which machine is currently free. Salamanda probes node health/capacity and performs placement.

See [MULTINODE.md](MULTINODE.md).

### `resource_group`

References a configured logical concurrency class such as:

- `default`
- `cpu-heavy`
- `disk-heavy`
- `network`
- `gpu-heavy`
- `browser`

`resource_group` and node placement solve different problems. The group limits concurrency by workload class; the node scheduler independently checks CPU/RAM/VRAM/GPU-slot/capability admission on the selected physical machine.

### `idempotent`

This is a safety declaration, not a performance hint.

Set `true` only if repeating the step after an uncertain controller/process failure is safe.

If a non-idempotent running step loses all durable execution evidence, Salamanda stops with `needs_gpt`.

### `max_attempts`

Maximum step execution attempts.

Automatic retry additionally requires `idempotent = true`.

Waiting for a compatible node does **not** consume a step attempt. A powered-off GPU PC or temporarily insufficient VRAM is `WAITING_RESOURCE`, not an execution failure.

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

## Failure and scheduling semantics

Unexpected or unsafe execution conditions should converge to `needs_gpt`. Temporary resource absence should not.

`WAITING_RESOURCE` examples:

- required Windows/GPU node is offline before dispatch;
- current free RAM is below the profile requirement;
- current free VRAM/GPU slots are below the requirement;
- strict data-locality node is temporarily unavailable.

These conditions defer the running plan and leave the step attempt count unchanged.

`needs_gpt` examples:

- unknown runtime profile;
- executable missing on the selected node after execution starts;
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

## Large artifacts and data locality

Do not put large datasets, videos, model weights or huge logs in task files, ordinary Git history, or the multi-node worktree transfer.

Store only references/checksums and keep large artifacts in suitable node-local/object storage. For multi-GB video/model work, use a profile whose `locality_nodes` points at the machine already holding the data. `strict_locality = true` prevents the scheduler from choosing another compatible host, and `sync_back = false` prevents large output from being copied back through the controller.

The remote worktree bundle and changed-file synchronization are intentionally size-bounded and fail closed when exceeded.

## Long-job health

A step may declare `health` as an inline TOML table. `type` currently defaults to and only supports `json_file`.

Required fields:

- `path`: safe relative path inside the worktree;
- `stale_after_seconds`: heartbeat/file-mtime age after which health becomes `STALLED`.

Optional fields:

- `startup_grace_seconds`: time allowed for the file to appear;
- `poll_seconds`: local sampling interval (0.5–300 seconds);
- `progress_key`: dotted JSON path for a numeric progress counter;
- `total_key`: dotted JSON path for a numeric total;
- `phase_key`: dotted JSON path for an intentionally public phase label;
- `progress_stale_after_seconds`: separate limit for unchanged progress while heartbeat remains fresh;
- `status_publish_seconds`: Git status publication interval, 30–3600 seconds, default 300.

Example health JSON:

```json
{
  "processed": 58213,
  "total": 100000,
  "phase": "classify"
}
```

Salamanda uses the file modification time as the heartbeat timestamp. The recommended location is `.agent/local/...`; this namespace is excluded from result diffs/commits so health/control-plane files do not become deliverables. It publishes only selected numeric progress/total values and the explicitly configured phase label, not the complete JSON file.

`STALLED` means "the declared health evidence is stale". It does not authorize Salamanda to kill, restart, or invent a recovery command.
