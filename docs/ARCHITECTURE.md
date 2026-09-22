# Architecture

## Design target

One always-on Linux controller manages several repositories without keeping an LLM loaded for idle polling. Git operations, locking, scheduling, validation, retries, and push are deterministic; the LLM/coding agent is invoked only after a runnable task is discovered.

## Data plane

```text
GitHub repositories
  A   B   C   D   E
  |   |   |   |   |
  +---+---+---+---+
          |
   staggered git fetch
          |
    Salamanda controller
      |          |
   SQLite      queue
      |          |
      +---- dispatcher ----+
                           |
                    max N task workers
                           |
                    isolated git worktree
                           |
                    coding-agent command
                           |
                    scope validation
                           |
                    test commands
                           |
                    commit + push
```

## Why persistent clones

Each configured repository is cloned once into `workspace_root/repos/<repo-id>`. A scan performs an incremental `git fetch`, resets only the dedicated polling clone to `origin/<base>`, and scans task files. Task edits happen in separate worktrees under `workspace_root/runs/`, so polling never destroys agent work.

Git supports filtered fetch/partial-clone behavior such as `--filter=blob:none`; Salamanda uses it for initial clones to reduce unnecessary blob transfer while still allowing Git to hydrate required content on demand.

## Five repos every five minutes

With `poll_seconds=300`, `stagger_seconds=0`, and five enabled repos, Salamanda computes an initial ~60-second offset:

```text
00:00 A
00:01 B
00:02 C
00:03 D
00:04 E
00:05 A
...
```

Each repo is still checked every five minutes, but network and disk bursts are spread out. The polling layer does not call an LLM.

## Execution lifecycle

1. Fetch base branch.
2. Parse `.agent/tasks/*.md`.
3. Upsert task state in SQLite (`pending/retry/running/completed/failed`).
4. Allocate at most one active worker per repo and at most `max_parallel_tasks` globally.
5. Create/reuse an isolated task worktree on `result_branch`.
6. Send the task to the configured agent command on stdin.
7. Reject changes outside `allowed_paths`.
8. Run `git diff --check` and task validation commands.
9. Write result manifest.
10. Commit and push immediately. Polling is not involved in completion detection because the worker owns the subprocess lifecycle.

If the daemon restarts while a task is marked `running`, startup recovery moves it back to `retry` so the task cannot remain stuck forever.

## Retry model

Failures are retried using configurable backoff, e.g. 5, 10, 15, 20, 30 minutes. The previous failure is injected into the next prompt. When safe, the failed attempt is checkpointed on the task branch so the next attempt can continue from concrete work instead of starting from zero.

## Security boundary

The allowlist validates Git changes, but it is **not an OS sandbox**. A malicious or misconfigured agent process could still read host files available to its Linux user. Production deployment should use a dedicated unprivileged service account and, for stronger isolation, a container/bubblewrap/VM wrapper in `agent.command`. Never run the agent as root or grant passwordless sudo.

## Architecture references

This implementation was independently designed after reviewing patterns from:

- `mad-core/mad-edge`: durable sessions, scheduling, cross-repo handoff, auto-sync/PR concepts.
- `OpenHands/automation`: separation of scheduling/dispatch from agent execution, run history, watchdog concepts.
- `RooCodeInc/Roomote`: isolated repo workspaces, parallel agents, auditability and PR-oriented completion.
- GitHub webhook documentation: event-driven notifications as an optional future accelerator over polling.

No source code from those projects is copied into Salamanda.
