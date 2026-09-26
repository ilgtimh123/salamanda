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

A dispatch is prepared with a unique nonce. Before a retry, the content script checks recent user turns for that nonce so a service-worker restart or uncertain send acknowledgement does not blindly duplicate the prompt.

Runtime states include `UNBOUND`, `WAITING_BIND`, `WAKING`, `PREPARED`, `RETRY_WAIT`, `BUSY`, `SUBMITTED`, `RUNNING`, `IDLE`, `VERIFY`, `TAB_MISSING` and `WAITING_USER`.

## Background-tab behavior

Scheduling lives in the MV3 service worker, not inside the ChatGPT page. There is no `setInterval` dependency on background-tab timers.

If a bound tab is discarded, the controller reloads it and retries later. If a previously bound tab is closed and auto-rollover is enabled, the controller can open a fresh ChatGPT tab and continue with the same worker identity. Initial unbound workers do not spawn tabs automatically during a scheduled run; use **Open tabs for unbound workers** in the options page.

## Install on Chrome / Edge

1. Open the browser extensions page and enable Developer mode.
2. Choose **Load unpacked**.
3. Select this `extensions/salamanda-worker-controller` directory.
4. Click the Salamanda extension icon and open the controller.
5. Open or create ten ChatGPT tabs. The controller can create missing tabs automatically.
6. For each worker, select the intended ChatGPT tab in the row and press **Bind**.
7. Verify timezone. Production default expects `Asia/Ho_Chi_Minh`.
8. Use **Run now** on one worker first. Confirm the prompt is submitted once, the response starts, and the row returns to `IDLE` after generation stops.
9. After live verification, enable the intended schedules and retire overlapping legacy wake transports to avoid duplicate wake-ups.

## Safety / recovery invariants

- Tab order is never identity; the stored browser tab ID is.
- A closed/discarded/reloaded document is treated as a new UI context and elements are rediscovered.
- A prompt send is not considered confirmed until the composer clears or the dispatch nonce is observed in the conversation.
- Retry is bounded.
- A missing composer after one auto-rollover becomes `WAITING_USER` rather than an unbounded new-tab loop.
- The extension never reads or persists ChatGPT cookies, session tokens or account credentials.
- The browser UI is only a wake transport. Canonical Factory state stays in Core + Dispatch.

## Development validation

`tests/test_browser_worker_controller.py` validates the manifest, ten-worker defaults, unique staggered anchors, independent alarm naming, bootloader prompt pointer, absence of `setInterval`, retry/nonce wiring and required extension assets.
