from __future__ import annotations

from hashlib import sha256


POLICY_NAME = "GPT_MUST_READ_BEFORE_DOING"
POLICY_VERSION = 2
POLICY_RELATIVE_PATH = ".agent/policy/GPT_MUST_READ_BEFORE_DOING.md"
POLICY_META_PATH = ".agent/policy/POLICY.json"
SALAMANDA_DETAIL_PATH = ".agent/policy/SALAMANDA_DETAIL_FOR_GPT.md"
PROJECT_CONTEXT_PATH = ".agent/PROJECT_CONTEXT.md"
ROOT_POLICY_PATH = "GPT_MUST_READ_BEFORE_DOING.md"
MANAGED_MARKER = "<!-- SALAMANDA-MANAGED-GPT-POLICY -->"


SALAMANDA_DETAIL_TEXT = r"""# SALAMANDA DETAIL FOR GPT

This file is a mandatory operating manual for GPT when a repository is managed by Salamanda.
It explains the control-plane semantics that are easy to misread from a task or dashboard alone.
Read it completely before authoring, revising, diagnosing, or judging any Salamanda task.

## 1. Mental model

Salamanda is not the reasoning brain.

- GPT owns diagnosis, reasoning, trade-offs, task design, interpretation of evidence, and deciding what should happen next.
- Salamanda owns deterministic execution, immutable task snapshots, scheduling, resource limits, process supervision, state persistence, evidence checks, and Git publication.

Never delegate open-ended reasoning to Salamanda. A task must already encode the exact executable plan.
Commands such as "fix this", "continue until good", "improve it", or "figure out the problem" are not deterministic plans.

## 2. Source-of-truth order

Before acting, use this order unless a project-specific policy explicitly narrows it further:

1. `GPT_MUST_READ_BEFORE_DOING.md` and `.agent/policy/GPT_MUST_READ_BEFORE_DOING.md`.
2. This `SALAMANDA_DETAIL_FOR_GPT.md` manual.
3. `.agent/PROJECT_CONTEXT.md`.
4. Project-specific instructions such as `AGENTS.md`, `README_FOR_GPT.md`, `CONTRIBUTING.md`, README files, and relevant documentation.
5. The immutable task specification under `.agent/tasks/`.
6. Salamanda terminal result JSON and summary on the result branch.
7. Deterministic evaluator outputs and requested evidence artifacts.
8. Live status/health evidence when the task is still running.
9. Raw/local logs only when needed to diagnose a concrete failure class.

Do not use an old chat summary, stale branch, or guessed local environment as a substitute for these sources.

## 3. Repository lifecycle

A managed repository normally flows through:

```text
remote repository
  -> clone/fetch configured branch
  -> environment audit
  -> scan task glob
  -> parse + policy validation
  -> immutable local task snapshot
  -> SQLite queue/state
  -> scheduler/resource claim
  -> execution
  -> deterministic evaluation
  -> durable publication outbox
  -> result branch
  -> GPT review
```

Repository Manager controls the execution context. It does not turn the repository into an autonomous reasoning agent.

## 4. Environment is host-local knowledge

Git source is not the runtime environment.

A repository may reference:

- runtime profiles;
- virtual environments / PATH additions;
- secret env files;
- external datasets;
- large model weights;
- local devices;
- user-provided directories;
- account/session credentials.

These may intentionally live outside Git.

After clone/fetch Salamanda performs an environment audit. Missing runtime profiles and explicit `required_env` values block new atomic task claims. Empty variables found only in environment templates or static source references are warnings unless a task declares them required.

Never infer that an external dataset exists merely because README/task text mentions it. Never invent a path, secret, credential, device, or account approval.
If execution requires user-owned input that is not configured, identify the exact missing input and return control to the user/GPT rather than guessing.

## 5. Runtime profiles

A task field such as:

```toml
profile = "vietsubword"
```

references a profile in the Salamanda host configuration. It does not mean that the Git repository itself contains that profile.
Profiles may provide PATH/venv configuration, environment variables, and a local env file.

A missing profile is an infrastructure/preflight problem, not a project algorithm failure.

## 6. Task identity is immutable

Task files are executable playbooks. Once Salamanda registers a task ID, do not edit that task and reuse the ID.
A different content hash under the same ID is a `spec_conflict`.

When reasoning, parameters, scope, or acceptance criteria change, create a new task ID/iteration.

Typical iteration:

```text
TASK-001 -> result/evidence -> GPT diagnosis -> TASK-002
```

Do not mutate TASK-001 in place to make the old result appear successful.

## 7. Source SHA pinning

For the normal configured repository branch, Salamanda records the exact commit SHA where the task was discovered.
Execution uses that pinned source snapshot even if `main` advances while the task waits in the queue.

When judging a result, inspect `source_sha`. Do not assume a task executed against the current tip of `main`.
An explicit task `base_branch` is an intentional override and must be treated as such.

## 8. Branch roles are different

Do not confuse these branch classes:

- configured/source branch, commonly `main`: code baseline used for discovery;
- `agent/<TASK-ID>` or another declared result branch: terminal task result/deliverable branch;
- `status/<TASK-ID>`: live health/progress branch for long-running jobs.

A status branch is not final evidence. A result branch is not the source branch. Managed tasks must use a separate result branch and must not publish directly to the configured/base source branch.

## 9. Task lifecycle and attempts

Common task states include:

```text
pending -> running -> publish_pending -> completed
```

Exceptional states include `needs_gpt`, `spec_conflict`, and legacy failure paths.
Environment blockers prevent atomic claim and should leave the queued task with zero new attempts.

`attempts = 0` is a critical diagnostic signal: the execution command never started.
Do not call an attempts-zero failure a corpus failure, OCR failure, training failure, quality failure, or application failure unless there is separate evidence proving the application actually ran.
Classify it first as preflight/infrastructure/task-contract/environment failure.

## 10. Step execution

Preferred managed tasks use explicit `[[steps]]` with exact argv, cwd, dependencies, profile, resource group, timeout, idempotence, retry rules, and accepted exit codes.
Task argv is not an interactive shell script. Use multiple steps/dependencies rather than hiding `cd`, pipes, or `&&` in an opaque shell command.

`idempotent = true` is a safety assertion. It means retrying after uncertain execution state is safe. It is not a performance hint.

## 11. Failure classification before changing code

Always classify the failure layer first:

```text
attempts == 0
  -> preflight / profile / environment / task-contract / infrastructure

process launched, executable/cwd/env failed
  -> execution infrastructure

project process ran and returned failure
  -> project/corpus/application execution failure

steps succeeded but deterministic evaluator failed
  -> output/acceptance/evidence failure

execution+evaluation finished but status is publish_pending
  -> publication/Git delivery failure

process exists but health/progress evidence is stale
  -> stalled/unknown evidence; not automatically a dead process
```

Do not change algorithm/source code to repair an infrastructure failure unless evidence specifically proves the source code is the cause.

## 12. `needs_gpt` semantics

`needs_gpt` means deterministic execution can no longer choose a safe next action.
It does not mean Salamanda has automatically asked GPT to continue executing commands.

GPT must read the result and decide whether the next action is:

- host/environment repair;
- user input;
- a new immutable task;
- a source-code change;
- a publication-only recovery;
- or no action.

## 13. Resource groups and concurrency

Global task concurrency and resource-group slots are independent controls.
Examples include `cpu-heavy`, `disk-heavy`, and `network`.
A task waiting for a resource slot is not necessarily stalled or failed.
Do not create duplicate work merely because the task is queued behind another owner.

## 14. Scope enforcement

`allowed_paths` is an execution boundary, not documentation.
After successful steps Salamanda inspects Git changes. Out-of-scope modifications can move the task to `needs_gpt` and are not valid deliverables.

Use the narrowest practical scope. Never use unrestricted `**` for an enforced managed task.

## 15. Exit code, evaluator, and quality are separate layers

Exit code 0 only proves the process reported success.
Deterministic evaluators prove declared machine-checkable acceptance conditions.
Neither automatically proves subjective or domain quality.

For OCR, vision, translation, generation, or ranking tasks, GPT may still need to inspect bounded evidence samples after all machine checks pass.
Do not optimize one aggregate metric blindly. Diagnose concrete failure classes from per-item evidence where available.

## 16. Durable publication outbox

Computation/evaluation and Git publication are separate phases:

```text
execution/evaluation complete
  -> stage durable local publication
  -> publish_pending
  -> commit/push result branch
  -> terminal state
```

A Git/network failure in `publish_pending` must not cause expensive computation to be rerun merely to retry publication.
Treat publication failure as a delivery problem unless evidence says execution output itself is missing/corrupt.

## 17. Long-job health

Process liveness is not proof of progress. Salamanda may track:

- execution state;
- heartbeat freshness;
- numeric progress movement;
- an intentionally public phase label.

Derived health may be `STARTING`, `HEALTHY`, `STALLED`, or `UNKNOWN`.
A regressing monotonic progress counter is evidence of inconsistency, not progress.

`STALLED` means declared health evidence is stale. It does not itself authorize killing or restarting the job. Recovery behavior must come from an explicit task contract or GPT decision.

## 18. Recovery after controller/host failure

The production `systemd-user` backend uses deterministic unit names and durable local runner results.
After controller restart Salamanda attempts to reattach to an existing unit or consume `runner-result.json`.
If both are gone, automatic retry is allowed only when the step is declared idempotent and attempts remain. Otherwise the task needs GPT.

Never assume a lost controller means the child process never ran.

## 19. Result review protocol

Before declaring a task complete or designing the next iteration, verify at minimum:

1. repository ID;
2. task ID and immutable task hash;
3. `source_sha` / intended base;
4. result branch and status branch roles;
5. terminal task status;
6. every step status;
7. every step attempt count and exit code;
8. evaluator verdict and individual checks;
9. changed paths and out-of-scope paths;
10. requested artifacts/evidence;
11. publication state;
12. comparison with the previous incorporated iteration when the task is iterative.

Only then classify the outcome and decide the next action.

## 20. Evidence-first iteration

For iterative quality work:

```text
result
  -> classify failure classes
  -> inspect targeted evidence
  -> identify root cause/hypothesis
  -> make one evidence-backed change set
  -> new immutable task ID
  -> compare against prior result
```

Do not tune many unrelated parameters merely to move one aggregate number.

## 21. User-input boundary

Stop and request exact user input when required information exists only outside the repository/control plane, for example:

- test-video folder path;
- dataset location;
- credentials/session approval;
- physical device selection;
- account approval/captcha/manual login;
- target preference that cannot be inferred safely.

Do not fabricate these values or silently substitute another local resource.

## 22. Destructive operations

Never silently destroy data. `rm -rf`, `git clean -fd`, `git reset --hard`, filesystem formatting, destructive database operations, and equivalent commands require explicit authorization plus a concrete recovery/backup/rollback plan in policy metadata.

A retained local clone, workspace state, external dataset, or user file is not disposable merely because it is outside Git history.

## 23. What GPT must not do

Do NOT:

- treat `attempts = 0` as proof that the project test ran;
- edit and reuse an already-discovered task ID;
- infer host runtime configuration from repository files;
- infer external dataset availability from README/task prose;
- treat a live status branch as a terminal result;
- treat exit code 0 as quality acceptance;
- rerun completed computation because Git publication failed;
- silently switch source SHA, source branch, result branch, or dataset;
- modify paths outside `allowed_paths`;
- change source/config during an evidence-only task unless the task explicitly permits it;
- kill a `STALLED` job merely because health evidence is stale;
- assume missing evidence means success;
- expose secret environment values in task files, results, status branches, or logs intentionally;
- bypass an environment block instead of resolving or explicitly redesigning the requirement.

## 24. Final principle

When evidence and assumptions disagree, stop deterministic execution and reason from the evidence.
Salamanda should make execution reproducible and safe; GPT should make the decisions explicit and correct.
"""


