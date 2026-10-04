# Out-of-band host executor

## Purpose

Salamanda normally runs as:

```text
GPT -> GitHub -> salamanda.service -> local executor / win-gpu node-agent
```

That is correct for project work, but it creates a recovery gap when the component that needs repair is `salamanda.service` itself. The OOB supervisor closes that gap.

The OOB process is copied outside the Salamanda virtualenv, uses system Python plus Git, and polls `GPT-DISPATCH` independently. A ChatGPT browser worker therefore needs only GitHub access to issue a bounded host operation and later read its immutable result; it does not need browser-side SSH or shell access.

## Deployment

### Linux controller

```bash
bash scripts/install_oob_supervisor.sh
systemctl --user status salamanda-oob-supervisor --no-pager
```

The installed process is independent of `salamanda.service` and is restarted by the user systemd manager.

### Windows workstation

The branch also contains an optional Windows installer:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_oob_supervisor.ps1
```

Normal project execution should still use the existing `Salamanda Node Agent`. The OOB path is for recovery/diagnostics, not a replacement scheduler.

## Transport

Commands live on the configured Dispatch branch under `oob/commands/`. Each command has a unique immutable `operation_id` and targets one host.

Results are published on a deterministic branch:

```text
oob-result/<host-id>/<operation-id>
```

with the compact result under `oob/results/<operation-id>.json`.

A result records the command SHA-256, command source commit, nonce, observed host, action/effect class, timestamps, bounded stdout/stderr, result digest and publication identity.

## Command schema

Example read-only runtime probe:

```json
{
  "schema_version": "1.0.0",
  "operation_id": "SAL-H6Q2-RUNTIME-PROBE-001",
  "target_host": "server-linux",
  "nonce": "7e9c12a4-0123-4567-89ab-cdef01234567",
  "created_at": "2026-09-28T13:30:00Z",
  "expires_at": "2026-09-28T13:40:00Z",
  "control_generation": 23,
  "action": "runtime_probe",
  "effect_class": "read_only",
  "idempotency": "safe_retry",
  "timeout_seconds": 30,
  "cwd": "/home/ilgtimh123/salamanda",
  "authorization": {"explicit": false}
}
```

`control_generation` is included in the immutable raw command and therefore in the command digest even though the host executor does not independently interpret Factory Core policy. The scheduled/browser worker remains responsible for using current Core + Dispatch authority when creating an operation.

## Supported actions

### `runtime_probe`

Uses the actual Salamanda repository venv and reports the runtime identity needed for H6Q2, including:

- `sys.executable` and `sys.prefix`;
- `salamanda.__file__`;
- `remote_output_guard.__file__` when importable;
- `MultiNodeExecutor._SALAMANDA_REMOTE_OUTPUT_GUARD`;
- Linux `salamanda.service` ActiveState/SubState/MainPID/ExecStart/FragmentPath where applicable.

### `service_status`

Read-only status for an allowlisted service/task.

### `service_restart`

Controlled restart of an allowlisted service/task. It requires a non-read-only effect class, explicit authorization, and `idempotency=no_retry`.

### `venv_repair`

Repairs the repository virtualenv from the local Salamanda checkout. This is an explicit service-control action, not an automatic response to a failed probe. It is intended for the proven stale-package case that previously blocked H6Q2.

### `exec`

Exact argv execution with `shell=False`. The executable and cwd must pass the host-local allowlists. Generic exec always requires explicit authorization. Use the dedicated probe/service actions when possible.

## Fencing and replay rules

The OOB state machine checkpoints effects locally before execution:

```text
PREPARED -> EXECUTED_UNPUBLISHED -> PUBLISHED
```

Key invariants:

- operation IDs are immutable;
- target host and nonce are validated;
- commands expire by TTL;
- cwd must stay inside allowed roots;
- service names and executables are allowlisted;
- mutating effects require explicit authorization and `no_retry`;
- a changed command digest under an already-seen operation ID is not executed;
- an existing remote result branch is never overwritten;
- if the supervisor dies after a non-retryable operation reached PREPARED state, recovery publishes `UNKNOWN` rather than repeating the effect;
- if execution completed but publication failed, only result publication is retried;
- output is bounded and common secret/token shapes are redacted.

This is intentionally not an unrestricted public shell and exposes no new listening network port.

## H6Q2 recovery flow

With OOB installed, a browser worker can resolve the current blocker without browser-side shell access:

1. create a fresh immutable `runtime_probe` command in Dispatch;
2. wait for/read the deterministic OOB result branch;
3. verify the actual venv/module/systemd identity;
4. if stale runtime is proven, create a separate explicitly authorized `venv_repair` or `service_restart` operation;
5. re-probe runtime identity;
6. once `GUARD_ACTIVE` is proven, return to the normal Salamanda controller;
7. create the new immutable VSW post-fix probe and route ordinary work to `win-gpu` through the existing node-agent.

The OOB layer therefore removes the structural loop in which every browser worker could diagnose the missing live shell but could not act on the Linux host.

## Bootstrap limitation

The recovery plane cannot install itself before it exists. There is exactly one initial host bootstrap step: deploy the OOB installer on the Linux server (and optionally Windows). After that installation, future controller/venv/service recovery can be driven through GitHub without manual SSH/terminal intervention, subject to the command safety gates above.
