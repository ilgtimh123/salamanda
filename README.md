# Salamanda

Salamanda is a lightweight, self-hosted **Git-driven execution manager** for GPT-authored tasks.

The intended responsibility split is strict:

```text
GPT / ChatGPT
  = reasoning, research, diagnosis, planning, acceptance criteria

GitHub
  = durable task/result transport

Salamanda
  = parse, compile, execute, supervise, evaluate, publish

systemd --user
  = durable process supervisor for long-running Linux jobs
```

Salamanda does **not** need a local coding LLM for its preferred execution path. Legacy agent-mode tasks remain supported only for migration compatibility.

## Preferred execution model

GPT writes a task file under `.agent/tasks/` with exact deterministic steps:

```toml
[[steps]]
id = "rescan"
argv = ["python", "scripts/rescan.py", "--all", "--resume"]
cwd = "."
profile = "training"
resource_group = "cpu-heavy"
idempotent = true
max_attempts = 2
retry_delay_seconds = 30
success_exit_codes = [0]
```

Salamanda then:

1. parses and validates the immutable task;
2. stores a local immutable task snapshot;
3. atomically claims the task in SQLite;
4. preflights cwd/profile/executable;
5. executes the exact argv without shell interpolation;
6. tracks each step and attempt durably;
7. enforces dependencies, resource groups and retry policy;
8. validates changed paths after every successful step;
9. runs deterministic evaluators;
10. stages the final result in a local durable outbox;
11. publishes the compact result to GitHub;
12. retries only publication if GitHub is temporarily unavailable.

## Why systemd user services

On Linux production deployments, `execution.backend = "systemd-user"` makes each step a transient user service.

That means the long-running job belongs to the user service manager, not to the Salamanda controller process. Restarting or killing the controller does not make the controller process the lifetime owner of the job. Salamanda can later reattach by the persisted unit name and local runner-result artifact.

The installer enables user lingering so the user manager starts at boot and survives logout.

## Quick start

Requirements:

- Linux
- Python 3.11+
- Git
- systemd for the recommended production backend
- Git credentials for the repositories

```bash
git clone https://github.com/nguyen1234asdasd/salamanda.git
cd salamanda
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
cp config.example.toml config.toml
```

For local development/tests use:

```toml
[execution]
backend = "direct"
```

For production on the Ubuntu server:

```toml
[execution]
backend = "systemd-user"
```

Persistent install:

```bash
bash scripts/install_systemd.sh
systemctl --user status salamanda --no-pager
journalctl --user -u salamanda -n 200 --no-pager
```

The installer creates a user service and enables linger.

## Runtime profiles

Tasks reference a profile name rather than embedding machine-specific paths or secrets.

```toml
[profiles.training]
path_prepend = ["/srv/training/.venv/bin"]
environment = { PYTHONUNBUFFERED = "1" }
env_file = "~/.config/salamanda/secrets/training.env"
```

A task then uses:

```toml
profile = "training"
```

Secrets remain local. They are never required in Git task files.

## Dependencies and decision trees

Steps form a validated DAG:

```toml
[[steps]]
id = "probe"
argv = ["python", "probe.py"]
success_exit_codes = [0, 10]

[[steps]]
id = "normal-path"
argv = ["python", "normal.py"]
depends_on = ["probe"]
when = { step = "probe", exit_codes = [0] }

[[steps]]
id = "repair-path"
argv = ["python", "repair.py"]
depends_on = ["probe"]
when = { step = "probe", exit_codes = [10] }
```

Salamanda does not invent branches. GPT declares them in advance. A conditional step whose condition does not match is recorded as `skipped`.

## Long-job recovery

For each step attempt Salamanda keeps local artifacts such as:

```text
artifacts/<repo>/<task>/<step>/attempt-N/
├── plan.json
├── status
├── rc
├── result.json
├── runner-result.json
└── stdout.log
```

For systemd-user execution, `runner-result.json` is written atomically by the step wrapper so a new controller can recover a completed step even if the transient unit disappears before SQLite is updated.

## Resource groups

The controller can limit different classes of work independently:

```toml
[execution.resource_groups]
default = 2
cpu-heavy = 1
disk-heavy = 1
network = 3
```

A recovered running step reserves its old resource slot. If its execution handle is lost and a retry is permitted, Salamanda releases the abandoned reservation before starting the next attempt.

