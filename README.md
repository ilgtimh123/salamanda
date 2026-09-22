# Salamanda

Salamanda is a lightweight, self-hosted **multi-repository coding-agent orchestrator**. It watches several Git repositories, discovers task files committed by ChatGPT or a human, runs a configured coding agent in an isolated Git worktree, validates the result, and pushes a task branch back to GitHub.

The controller is intentionally deterministic when idle: **Git polling does not invoke an LLM**. The LLM/coding-agent process starts only after a runnable task appears.

## What it solves

- One Ubuntu server can monitor **five or more repositories** from a single process.
- Each repository is cloned once; later checks use incremental `git fetch` rather than recloning.
- Five repos on a five-minute interval are automatically staggered to roughly one scan per minute.
- Each repo can have its own ChatGPT conversation without using the chat transcript as the system of record.
- A task is durable in Git under `.agent/tasks/`.
- A worker runs separately from ChatGPT, so ChatGPT does not need to stay open or wait.
- The result is validated, committed, and pushed immediately to `agent/<TASK-ID>`.
- Failures are retried with configurable backoff and recorded in SQLite/result manifests.
- A daemon restart recovers tasks that were interrupted while marked `running`.

## Execution model

```text
ChatGPT / human
    |
    | commit TASK.md
    v
GitHub repo A ----+
GitHub repo B ----+
GitHub repo C ----+--> Salamanda controller --> queue --> worker --> agent command
GitHub repo D ----+          |                              |
GitHub repo E ----+          |                              v
                              +---------------------- test / scope check
                                                             |
                                                             v
                                                    commit + push branch
```

## Quick start

Requirements: Linux, Python 3.11+, Git, repository credentials, Ollama for the built-in local worker (or another coding-agent CLI).

```bash
git clone https://github.com/nguyen1234asdasd/salamanda.git
cd salamanda
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
cp config.example.toml config.toml
```

The example config uses the built-in Ollama worker (`python3 -m salamanda.local_agent`), defaulting to `qwen3:8b` at `http://127.0.0.1:11434`. Override with `SALAMANDA_OLLAMA_MODEL` / `SALAMANDA_OLLAMA_URL`, or replace `[agent].command` with Codex/OpenCode/Aider/another coding-agent CLI.

The built-in local worker is deliberately restricted to repository file operations (`list/read/write/replace/finish`). It has no Git or shell tool. Salamanda itself owns fetch, worktrees, validation, commit and push.

Dry check:

```bash
salamanda --config config.toml scan
salamanda --config config.toml status
```

Continuous mode:

```bash
salamanda --config config.toml run
```

One-shot mode for debugging:

```bash
salamanda --config config.toml once
```

Private repositories require Git credentials for the daemon user; see [`docs/AUTH.md`](docs/AUTH.md). Keep credentials outside the repo/task files.

Persistent systemd install:

```bash
bash scripts/install_systemd.sh
# review config.toml first
sudo systemctl restart salamanda
sudo systemctl status salamanda --no-pager
```

## Task file

Commit a file such as `.agent/tasks/TELEHUB-20260922-001.md` to the repository's base branch:

```md
+++
id = "TELEHUB-20260922-001"
status = "pending"
timeout_minutes = 45
result_branch = "agent/TELEHUB-20260922-001"
allowed_paths = ["app/**", "tests/**"]
test_commands = ["python -m pytest -q"]
commit_message = "agent(TELEHUB-20260922-001): finish metadata fallback"
+++

# Objective
Implement the metadata fallback completely.

# Acceptance criteria
- Existing API remains compatible.
- Tests pass.
- Do not change files outside the allowlist.
```

After discovery, Salamanda creates/reuses the task worktree and branch, invokes the agent, validates changed paths, runs tests, writes `.agent/results/TELEHUB-20260922-001.json`, commits, and pushes the branch immediately.

## Deterministic evaluation\n\nSalamanda can now verify task-defined evidence after execution instead of equating a successful process exit with a successful task. Task front matter may include `[[evaluators]]` for JSON values, files, file sizes, CSV row counts, regex evidence, glob counts, and SHA-256 checks.\n\nRequired evidence that cannot be verified is `UNKNOWN` and blocks completion; warning-only checks can produce `completed_with_warnings`. Results are written both as schema-2 JSON and a compact Markdown summary for GPT review. See [`docs/EVALUATION.md`](docs/EVALUATION.md).\n\n## Five-chat rule

