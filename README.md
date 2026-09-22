# Salamanda

Salamanda is a lightweight self-hosted deterministic Git task orchestrator.

The intended control model is:

~~~text
GPT / ChatGPT = reasoning and planning
        |
        | writes an exact task/playbook
        v
      GitHub = durable mailbox
        |
        v
   Salamanda = executor/supervisor/verifier
        |
        v
 systemd user services = durable Linux processes
        |
        v
      GitHub result/evidence
        |
        v
GPT reasons about the next task
~~~

Salamanda is deliberately not the high-level brain. In preferred step mode, GPT supplies exact argv, dependencies, accepted outcomes, retry rules, resource group, runtime profile and acceptance evidence. Salamanda follows that contract and stops with NEEDS_GPT when the contract does not cover what happened.

The older local coding-agent path remains only for migration compatibility.

## Core properties

- Persistent clones and isolated Git worktrees.
- Immutable task identity: one task ID maps to one task hash forever.
- Atomic task claim before worker dispatch.
- One controller process per workspace.
- Deterministic step DAG with declared order and dependencies.
- Conditional branches based on explicit prior-step exit codes.
- Exact argv arrays; step mode does not require shell command strings.
- Runtime profiles for PATH/venv/environment and local secret env files.
- Named resource groups with restart-safe reservations.
- systemd --user production backend for detached long-running processes.
- Durable per-step completion marker on disk.
- Safe recovery after controller restart; no blind replay of non-idempotent work.
- Evidence-first evaluation with PASS/WARN/FAIL/UNKNOWN.
- Durable local result outbox before Git push.
- publish_pending retries Git publication without rerunning completed commands.
- Raw stdout/stderr stays local; GitHub receives structured evidence by default.
- Out-of-scope Git changes are rejected immediately after the offending step.

## Quick start

Requirements: Linux, Python 3.11+, Git, and repository credentials.

~~~bash
git clone https://github.com/nguyen1234asdasd/salamanda.git
cd salamanda
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
cp config.example.toml config.toml
~~~

For production on Ubuntu:

~~~bash
bash scripts/install_systemd.sh
systemctl --user status salamanda --no-pager
journalctl --user -u salamanda -n 200 --no-pager
~~~

The installer enables user lingering and installs Salamanda as a user service. Step jobs are sibling transient user services, so restarting the Salamanda controller does not intentionally kill an in-flight step.

## Preferred task format

A GPT-authored task lives under .agent/tasks/*.md.

~~~toml
+++
id = "TELEHUB-20260923-001"
status = "pending"
priority = 80
result_branch = "agent/TELEHUB-20260923-001"
allowed_paths = ["app/**", "tests/**", "reports/**"]

[[steps]]
id = "probe"
argv = ["python", "tools/probe.py"]
profile = "telehub"
resource_group = "network"
idempotent = true
max_attempts = 2
retry_delay_seconds = 10
success_exit_codes = [0, 10]

[[steps]]
id = "normal-path"
argv = ["python", "tools/normal.py"]
depends_on = ["probe"]
when = { step = "probe", exit_codes = [0] }
profile = "telehub"
idempotent = true

[[steps]]
id = "repair-path"
argv = ["python", "tools/repair.py"]
depends_on = ["probe"]
when = { step = "probe", exit_codes = [10] }
profile = "telehub"
idempotent = true

[[evaluators]]
id = "report-complete"
type = "json_value"
severity = "error"
path = "reports/result.json"
key = "status"
op = "eq"
expected = "complete"
+++
~~~

The branch tree is authored by GPT. Salamanda only evaluates declared machine-readable conditions.

See docs/TASK_FORMAT.md and docs/EVALUATION.md.

## Runtime profiles and secrets

Runtime profiles are local machine knowledge:

~~~toml
[profiles.telehub]
path_prepend = ["/srv/telehub/.venv/bin"]
environment = { PYTHONUNBUFFERED = "1" }
env_file = "~/.config/salamanda/secrets/telehub.env"
~~~

Task files reference only profile = "telehub". Secret values never need to enter Git.

## Resource groups

~~~toml
[execution.resource_groups]
default = 2
cpu-heavy = 1
disk-heavy = 1
network = 3
~~~

A running step owns a stable resource reservation keyed by repo/task/step/attempt. On controller restart, reservations are rebuilt from durable state before normal work resumes.

## Long jobs and recovery

Production step mode uses transient systemd --user services. Salamanda records task and step state in SQLite, an immutable local copy of the task specification, per-attempt artifacts, a durable runner-result.json written before normal process exit, and systemd unit identity for a still-running attempt.

If the controller restarts:

- completed marker exists -> recover completion;
- systemd unit still exists -> reattach and monitor;
- execution handle is lost and step is idempotent with retries left -> retry is allowed;
- execution handle is lost and safe replay is not declared -> NEEDS_GPT.

There is no blind replay of a non-idempotent step.

## Publication durability

Execution and Git publication are separate phases:

~~~text
RUNNING
  -> validation/evaluation
  -> local outbox staged
  -> PUBLISH_PENDING
  -> Git commit/push
  -> COMPLETED | NEEDS_GPT
~~~

If GitHub/network publication fails, Salamanda retries publication from the outbox. It does not rerun already-finished steps just because a push failed.

## Evidence and logs

Terminal results are published as:

~~~text
.agent/results/<TASK-ID>.json
.agent/results/<TASK-ID>.summary.md
~~~

Step-mode results use schema 3 and include structured step/evaluator evidence. Raw command output is retained under local artifacts rather than copied into GitHub, reducing accidental secret leakage.

## Polling

Repository polling is deterministic and does not invoke an LLM. With five repos and poll_seconds = 300, automatic staggering spreads scans across the five-minute window.

## Legacy mode

Tasks without [[steps]] still enter the older configured [agent].command path. This exists for compatibility while projects migrate. It is not the target architecture.

## Tests

~~~bash
PYTHONPATH=src python -m unittest discover -s tests -v
~~~

The self-hosted CI suite includes real Git lifecycle tests, deterministic branching, failure publication and scope rejection, durable task/outbox tests, and a real transient systemd --user step when the user manager is available.
