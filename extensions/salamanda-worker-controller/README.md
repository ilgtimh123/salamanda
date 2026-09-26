# Salamanda Worker Controller

Chrome/Edge Manifest V3 extension that keeps ten persistent ChatGPT worker tabs on independent schedules without relying on ChatGPT Scheduled Tasks as the wake-up transport.

## Default worker ring

| Worker | Default anchor | Interval |
|---|---:|---:|
| W00 | :00 | 60 min |
| W06 | :06 | 60 min |
| W12 | :12 | 60 min |
| W18 | :18 | 60 min |
| W24 | :24 | 60 min |
| W30 | :30 | 60 min |
| W36 | :36 | 60 min |
| W42 | :42 | 60 min |
| W48 | :48 | 60 min |
| W54 | :54 | 60 min |

Every worker owns its own one-shot `chrome.alarms` schedule, tab binding, retry budget, dispatch nonce and runtime status. Changing one worker does not rewrite another worker's alarm.

The six-minute staggering is only the default. Each row in the options page can use a different anchor and interval.

## Dispatch model

The extension sends a minimal wake-up prompt only. It does not embed project state or a copy of FactoryOS policy. Each wake-up tells the worker to read current `nguyen1234asdasd/GPT-CONTROL-CORE/BOOTSTRAP.md` and current canonical Dispatch.

A dispatch is prepared with a unique nonce before browser interaction. Before any retry, the content script checks the current conversation for that nonce so a service-worker restart, tab reload, discarded tab or uncertain send acknowledgement does not blindly duplicate the prompt.

A worker is not considered complete merely because the composer cleared. The controller waits until the dispatch nonce is visible and an assistant response exists after that nonce. Status polling is bounded; an ambiguous result converges to `VERIFY` instead of looping forever.

Runtime states include `UNBOUND`, `WAITING_BIND`, `WAKING`, `PREPARED`, `RETRY_WAIT`, `EXTERNAL_BUSY`, `SUBMITTED`, `RUNNING`, `IDLE`, `VERIFY`, `TAB_MISSING` and `WAITING_USER`.

## Background-tab and restart behavior

Scheduling lives in the Manifest V3 service worker, not inside the ChatGPT page. There is no `setInterval` dependency on background-tab timers.

At extension/browser startup, dispatch, retry and status-poll alarms are reconstructed from durable `chrome.storage.local` state. A pending wake therefore keeps its slot identity and nonce across service-worker suspension or browser restart.

If a bound tab is discarded, the controller reloads it and retries later with the same pending dispatch. If a previously bound tab is closed and auto-rollover is enabled, the controller can open one fresh ChatGPT tab and continue with the same worker identity. Rollover is bounded: persistent failure becomes `WAITING_USER` rather than an unbounded new-tab loop.

If an existing ChatGPT page has survived an extension reload and no longer has the content-script receiver, the service worker uses the `scripting` permission to inject the current content script and retries the message once.

Initial unbound workers do not spawn tabs automatically during a scheduled run; use **Open tabs for unbound workers** in the options page.

## Independent worker ownership

A browser tab can belong to only one worker. The controller rejects a bind if another worker already owns that tab. Tab order is never worker identity; the stored browser tab ID is.

If a worker is already processing a previously submitted wake when its next slot arrives, the controller records the new slot as skipped instead of submitting a second prompt into the active conversation.

If ChatGPT is already generating for another user action, the scheduled wake is treated as externally busy rather than repeatedly pressing the UI.

If the user has typed text into the composer, automation does **not** erase or replace that draft. The worker moves to `WAITING_USER` so the draft can be handled explicitly.

## Install on Chrome / Edge

1. Open the browser extensions page and enable Developer mode.
2. Choose **Load unpacked**.
3. Select this `extensions/salamanda-worker-controller` directory.
4. Click the Salamanda extension icon and open the controller.
5. Open or create ten ChatGPT tabs. The controller can create missing tabs automatically.
6. For each worker, select the intended ChatGPT tab in the row and press **Bind**.
7. Verify timezone. Production default expects `Asia/Ho_Chi_Minh`.
8. Use **Run now** on one worker first. Confirm the prompt is submitted exactly once, the response starts, and the row returns to `IDLE` only after an assistant response follows the nonce-bearing wake message.
9. Test one recovery case by reloading the extension or discarding/reloading a bound tab and verify the same pending dispatch is reconciled rather than duplicated.
10. After live verification, enable the intended schedules and retire overlapping legacy wake transports for those workers. Do not keep both a ChatGPT Scheduled Task and the browser controller active for the same worker slot.

## Cutover sequence

Recommended production order:

1. Merge/install this extension while the existing FactoryOS roster remains unchanged.
2. Bind and smoke-test one existing worker with schedules disabled or with no overlapping legacy wake at that slot.
3. Bind all ten ChatGPT tabs and verify one-to-one tab ownership.
4. Promote the matching Core worker roster/control-generation change.
5. Disable overlapping legacy ChatGPT Scheduled Tasks for the migrated worker slots.
6. Enable/verify all ten browser schedules and observe at least one complete ring.

The browser extension is only a wake transport. Canonical ownership, work selection, recovery and completion still come from current Core + Dispatch.

## Safety / recovery invariants

- Tab order is never identity; the stored browser tab ID is.
- One tab cannot be bound to two workers.
- A closed/discarded/reloaded document is treated as a new UI context and elements are rediscovered.
- Pending dispatch identity is persisted before tab recovery is attempted.
- A prompt send is not considered complete merely because the input cleared.
- Retry, rollover and ambiguous-status polling are bounded.
- Existing user drafts are never overwritten.
- A busy/generating page is not spammed with repeated wake prompts.
- Browser/service-worker restart reconstructs retry and poll state from durable storage.
- The extension never reads or persists ChatGPT cookies, session tokens or account credentials.
- The browser UI is only a wake transport. Canonical Factory state stays in Core + Dispatch.

## Development validation

`tests/test_browser_worker_controller.py` validates the manifest, ten-worker defaults, unique staggered anchors, independent alarm naming, bootloader prompt pointer, absence of `setInterval`, nonce idempotency, restart reconciliation, exclusive tab ownership, draft preservation, bounded rollover/status verification and content-script reinjection support.
