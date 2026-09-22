# Architecture

## Core principle

Salamanda is not the reasoning brain.

GPT decides **what should be done**, **why**, **what outcomes are acceptable**, and **what contingencies are allowed**. Salamanda implements the machine-level control plane that executes those decisions exactly.

```text
GPT
 │
 │ TASK / PLAYBOOK
 ▼
GitHub
 │
 ▼
Task parser
 │
 ▼
Immutable task snapshot
 │
 ▼
SQLite task/step state
 │
 ▼
Scheduler / resource manager
 │
 ▼
systemd-user executor
 │
 ▼
local attempt artifacts
 │
 ▼
Evaluation engine
 │
 ▼
durable result outbox
 │
 ▼
Git result branch
 │
 ▼
GPT
```

## Task lifecycle

Typical task states:

```text
pending
  ↓
running
  ↓
publish_pending
  ↓
completed
```

Terminal exceptional states include:

```text
needs_gpt
spec_conflict
failed (legacy paths)
```

Step states include:

```text
pending
running
succeeded
failed
skipped
needs_gpt
```

## Atomic claim

Before a worker enters the thread pool, the controller atomically changes a ready task to `running` in SQLite.

This prevents a worker-construction exception from leaving a task `pending` and redispatching it in an infinite loop.

A workspace-level file lock also prevents two controller processes from managing the same SQLite/worktree set simultaneously.

## Immutable task specification

When a task is discovered, Salamanda stores an immutable local copy under the workspace task store.

This serves two purposes:

1. recovery does not depend on the Git task file still existing after restart;
2. the controller can verify the task hash before resuming a long-running plan.

Reusing a task ID with a different hash creates `spec_conflict`.

## Source snapshot pinning

A deterministic task needs both an immutable task specification and an immutable code baseline.

For the normal configured repository branch, discovery stores the current commit SHA in SQLite. Step-mode execution creates a new task worktree from that pinned SHA, not from whatever `main` happens to contain when the queue later reaches the task.

This prevents queue delay from changing the code being operated on.

An explicit task `base_branch` remains an intentional branch-based override.

## Step compiler contract

Each step is declarative data:

- `id`
- `argv[]`
- `cwd`
- `depends_on[]`
- `profile`
- `resource_group`
- `timeout_minutes`
- `idempotent`
- `max_attempts`
- `retry_delay_seconds`
- `success_exit_codes[]`
- optional predeclared exit-code condition

The parser validates dependency existence and cycles before execution.

## Execution backend

### Direct

The direct backend is intended for tests and development.

It launches the exact argv with `subprocess.Popen(..., start_new_session=True)`. It cannot reattach after controller death.

If the controller loses a running direct-backend process handle, Salamanda refuses automatic retry even when the step was declared idempotent, because the orphaned process may still be alive. The production `systemd-user` backend is required for safe long-job reattachment.

### systemd-user

The production backend creates a transient user service for each attempt.

Task argv is not passed through a shell. Salamanda writes a local JSON execution spec and launches a fixed local step wrapper through systemd.

The wrapper:

1. validates worktree/cwd;
2. builds the local runtime environment;
3. starts the exact argv;
4. waits for the command;
5. atomically writes `runner-result.json`.

The unit name is deterministic from repo/task/step/attempt.

The controller stores that name in SQLite before monitoring the process.

## Controller death

A transient systemd-user service is managed by the user's service manager rather than being owned by the Salamanda process.

After controller restart:

1. local task snapshot restores the exact plan;
2. SQLite identifies `running` steps;
3. resource slots are reconstructed;
4. the new controller queries the persisted unit handle;
5. if the unit still exists, it reattaches;
6. if the unit disappeared but `runner-result.json` exists, the durable result is consumed;
7. if both are gone, retry occurs only when the step is declared idempotent and attempts remain;
8. otherwise the task becomes `needs_gpt`.

Recovered reservations are released before an abandoned attempt is retried, preventing resource-group deadlock.

## Host reboot

If the whole host reboots, the old transient job usually no longer exists.

The recovery rule remains evidence-based:

- durable runner result exists → consume it;
- no result + idempotent step + attempts remain → retry;
- no result + unsafe/non-idempotent step → `needs_gpt`.

The installer enables systemd user lingering so the user manager itself starts at boot and survives logout.

## Resource scheduling

Global `max_parallel_tasks` limits controller workers.

Resource groups add independent limits:

```text
cpu-heavy = 1
disk-heavy = 1
network = 3
```

This is intentionally simpler than deploying a separate workflow platform on a single server.

## Scope validation

After every successful step, Salamanda immediately inspects changed Git paths.

If a step modified files outside `allowed_paths`:

1. the step becomes `needs_gpt`;
2. the working changes are not published as task output;
3. a compact failure result is published instead.

This catches the violating step immediately rather than after later steps obscure causality.

## Validation and evaluation

After all execution steps:

1. Git diff sanity check;
2. allowlisted task validation commands;
3. deterministic evaluator suite;
4. verdict generation.

Exit code 0 is not sufficient if required evidence is missing or invalid.

## Durable publication outbox

Local execution state and a remote Git push cannot be committed atomically.

Salamanda therefore uses an outbox:

```text
execution/evaluation complete
        ↓
stage local publication
        ↓
SQLite = publish_pending
        ↓
git commit/push
        ↓
SQLite terminal state
```

A Git failure retries only publication.

The outbox has a persistent publish-attempt counter. After the normal retry budget, delivery continues at a slower cadence rather than converting an undelivered result into an invisible terminal state.

## Logs and evidence

Large/raw logs remain local.

GitHub receives compact structured results and summaries. This lowers GPT context cost and reduces the chance of publishing runtime secrets.

## Legacy agent mode

The old coding-agent/Ollama path is retained only for migration. It is not part of the preferred architecture.

No new orchestration feature should depend on a local LLM.
## Long-job health model

Process liveness is not treated as proof of forward progress. Salamanda therefore tracks three independent concepts for a health-enabled step:

1. execution state (`pending/running/succeeded/...`);
2. heartbeat freshness (`MISSING/FRESH/STALE`);
3. progress movement (`NOT_CONFIGURED/UNKNOWN/OBSERVED/ADVANCING/UNCHANGED`).

The derived health state is `STARTING`, `HEALTHY`, `STALLED`, or `UNKNOWN`. A monotonic numeric progress counter moving backwards is `REGRESSED` and produces `UNKNOWN`, never `ADVANCING`.

The monitor runs beside the blocking executor and stores each snapshot in SQLite plus the attempt artifact directory. After controller restart, a reattached systemd job receives a new monitor which starts from the persisted snapshot, so the last progress-change timestamp is not lost.

A stale health observation does not terminate the job. Automatic termination would turn a monitoring heuristic into a reasoning policy, which belongs in the GPT-authored task contract rather than the executor.

### Live Git status

Health-enabled tasks publish a compact sanitized snapshot on `status/<TASK-ID>` under `.agent/status/<TASK-ID>.json`. The status publisher uses a separate clone from execution worktrees, preventing a periodic status commit from racing files modified by the running task.

A health-state transition is published immediately; otherwise updates follow `status_publish_seconds`. Publication failure never stops the underlying job and is recorded locally for retry on the next health observation.