See [`docs/CHATGPT_5_REPO_RULE.md`](docs/CHATGPT_5_REPO_RULE.md). The core rule is **one chat = one repo slot; Git = durable state**. When a chat becomes too long, write a repo handoff and continue in a fresh chat instead of relying on old conversation context.

The example mapping is:

```text
Chat A -> telehub
Chat B -> AI-comment
Chat C -> training
Chat D -> aff
Chat E -> AI-dance
```

## Polling strategy

For 5 repos with `poll_seconds = 300` and automatic staggering:

```text
minute 0 -> repo A
minute 1 -> repo B
minute 2 -> repo C
minute 3 -> repo D
minute 4 -> repo E
minute 5 -> repo A again
```

A scan performs an incremental fetch and task-directory check. It does **not** load an LLM. When a task starts, worker completion is detected from the local process itself; a successful result is pushed immediately rather than waiting for the next five-minute scan.

For lower latency later, GitHub webhooks can wake the same dispatcher immediately while the five-minute poll remains a watchdog/fallback.

## Concurrency

`max_parallel_tasks = 2` means the controller may work on two repositories concurrently while still monitoring all five. Salamanda permits only one active task per repo by default, preventing two agents from racing inside the same repository.

When using a RAM-heavy local model, reduce this to `1` if you want to serialize LLM work; repository polling remains independent and continues covering all configured repos.

## Reliability

- SQLite persists repo/task state.
- Changed task specs can requeue a completed/failed task intentionally.
- Failed attempts use configurable backoff.
- Safe failed attempts are checkpointed to their task branch.
- On controller restart, stale `running` tasks are recovered to `retry`.
- A result is pushed as soon as its worker finishes; polling only discovers new work.

## Safety

Salamanda rejects Git changes outside each task's `allowed_paths` and does not give the built-in local agent Git/shell tools. However, path validation is not a full OS sandbox. Run Salamanda under a dedicated unprivileged Linux account; for stronger isolation put an external agent command inside a container, bubblewrap, or VM. Do not grant the service passwordless sudo.

Task-supplied validation commands are prefix-allowlisted and shell metacharacters are rejected by default. Secrets belong in the server environment/credential manager, never in task files.

## Large files

A task instruction file must remain small (Salamanda caps it at 512 KiB). If by "10G file" you literally mean a 10 GB file, do not put that object in normal Git history. Put only its reference/checksum in the task and store the large artifact in an appropriate artifact/object store or a storage mechanism whose limits fit the file.

## Design references

The architecture was independently developed after reviewing current approaches used by:

- Mad Edge (`mad-core/mad-edge`) for durable queued sessions, scheduling, and cross-repo handoff.
- OpenHands Automation (`OpenHands/automation`) for separation of scheduling/dispatch from agent execution and run lifecycle.
- Roomote (`RooCodeInc/Roomote`) for isolated workspaces, parallel repo tasks, and auditable agent execution.
- GitHub webhooks for event-driven wakeups as an optional optimization.

No source code from those projects is copied into Salamanda.

## Tests

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

The integration test creates a disposable bare Git remote, commits a real task, runs the controller with a deterministic fake agent, and verifies that the result branch and result manifest are pushed back to that remote.

## Files

- `src/salamanda/controller.py` — scheduler, staggered polling, dispatch.
- `src/salamanda/gitops.py` — persistent clones, worktrees, validation, push.
- `src/salamanda/worker.py` — agent lifecycle, tests, retry checkpoints.
- `src/salamanda/local_agent.py` — built-in restricted Ollama tool-loop for small local models.
- `src/salamanda/state.py` — SQLite durable state and crash recovery.
- `docs/CHATGPT_5_REPO_RULE.md` — five-chat operating contract.
- `docs/TASK_FORMAT.md` — task/result contract.
- `systemd/` and `scripts/install_systemd.sh` — persistent Linux service.
