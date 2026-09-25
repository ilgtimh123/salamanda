# Salamanda Executor Protocol v1

This document is the execution/recovery contract for Salamanda. It exists to close the failure classes found during the W00 adversarial simulation: controller death, executor loss, duplicate side effects, stale callbacks, cancellation races, API/schema drift, corrupt inputs, partial success, and results that cannot be traced back to the exact runtime that produced them.

## 1. Canonical execution identity

Every running step is identified by the tuple:

- `repo_id`
- `task_id`
- immutable `task_hash`
- immutable `source_sha` when available
- `task_attempt`
- `step_id`
- `step_attempt`
- executor `backend`
- durable executor handle such as `unit_name`

An attempt-specific callback or result is valid only while that exact attempt remains current. A callback from attempt N must never mutate state for attempt N+1.

### Current implementation

W00 hardening now captures the step attempt when `HealthMonitor` is created and atomically fences the canonical SQLite health write against the current step status/attempt. A delayed monitor from an older attempt therefore cannot overwrite the canonical state of a retry. The monitor also rechecks the attempt immediately before its best-effort Git status publication, but remote status publication is **not yet generation/CAS fenced**; that remains a follow-up item. Salamanda deliberately does not hold the global state lock across network/Git I/O just to hide that gap, because doing so would create a multi-repository liveness failure.

## 2. Logical effect identity

Retries are attempts to produce one logical effect. They are not new logical effects.

The stable effect key is:

`SHA256(repo_id, task_id, task_hash, step_id)`

The attempt number is deliberately excluded. External systems that support idempotency keys should receive this effect key. For systems that do not support them, Salamanda must record a durable effect receipt before an automatic retry can be considered safe.

`step.idempotent = true` is a declaration, not proof. It may authorize retry only after the executor protocol can prove either:

1. no externally visible effect occurred, or
2. the same effect key will be deduplicated, or
3. a durable receipt proves the desired effect already exists and reconciliation can adopt it.

## 3. Environment fingerprint

A successful result must be attributable to the runtime that produced it. The environment fingerprint is a digest over execution inputs including:

- executable content digest and resolved path,
- resolved working directory,
- argv,
- runtime profile name,
- PATH additions,
- profile environment values (hashed, never emitted in plaintext),
- env-file content digest.

Secrets influence the fingerprint but are never written into the result payload.

The fingerprint is intended to detect cases such as “same command, different binary”, changed model/runtime dependencies, changed credentials/configuration input, or an execution accidentally occurring under another profile.

## 4. Failure taxonomy

Salamanda must classify failures before selecting a retry policy.

| Class | Meaning | Automatic retry |
|---|---|---|
| `PRECONDITION` | Required local/runtime input is absent | No; wait for input |
| `TRANSIENT_INFRA` | Temporary transport/service/resource failure | Only when the step is safe to retry |
| `EXECUTION_UNKNOWN` | Prior process/effect may still exist but cannot be proven | No; reconcile first |
| `TASK_FAILURE` | Deterministic task/program failure | No blind retry |
| `VALIDATION_FAILURE` | Output ran but failed validation/evaluation | No blind retry |
| `PUBLICATION_FAILURE` | Result exists locally but Git publication failed | Retry publication only |
| `POLICY_FAILURE` | Safety/policy contract rejected the task | No |
| `CANCELLED` | Current generation was cancelled | No |
| `STALE_RESULT` | Result/callback belongs to an obsolete generation/attempt | Discard |
| `CORRUPT_INPUT` | Git/LFS/file/database input is structurally invalid | No; repair/reacquire |

Exit code alone is not a sufficient failure class.

## 5. Reconciliation before replay

On restart Salamanda must prefer reconciliation over replay:

1. Load immutable task snapshot.
2. Locate the persisted executor handle.
3. Check durable runner result/effect receipt.
4. Determine whether the process is running, completed, absent, or ambiguous.
5. Adopt a proven completion.
6. Reattach to a proven running process.
7. Retry only a proven retry-safe failure.
8. Route ambiguous execution to `NEEDS_GPT`/manual reconciliation instead of guessing.

For result publication, the existing durable outbox already follows this rule: publication retries must not rerun execution.

## 6. Cancellation and generation fencing

A future cancellation generation must be monotonic per task. Any executor callback, health event, result, or publication must carry the generation it belongs to. Once generation G is cancelled or superseded, a result from G may be retained as evidence but must not transition the current task generation to success.

Queued cancellation already exists. Running cancellation/generation fencing remains a required follow-up item after this W00 protocol slice.

## 7. Partial success

Multi-step and batch work must not be represented only as a binary task success. The result envelope must retain, for each unit/step:

- status,
- attempt,
- exit/failure class,
- produced artifacts,
- effect receipt when applicable,
- validation evidence.

A retry should target only the failed/reconcilable portion when the task semantics permit it.

## 8. Artifact manifest

Evidence returned to GPT must be inspectable rather than merely claimed. An artifact manifest records deterministic relative paths, sizes, and SHA-256 digests without following symlinks outside the artifact root.

Large artifacts may remain on the server or in an external artifact store; the manifest is the integrity/index layer, not a requirement to put large binaries into Git.

## 9. Capability health

Repository health is not only “can Git fetch”. Each external capability should eventually expose independent readiness, for example:

- Git read/write,
- LFS hydration,
- runtime executable/model availability,
- remote API authentication,
- API schema compatibility,
- local disk/mount state,
- publication path.

A capability outage should gate only tasks that require that capability rather than poisoning unrelated repositories.

## 10. Result envelope target

The target result schema will carry at minimum:

- executor protocol version,
- task/source identity,
- task and step attempts,
- cancellation generation,
- executor identity,
- logical effect key/receipt,
- environment fingerprint,
- semantic failure class,
- per-step/partial-success state,
- validation result,
- artifact manifest,
- publication state.

This document is intentionally stricter than the current runtime. The W00 hardening branch implements the first runtime fence plus reusable protocol primitives; subsequent slices should wire the remaining fields into persistent state and the result envelope before declaring the W00 recovery/idempotency invariants closed.
