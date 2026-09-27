# Salamanda Guard Controller

Chrome/Edge Manifest V3 extension that keeps ten persistent ChatGPT **guard tabs** on independent schedules. A guard is only an alarm/wake transport. It is not a Factory worker, executor, queue owner, project router, or source of truth.

Factory authority remains in current `GPT-CONTROL-CORE` + canonical `GPT-DISPATCH`. Physical execution remains in Salamanda executors.

## Default guard ring

The current Factory roster contains five worker identities. Each worker gets one primary guard and one six-minute-later backup/recovery guard:

| Guard | Candidate Factory worker | Role | Default anchor |
|---|---|---|---:|
| G00 | W00 | primary | :00 |
| G06 | W00 | backup | :06 |
| G12 | W12 | primary | :12 |
| G18 | W12 | backup | :18 |
| G24 | W24 | primary | :24 |
| G30 | W24 | backup | :30 |
| G36 | W36 | primary | :36 |
| G42 | W36 | backup | :42 |
| G48 | W48 | primary | :48 |
| G54 | W48 | backup | :54 |

Every guard owns its own one-shot `chrome.alarms` schedule, ChatGPT tab binding, retry state and nonce. There is no background-tab `setInterval`.

The backup guard does **not** create a second Factory worker. Its wake prompt tells ChatGPT to re-read current Core/Dispatch and use the mapped worker identity only if the current roster still contains it and current Shift/lease rules authorize claim/resume. A fresh authoritative session therefore causes the backup conversation to defer rather than duplicate work. A stale/lost session can follow the normal rollover/recovery path.

## Wake prompt contract

The extension deliberately knows almost nothing about Factory work. It does not carry project/task/branch/result state. A wake contains only:

- guard identity and primary/backup role;
- candidate current Factory worker identity;
- pointer to current `GPT-CONTROL-CORE/BOOTSTRAP.md`;
- instruction to use current Core + canonical Dispatch;
- instruction to defer if another session is fresh;
- a unique browser guard nonce.

GPT then performs supervision/reasoning. Salamanda performs machine execution.

## Browser-only runtime state

The controller may record browser transport states such as `UNBOUND`, `WAKING`, `SUBMITTED`, `RUNNING`, `IDLE`, `VERIFY`, `TAB_MISSING`, `EXTERNAL_BUSY` and `WAITING_USER`. These are **not** Factory Work Order states and never override Core/Dispatch.

A submitted wake is considered observed complete only after the nonce-bearing user wake exists and an assistant response follows it. Retry and rollover are bounded. Existing user drafts are never overwritten.

## Restart and migration

At browser/extension startup, alarms are rebuilt from `chrome.storage.local`. Guard v2 migrates old v1 tab bindings by the scheduled anchor (`:00`, `:06`, ...), not by the old fake worker IDs, so an existing ten-tab setup can keep its physical tab associations.

If a tab is discarded, it is reloaded and the same pending nonce is retried. If a previously bound tab is closed and auto-rollover is enabled, one replacement tab may be opened. Persistent failure converges to `WAITING_USER` instead of opening tabs forever.

Chrome alarm retry/poll delays are 30 seconds to match practical MV3 alarm granularity; the production wake ring itself remains six minutes apart.

## Install / cutover

1. Open Chrome/Edge extensions and enable Developer mode.
2. Load unpacked: `extensions/salamanda-worker-controller`.
3. Open the extension controller.
4. Open/create ten ChatGPT conversations or use the button to create unbound tabs.
5. Bind one unique tab to each guard G00..G54.
6. Verify timezone is `Asia/Ho_Chi_Minh`.
7. Use **Wake now** on one guard and confirm it reads current Core/Dispatch and does not claim authority when another current session is fresh.
8. Test a backup guard while the primary session is fresh: it should defer under current Shift protocol.
9. Test stale/lost-session recovery separately before relying on automatic rollover.
10. Disable any overlapping ChatGPT Scheduled Tasks that wake the same Factory slots.

No Core roster expansion is required for these ten guards. The current five Factory workers remain the authoritative identities until a separately governed Core promotion changes them.

## Safety invariants

- Guard ID is not Factory worker ID.
- Two guards may map to one Factory worker, but each guard binds one distinct ChatGPT tab.
- One tab cannot be bound to multiple guard slots.
- A backup wake cannot bypass current Core session/lease authority.
- Browser state cannot authorize a Factory write.
- Prompt text is a bootloader, not durable project state.
- Existing user drafts are never overwritten.
- Busy ChatGPT pages are not repeatedly spammed.
- Nonces make uncertain browser resend idempotency-aware.
- The extension never reads/persists ChatGPT cookies, tokens, or account credentials.
- Machine work belongs to Salamanda executors, not the browser extension.

## Validation

`tests/test_browser_worker_controller.py` verifies the 10 guard slots, two-guards-per-current-worker mapping, six-minute independent alarms, primary/backup roles, wake-only authority language, legacy binding migration, 30-second recovery alarm semantics, nonce reconciliation, bounded rollover, exclusive tab ownership, draft preservation and assistant-response completion detection.