## Source commit pinning

When a task uses the repository's normal configured branch, Salamanda records the exact Git commit SHA where the task was first discovered and creates the result worktree from that SHA. Queue delays therefore do not silently move a task from commit A to a later commit B.

An explicitly configured `base_branch` is treated as an intentional override and keeps branch-based behavior.

## Task identity

A task ID is immutable.

The tuple:

```text
(repo_id, task_id, task_hash)
```

is the durable identity.

If a Git task file reuses the same task ID with different content, Salamanda marks a specification conflict instead of silently rerunning it. Create a new task ID for a revised instruction.

## Evaluation

Process exit code alone is not proof of completion.

Task-defined evaluators produce:

- `PASS`
- `WARN`
- `FAIL`
- `UNKNOWN`

Required `FAIL` or `UNKNOWN` checks block completion.

Supported deterministic checks currently include JSON values, file existence/size, CSV row count, glob count, regex and SHA-256. See [`docs/EVALUATION.md`](docs/EVALUATION.md).

## Result publication

Terminal results are written to:

```text
.agent/results/<TASK-ID>.json
.agent/results/<TASK-ID>.summary.md
```

Salamanda first stores a durable local outbox entry and marks the task `publish_pending`.

If GitHub push fails:

- task commands are **not rerun**;
- only result publication is retried;
- retry count is persisted;
- after the normal fast-retry budget, publication degrades to a low-frequency retry loop while the local outbox is retained.

This prevents "work completed locally but GPT never sees the result" from being confused with execution failure.

## Safety boundaries

- Exact argv arrays are preferred over shell strings.
- Step cwd must stay inside the worktree.
- Task result branches and IDs are validated.
- Step output paths are checked after each successful step.
- Out-of-scope changes are not published as working changes.
- Runtime secrets stay in local profile env files.
- Raw stdout is local by default; compact GitHub result summaries avoid leaking log contents.
- Only one controller may own a workspace at a time.

This is orchestration and process isolation, not a complete hostile-code sandbox. Run Salamanda as an unprivileged user.

## Legacy mode

Tasks without `[[steps]]` still use the old configured agent command. This path exists for compatibility only.

The preferred architecture is:

```text
GPT-authored playbook
        ↓
deterministic Salamanda state machine
        ↓
systemd-user process supervision
        ↓
evaluation
        ↓
GitHub result
        ↓
GPT reasoning
```

## Tests

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

CI also exercises a real transient systemd user service on the self-hosted runner when the user service manager is available.
## Long-job health supervision

A long-running step can declare a JSON heartbeat/progress file:

```toml
[[steps]]
id = "rescan"
argv = ["python", "scripts/rescan.py", "--all", "--resume"]
idempotent = true
max_attempts = 2

health = {
  path = ".agent/local/health.json",
  stale_after_seconds = 1800,
  startup_grace_seconds = 120,
  poll_seconds = 5,
  progress_key = "processed",
  total_key = "total",
  phase_key = "phase",
  progress_stale_after_seconds = 3600,
  status_publish_seconds = 300
}
```

Salamanda treats heartbeat freshness and progress movement as separate signals:

- fresh heartbeat + moving progress → `HEALTHY`;
- a numeric progress counter moving backwards → `UNKNOWN` (`REGRESSED`);
- missing heartbeat during startup grace → `STARTING`;
- stale/missing heartbeat after the configured limit → `STALLED`;
- fresh heartbeat but unchanged progress beyond its separate limit → `STALLED`;
- unreadable health JSON with a fresh file → `UNKNOWN`.

`STALLED` is observational by default. Salamanda does **not** kill or restart the process merely because health is stale. GPT remains responsible for deciding recovery policy.

Health state is persisted in SQLite and in the local attempt `health.json`. When configured, live snapshots are also published to a dedicated `status/<TASK-ID>` Git branch, so GPT can inspect progress while the result branch is still running.


## Web dashboard

Salamanda v0.5 includes a separate single-user control dashboard:

```bash
pip install -e '.[dashboard]'
salamanda --config config.toml web
```

It defaults to `http://127.0.0.1:8765` and provides overview, queue/task inspection, health/progress, logs/artifacts, Attention, server/resource metrics, SSE live updates, `/api/gpt/summary`, and narrow safe controls. See [`docs/DASHBOARD.md`](docs/DASHBOARD.md).