GPT_POLICY_TEXT = f"""{MANAGED_MARKER}
# GPT MUST READ BEFORE DOING

Policy: `{POLICY_NAME}`  
Version: `{POLICY_VERSION}`

This repository is managed by Salamanda. GPT is the reasoning layer; Salamanda is the deterministic execution/control plane.

Before creating, changing, diagnosing, or judging any Salamanda task, GPT MUST:

1. Read this file completely.
2. Read `{SALAMANDA_DETAIL_PATH}` completely. It defines Salamanda lifecycle, state, failure classification, environment, publication, recovery, and evidence semantics.
3. Read `.agent/PROJECT_CONTEXT.md` when present.
4. Read project-specific instructions such as `AGENTS.md`, `README_FOR_GPT.md`, `CONTRIBUTING.md`, README files, and relevant documentation.
5. Inspect the exact repository/task/result/status revision relevant to the work. Do not reason from a stale chat summary when Git evidence is available.
6. Never delegate vague reasoning to Salamanda. Convert reasoning into deterministic `[[steps]]`, explicit scope, failure handling, and deterministic evaluators.
7. Use exact argv/cwd/profile/resource-group/timeout/retry/accepted-exit-code declarations. Idempotence is a safety assertion.
8. Declare host-local mandatory variables through `required_env` where deterministic execution depends on them. Never put secret values in Git task files.
9. Restrict `allowed_paths` to the minimum required paths. Unrestricted `**` is forbidden for enforced managed tasks.
10. Use a separate result branch. Never publish a managed task directly to the configured/base source branch.
11. Treat task IDs and discovered task specs as immutable. Revised reasoning requires a new task ID.
12. Classify the failure layer before changing code. In particular, `attempts = 0` means the execution command did not start.
13. If repository/environment state conflicts with task assumptions, stop instead of guessing paths, secrets, datasets, devices, or credentials.
14. Exit code 0 is not completion by itself. Inspect evaluator outcomes and the evidence required by the task.
15. `publish_pending` is a publication state. Do not rerun completed computation merely because Git delivery failed.
16. A stale health signal does not itself authorize killing/restarting a process.
17. Never silently destroy data. Destructive commands require explicit authorization and a concrete recovery plan.
18. Before declaring completion or authoring the next iteration, inspect the terminal result, source SHA, step attempts/exits, evaluators, changed/out-of-scope paths, and required artifacts.
19. Every task must be reproducible from its written specification plus declared host-local profile/input requirements.

## Required task acknowledgement

Every newly authored enforced task under policy v2 must include:

```toml
[policy]
rule = "{POLICY_NAME}"
version = {POLICY_VERSION}
sha256 = "<exact policy sha256 from .agent/policy/POLICY.json>"
salamanda_detail_sha256 = "<exact detail sha256 from .agent/policy/POLICY.json>"
acknowledged = true
```

For an explicitly authorized destructive task, additionally include:

```toml
destructive_authorized = true
recovery_plan = "<concrete recovery/backup/rollback plan>"
```

Policy-v1 task files that were already present and unchanged before the repository migrated to policy v2 may be grandfathered by Salamanda's Git-history migration check. Newly authored or modified tasks must acknowledge v2.
"""


POLICY_SHA256 = sha256(GPT_POLICY_TEXT.encode("utf-8")).hexdigest()
SALAMANDA_DETAIL_SHA256 = sha256(SALAMANDA_DETAIL_TEXT.encode("utf-8")).hexdigest()
