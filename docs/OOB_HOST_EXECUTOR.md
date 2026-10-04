# Out-of-band host executor

## Why it exists

The normal Salamanda path is intentionally layered:

```text
ChatGPT -> GitHub task -> salamanda.service -> local/remote executor -> result
```

That path cannot repair itself when `salamanda.service`, its virtualenv, or its runner path is the component that is unhealthy. The OOB host executor is a separate recovery plane that does **not** import or depend on the Salamanda controller runtime.

It is not an unrestricted interactive shell. It consumes bounded, identity-bound JSON commands from Git, executes allowlisted actions/argv without shell interpolation, and publishes immutable result evidence on a deterministic result branch.

## Topology

```text
ChatGPT / browser worker
        |
        | GitHub connector
        v
GPT-DISPATCH main
  oob/commands/<OP>.json
        |
        v
independent host supervisor
  Linux: system Python + systemd --user
  Windows: system Python + Scheduled Task
        |
        +--> inspect/repair/restart Salamanda host runtime
        |
        +--> once controller is healthy, normal Salamanda routing resumes
               |
               +--> win-gpu node-agent for Windows GPU/desktop work
        |
        v
oob-result/<HOST>/<OP>
  oob/results/<OP>.json
```

The browser extension remains wake transport only. Git is the durable command/result transport for this break-glass plane.

## Command contract

Commands live on the configured Dispatch branch at:

```text
oob/commands/<OPERATION_ID>.json
```

Minimal read-only runtime probe:

```json
{
  "schema_version": "1.0.0",
  "operation_id": "OOB-SAL-RUNTIME-001",
  "target_host": "server-linux",
  "nonce": "use-a-unique-random-value-at-least-16-chars",
  "created_at": "2026-09-28T13:00:00Z",
  "expires_at": "2026-09-28T13:10:00Z",
  "action": "runtime_probe",
  "effect_class": "read_only",
  "idempotency": "safe_retry",
  "cwd": "/home/ilgtimh123/salamanda",
  "timeout_seconds": 60
}
```

Controlled controller restart:

```json
{
  "schema_version": "1.0.0",
  "operation_id": "OOB-SAL-RESTART-001",
  "target_host": "server-linux",
  "nonce": "another-unique-random-value-at-least-16-chars",
  "created_at": "2026-09-28T13:00:00Z",
  "expires_at": "2026-09-28T13:10:00Z",
  "action": "service_restart",
  "effect_class": "service_control",
  "idempotency": "no_retry",
  "service": "salamanda.service",
  "authorization": {"explicit": true},
  "timeout_seconds": 60
}
```

Supported actions are deliberately narrow:

- `runtime_probe`: prove venv/module path and active service identity.
- `service_status`: inspect an allowlisted service/task.
- `service_restart`: controlled restart of an allowlisted service/task; explicit authorization required.
- `venv_repair`: reinstall the repository into its existing venv; explicit authorization required.
- `exec`: exact allowlisted executable + argv only; explicit authorization is always required.

## Safety and replay rules

Every command is fenced by:

- `operation_id`;
- `target_host`;
- unique nonce;
- timezone-aware `created_at` and `expires_at`;
- maximum 24-hour TTL;
- command SHA-256 digest;
- effect class;
- explicit authorization for non-read-only work;
- explicit idempotency mode;
- cwd allowlist;
- executable allowlist;
- service allowlist;
- deterministic result branch.

Mutating effects must use `idempotency=no_retry`. Before a side effect the supervisor writes a local `PREPARED` record. If the supervisor dies after PREPARED and the effect outcome cannot be proven, it publishes `UNKNOWN` instead of replaying the mutation. Read-only `safe_retry` commands may be retried.

A previously published result branch fences duplicate execution. Reusing an operation ID with different command content fails closed locally.

Stdout/stderr are bounded and common token/password/private-key patterns are redacted before publication. Raw secrets must never be placed in command JSON.

## Result contract

Successful or rejected processing publishes:

```text
branch: oob-result/<HOST_ID>/<OPERATION_ID>
path:   oob/results/<OPERATION_ID>.json
```

The result binds at least:

- operation ID and nonce;
- target and observed host;
- command digest;
- source Dispatch commit;
- action/effect/idempotency;
- timestamps and host identity;
- bounded execution records;
- result digest.

A Git publication failure does not authorize rerunning a non-idempotent effect. The local execution record is retained and only publication is retried.

## Linux bootstrap

One initial local bootstrap is unavoidable because an OOB plane cannot install itself before it exists.

From the Salamanda repository:

```bash
bash scripts/install_oob_supervisor.sh
systemctl --user status salamanda-oob-supervisor --no-pager
```

The installer copies `salamanda_oob_supervisor.py` outside the repository/venv and starts it with the system Python as `salamanda-oob-supervisor.service`. It is therefore independent of `salamanda.service` and the Salamanda `.venv`.

The Linux default allowlist includes the current user home, the Salamanda repository, `salamanda.service`, Git, system Python, and the repository venv Python/pip paths.

## Windows bootstrap

From PowerShell in the Salamanda repository:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_oob_supervisor.ps1
Get-ScheduledTaskInfo -TaskName "Salamanda OOB Supervisor"
```

The installer copies the supervisor under `%LOCALAPPDATA%\SalamandaOOB\bin` and registers an independent persistent Scheduled Task. It does not depend on the normal `Salamanda Node Agent` Python environment.

Normal project execution should still use the authenticated `win-gpu` node-agent. The Windows OOB task is the recovery path when the node-agent/controller route itself needs inspection or repair.

## Recovery sequence for the current H6Q2 class of failure

1. Browser worker submits a short-TTL `runtime_probe` to `server-linux`.
2. OOB result proves the actual `.venv` interpreter/module path and `salamanda.service` MainPID/ExecStart state.
3. If runtime is stale, submit an explicitly authorized `venv_repair` operation.
4. Submit a separately authorized `service_restart` operation.
5. Submit a fresh `runtime_probe`; require `GUARD_ACTIVE` plus coherent service identity.
6. Return to the normal Salamanda controller.
7. Create a **new** immutable VSW post-fix probe and route it to `win-gpu` through the existing node-agent.
8. Promote downstream VSW work only from identity-bound semantic PASS evidence.

This removes the structural dependency on browser-side shell access and does not rely on GitHub Actions as the sole recovery executor.
