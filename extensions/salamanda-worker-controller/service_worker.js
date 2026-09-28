const STORAGE_KEY = "salamanda_worker_controller_v1";
const DISPATCH_PREFIX = "dispatch:";
const RETRY_PREFIX = "retry:";
const POLL_PREFIX = "poll:";
const MIN_ALARM_DELAY_MS = 30_000;
const RETRY_DELAY_MS = MIN_ALARM_DELAY_MS;
const POLL_DELAY_MS = MIN_ALARM_DELAY_MS;
const POLL_RUNNING_MS = MIN_ALARM_DELAY_MS;
const MAX_STATUS_POLLS = 120;
const CHATGPT_URL = "https://chatgpt.com/";

// All controller state currently lives in one chrome.storage.local blob. Chrome
// event callbacks may overlap across await points, so every external mutation
// entrypoint must run through this queue to prevent stale read-modify-write
// snapshots from overwriting another guard's state.
let controllerOperationQueue = Promise.resolve();

function serializeControllerOperation(operation) {
  const next = controllerOperationQueue.then(() => operation());
  controllerOperationQueue = next.catch(() => {});
  return next;
}

function nowIso() {
  return new Date().toISOString();
}

function isChatGptUrl(url = "") {
  return url.startsWith("https://chatgpt.com/") || url.startsWith("https://chat.openai.com/");
}

async function loadDefaults() {
  const response = await fetch(chrome.runtime.getURL("workers.json"));
  if (!response.ok) throw new Error(`workers.json HTTP ${response.status}`);
  return response.json();
}

async function getRawState() {
  const result = await chrome.storage.local.get(STORAGE_KEY);
  return result[STORAGE_KEY] || null;
}

async function saveState(state) {
  state.updated_at = nowIso();
  await chrome.storage.local.set({ [STORAGE_KEY]: state });
  return state;
}

async function ensureState() {
  const defaults = await loadDefaults();
  const raw = await getRawState();
  const oldById = new Map((raw?.workers || []).map((worker) => [worker.worker_id, worker]));
  const workers = defaults.workers.map((base) => ({
    ...base,
    ...(oldById.get(base.worker_id) || {}),
    worker_id: base.worker_id,
    tab_id: oldById.get(base.worker_id)?.tab_id ?? null,
    conversation_url: oldById.get(base.worker_id)?.conversation_url ?? null,
    ever_bound: oldById.get(base.worker_id)?.ever_bound ?? false,
    runtime_state: oldById.get(base.worker_id)?.runtime_state ?? "UNBOUND",
    retry_count: oldById.get(base.worker_id)?.retry_count ?? 0,
    pending: oldById.get(base.worker_id)?.pending ?? null,
    last_slot_key: oldById.get(base.worker_id)?.last_slot_key ?? null,
    last_dispatch_at: oldById.get(base.worker_id)?.last_dispatch_at ?? null,
    last_complete_at: oldById.get(base.worker_id)?.last_complete_at ?? null,
    last_skipped_at: oldById.get(base.worker_id)?.last_skipped_at ?? null,
    last_error: oldById.get(base.worker_id)?.last_error ?? null,
    next_run_at: oldById.get(base.worker_id)?.next_run_at ?? null
  }));

  const state = {
    schema_version: defaults.schema_version,
    expected_timezone: defaults.expected_timezone,
    detected_timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    workers,
    installed_at: raw?.installed_at || nowIso(),
    updated_at: raw?.updated_at || nowIso()
  };
  await saveState(state);
  return state;
}

function workerById(state, workerId) {
  return state.workers.find((worker) => worker.worker_id === workerId) || null;
}

function parseAnchor(anchorTime) {
  const match = /^(\d{2}):(\d{2})$/.exec(anchorTime || "");
  if (!match) throw new Error(`invalid anchor_time: ${anchorTime}`);
  const hour = Number(match[1]);
  const minute = Number(match[2]);
  if (hour > 23 || minute > 59) throw new Error(`invalid anchor_time: ${anchorTime}`);
  return { hour, minute };
}

function computeNextRunMs(worker, fromMs = Date.now()) {
  const { hour, minute } = parseAnchor(worker.anchor_time);
  const periodMs = Math.max(1, Number(worker.interval_minutes || 60)) * 60_000;
  const from = new Date(fromMs);
  const anchor = new Date(
    from.getFullYear(),
    from.getMonth(),
    from.getDate(),
    hour,
    minute,
    0,
    0
  ).getTime();
  if (anchor > fromMs) return anchor;
  const elapsed = fromMs - anchor;
  return anchor + (Math.floor(elapsed / periodMs) + 1) * periodMs;
}

async function clearWorkerAlarms(workerId) {
  await Promise.all([
    chrome.alarms.clear(`${DISPATCH_PREFIX}${workerId}`),
    chrome.alarms.clear(`${RETRY_PREFIX}${workerId}`),
    chrome.alarms.clear(`${POLL_PREFIX}${workerId}`)
  ]);
}

async function scheduleWorker(workerId, fromMs = Date.now()) {
  const state = await ensureState();
  const worker = workerById(state, workerId);
  if (!worker) return;
  if (!worker.enabled) {
    await clearWorkerAlarms(workerId);
    worker.next_run_at = null;
    await saveState(state);
    return;
  }
  const when = computeNextRunMs(worker, fromMs);
  await chrome.alarms.create(`${DISPATCH_PREFIX}${workerId}`, { when });
  worker.next_run_at = new Date(when).toISOString();
  await saveState(state);
}

async function scheduleRetry(workerId, delayMs = RETRY_DELAY_MS) {
  const boundedDelayMs = Math.max(MIN_ALARM_DELAY_MS, Number(delayMs) || RETRY_DELAY_MS);
  await chrome.alarms.create(`${RETRY_PREFIX}${workerId}`, { when: Date.now() + boundedDelayMs });
}

async function schedulePoll(workerId, delayMs = POLL_DELAY_MS) {
  const boundedDelayMs = Math.max(MIN_ALARM_DELAY_MS, Number(delayMs) || POLL_DELAY_MS);
  await chrome.alarms.create(`${POLL_PREFIX}${workerId}`, { when: Date.now() + boundedDelayMs });
}

async function reconcileSchedules() {
  const state = await ensureState();
  const alarms = await chrome.alarms.getAll();
  await Promise.all(
    alarms
      .filter((alarm) =>
        alarm.name.startsWith(DISPATCH_PREFIX) ||
        alarm.name.startsWith(RETRY_PREFIX) ||
        alarm.name.startsWith(POLL_PREFIX)
      )
      .map((alarm) => chrome.alarms.clear(alarm.name))
  );

  for (const worker of state.workers) {
    if (!worker.enabled) {
      worker.next_run_at = null;
      continue;
    }
    const when = computeNextRunMs(worker);
    await chrome.alarms.create(`${DISPATCH_PREFIX}${worker.worker_id}`, { when });
    worker.next_run_at = new Date(when).toISOString();

    if (worker.pending && ["PREPARED", "RETRY_WAIT", "WAKING"].includes(worker.runtime_state)) {
      await scheduleRetry(worker.worker_id, RETRY_DELAY_MS);
    } else if (worker.pending && ["SUBMITTED", "RUNNING"].includes(worker.runtime_state)) {
      await schedulePoll(worker.worker_id, POLL_DELAY_MS);
    }
  }
  await saveState(state);
}

function buildBootPrompt(workerId, nonce) {
  return [
    `Salamanda worker ${workerId}. This message is only a browser wake-up trigger; it is not authoritative project state.`,
    "Open the current nguyen1234asdasd/GPT-CONTROL-CORE/BOOTSTRAP.md and execute it completely.",
    "Use current Core + canonical GPT-DISPATCH as authority. Resume, recover, or defer only as permitted by the current Core. Do not rely on stale conversation memory when it conflicts with durable state.",
    `Browser dispatch nonce: ${nonce}`
  ].join("\n");
}

async function getTab(tabId) {
  if (!Number.isInteger(tabId)) return null;
  try {
    return await chrome.tabs.get(tabId);
  } catch {
    return null;
  }
}

function anotherWorkerUsingTab(state, workerId, tabId) {
  return state.workers.find((worker) => worker.worker_id !== workerId && worker.tab_id === tabId) || null;
}

async function bindTab(worker, tab) {
  worker.tab_id = tab.id;
  worker.conversation_url = tab.url || CHATGPT_URL;
  worker.ever_bound = true;
  worker.runtime_state = "IDLE";
  worker.last_error = null;
  try {
    await chrome.tabs.update(tab.id, { autoDiscardable: false });
  } catch {
    // Binding still succeeds even if this browser does not expose autoDiscardable.
  }
}

async function openReplacementTab(worker) {
  const tab = await chrome.tabs.create({ url: CHATGPT_URL, active: false });
  await bindTab(worker, tab);
  worker.runtime_state = "WAKING";
  return tab;
}

async function injectContentScript(tabId) {
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["content_script.js"]
    });
    return true;
  } catch {
    return false;
  }
}

async function sendToTab(tabId, message) {
  try {
    return await chrome.tabs.sendMessage(tabId, message);
  } catch (firstError) {
    const injected = await injectContentScript(tabId);
    if (!injected) {
      return { ok: false, reason: "content_script_unavailable", detail: String(firstError) };
    }
    try {
      return await chrome.tabs.sendMessage(tabId, message);
    } catch (secondError) {
      return { ok: false, reason: "content_script_unavailable", detail: String(secondError) };
    }
  }
}

function preparePending(worker, slotKey, scheduledTime, reusePending) {
  if (reusePending && worker.pending?.slot_key === slotKey) return worker.pending;
  const pending = {
    slot_key: slotKey,
    nonce: `${worker.worker_id}:${Math.floor(scheduledTime)}:${crypto.randomUUID()}`,
    scheduled_time: scheduledTime,
    prepared_at: nowIso(),
    status: "PREPARED",
    rollover_count: 0,
    poll_count: 0
  };
  worker.pending = pending;
  worker.retry_count = 0;
  worker.runtime_state = "PREPARED";
  worker.last_error = null;
  return pending;
}

async function dispatchAttempt(workerId, slotKey, scheduledTime, reusePending = true) {
  const state = await ensureState();
  const worker = workerById(state, workerId);
  if (!worker || !worker.enabled) return;

  if (worker.last_slot_key === slotKey) return;

  if (
    ["SUBMITTED", "RUNNING"].includes(worker.runtime_state) &&
    worker.pending?.status === "SUBMITTED"
  ) {
    worker.last_slot_key = slotKey;
    worker.last_skipped_at = nowIso();
    worker.last_error = "Scheduled wake skipped because this worker is already active.";
    await saveState(state);
    return;
  }

  const pending = preparePending(worker, slotKey, scheduledTime, reusePending);
  await saveState(state);

  let tab = await getTab(worker.tab_id);
  if (!tab) {
    if (worker.ever_bound && worker.auto_rollover) {
      if (pending.rollover_count >= 1) {
        worker.runtime_state = "WAITING_USER";
        pending.status = "FAILED";
        worker.last_error = "Bound tab is still missing after automatic rollover.";
        await saveState(state);
        return;
      }
      pending.rollover_count += 1;
      tab = await openReplacementTab(worker);
      await saveState(state);
      await scheduleRetry(workerId);
      return;
    }
    worker.runtime_state = "WAITING_BIND";
    worker.last_error = "No ChatGPT tab is bound to this worker.";
    await saveState(state);
    return;
  }

  if (!isChatGptUrl(tab.url || "")) {
    worker.runtime_state = "WAITING_USER";
    worker.last_error = `Bound tab is not a ChatGPT page: ${tab.url || "unknown"}`;
    await saveState(state);
    return;
  }

  if (tab.discarded) {
    worker.runtime_state = "WAKING";
    worker.last_error = "Bound tab was discarded; reloading before dispatch.";
    await chrome.tabs.reload(tab.id);
    await saveState(state);
    await scheduleRetry(workerId);
    return;
  }

  const prompt = buildBootPrompt(workerId, pending.nonce);
  const result = await sendToTab(tab.id, {
    type: "SALAMANDA_DISPATCH_PROMPT",
    workerId,
    nonce: pending.nonce,
    prompt
  });

  const refreshed = await ensureState();
  const current = workerById(refreshed, workerId);
  if (!current || current.pending?.slot_key !== slotKey) return;

  if (result?.ok && (result.submitted || result.reason === "already_submitted")) {
    current.pending.status = "SUBMITTED";
    current.pending.submitted_at = current.pending.submitted_at || nowIso();
    current.pending.poll_count = 0;
    current.last_slot_key = slotKey;
    current.last_dispatch_at = nowIso();
    current.runtime_state = result.generating ? "RUNNING" : "SUBMITTED";
    current.retry_count = 0;
    current.last_error = null;
    current.conversation_url = result.conversationUrl || tab.url || current.conversation_url;
    await saveState(refreshed);
    await schedulePoll(workerId);
    return;
  }

  const reason = result?.reason || "dispatch_failed";
  current.last_error = `${reason}${result?.detail ? `: ${result.detail}` : ""}`;

  if (reason === "busy") {
    current.pending.status = "SKIPPED_BUSY";
    current.runtime_state = "EXTERNAL_BUSY";
    current.last_slot_key = slotKey;
    current.last_skipped_at = nowIso();
    await saveState(refreshed);
    return;
  }

  if (reason === "composer_not_empty") {
    current.pending.status = "BLOCKED_USER_DRAFT";
    current.runtime_state = "WAITING_USER";
    await saveState(refreshed);
    return;
  }

  if (reason === "auth_required" || reason === "captcha_required") {
    current.pending.status = reason === "auth_required" ? "AUTH_REQUIRED" : "CAPTCHA_REQUIRED";
    current.runtime_state = "WAITING_USER";
    await saveState(refreshed);
    return;
  }

  if (
    reason === "conversation_limit" &&
    current.auto_rollover &&
    current.ever_bound &&
    current.pending.rollover_count < 1
  ) {
    current.pending.rollover_count += 1;
    await openReplacementTab(current);
    await saveState(refreshed);
    await scheduleRetry(workerId);
    return;
  }

  if (reason === "conversation_limit") {
    current.pending.status = "FAILED";
    current.runtime_state = "WAITING_USER";
    current.last_error = "Conversation limit was detected but automatic rollover is unavailable or already exhausted.";
    await saveState(refreshed);
    return;
  }

  if (reason === "composer_missing") {
    current.pending.status = "VERIFY";
    current.runtime_state = "VERIFY";
    current.last_error = "ChatGPT composer is unavailable for an unclassified reason; automatic rollover is refused.";
    await saveState(refreshed);
    return;
  }

  current.retry_count = Number(current.retry_count || 0) + 1;
  if (current.retry_count <= Number(current.max_retries || 0)) {
    current.runtime_state = "RETRY_WAIT";
    await saveState(refreshed);
    await scheduleRetry(workerId, RETRY_DELAY_MS);
  } else {
    current.runtime_state = "WAITING_USER";
    current.pending.status = "FAILED";
    await saveState(refreshed);
  }
}

async function pollWorker(workerId) {
  const state = await ensureState();
  const worker = workerById(state, workerId);
  if (!worker || !worker.pending || !["SUBMITTED", "RUNNING"].includes(worker.runtime_state)) return;

  const tab = await getTab(worker.tab_id);
  if (!tab) {
    worker.runtime_state = "WAITING_USER";
    worker.last_error = "Bound tab disappeared after prompt submission; inspect conversation before retrying.";
    await saveState(state);
    return;
  }

  const result = await sendToTab(tab.id, {
    type: "SALAMANDA_GET_STATUS",
    nonce: worker.pending.nonce
  });
  if (!result?.ok) {
    worker.runtime_state = "VERIFY";
    worker.last_error = result?.reason || "status_probe_failed";
    await saveState(state);
    return;
  }

  if (result.pageGateReason === "auth_required" || result.pageGateReason === "captcha_required") {
    worker.runtime_state = "WAITING_USER";
    worker.last_error = result.pageGateReason;
    await saveState(state);
    return;
  }

  if (result.pageGateReason === "conversation_limit" && !result.nonceSeen) {
    worker.runtime_state = "VERIFY";
    worker.last_error = "Conversation limit appeared after submission and the dispatch nonce is not visible; automatic replay is refused.";
    await saveState(state);
    return;
  }

  worker.conversation_url = result.conversationUrl || worker.conversation_url;
  worker.pending.poll_count = Number(worker.pending.poll_count || 0) + 1;

  if (result.generating) {
    worker.runtime_state = "RUNNING";
    worker.last_error = null;
    await saveState(state);
    await schedulePoll(workerId, POLL_RUNNING_MS);
    return;
  }

  if (result.nonceSeen && result.responseAfterNonce) {
    worker.runtime_state = "IDLE";
    worker.last_complete_at = nowIso();
    worker.pending.status = "OBSERVED_COMPLETE";
    worker.last_error = null;
    await saveState(state);
    return;
  }

  if (worker.pending.poll_count < MAX_STATUS_POLLS) {
    worker.runtime_state = "SUBMITTED";
    worker.last_error = result.nonceSeen
      ? "Prompt is present; waiting for an assistant response after this dispatch."
      : "Waiting for submitted dispatch nonce to become visible in the conversation.";
    await saveState(state);
    await schedulePoll(workerId, POLL_RUNNING_MS);
    return;
  }

  worker.runtime_state = "VERIFY";
  worker.last_error = "Dispatch status remained ambiguous until the bounded status-poll limit.";
  await saveState(state);
}

function probeSnapshot(result) {
  return {
    checked_at: nowIso(),
    detector_version: result?.detectorVersion || null,
    generating: Boolean(result?.generating),
    nonce_seen: Boolean(result?.nonceSeen),
    response_after_nonce: Boolean(result?.responseAfterNonce),
    page_gate_reason: result?.pageGateReason || null,
    user_message_matched: result?.diagnostics?.userMessageMatched ?? null,
    turn_root_matched: result?.diagnostics?.turnRootMatched ?? null,
    assistant_unit_matched: result?.diagnostics?.assistantUnitMatched ?? null,
    assistant_content_matched: result?.diagnostics?.assistantContentMatched ?? null,
    assistant_completion_action_matched: result?.diagnostics?.assistantCompletionActionMatched ?? null
  };
}

async function manualReconcilePendingWorkers() {
  const state = await ensureState();
  const results = [];
  let recovered = 0;

  for (const worker of state.workers) {
    if (!worker.pending || !["SUBMITTED", "RUNNING", "VERIFY"].includes(worker.runtime_state)) continue;

    const before = worker.runtime_state;
    const tab = await getTab(worker.tab_id);
    if (!tab) {
      results.push({ workerId: worker.worker_id, before, after: before, reason: "tab_missing" });
      continue;
    }

    const result = await sendToTab(tab.id, {
      type: "SALAMANDA_GET_STATUS",
      nonce: worker.pending.nonce
    });

    worker.pending.last_manual_probe = probeSnapshot(result);

    if (!result?.ok) {
      worker.runtime_state = "VERIFY";
      worker.last_error = result?.reason || "status_probe_failed";
      results.push({ workerId: worker.worker_id, before, after: worker.runtime_state, reason: worker.last_error });
      continue;
    }

    worker.conversation_url = result.conversationUrl || worker.conversation_url;

    if (result.pageGateReason === "auth_required" || result.pageGateReason === "captcha_required") {
      worker.runtime_state = "WAITING_USER";
      worker.last_error = result.pageGateReason;
      results.push({ workerId: worker.worker_id, before, after: worker.runtime_state, reason: result.pageGateReason });
      continue;
    }

    if (result.pageGateReason === "conversation_limit" && !result.nonceSeen) {
      worker.runtime_state = "VERIFY";
      worker.last_error = "Conversation limit appeared and the dispatch nonce is not visible; manual reconcile will not replay the prompt.";
      results.push({ workerId: worker.worker_id, before, after: worker.runtime_state, reason: "conversation_limit_without_nonce" });
      continue;
    }

    if (result.generating) {
      worker.runtime_state = "RUNNING";
      worker.last_error = null;
      results.push({ workerId: worker.worker_id, before, after: worker.runtime_state, reason: "generating" });
      continue;
    }

    if (result.nonceSeen && result.responseAfterNonce) {
      worker.runtime_state = "IDLE";
      worker.last_complete_at = nowIso();
      worker.pending.status = "OBSERVED_COMPLETE";
      worker.last_error = null;
      await chrome.alarms.clear(`${POLL_PREFIX}${worker.worker_id}`);
      recovered += 1;
      results.push({ workerId: worker.worker_id, before, after: worker.runtime_state, reason: "observed_complete" });
      continue;
    }

    if (before === "VERIFY") {
      worker.runtime_state = "VERIFY";
    } else {
      worker.runtime_state = "SUBMITTED";
    }
    worker.last_error = result.nonceSeen
      ? "Prompt is present; assistant completion evidence is still ambiguous."
      : "Submitted dispatch nonce is not visible; manual reconcile will not replay the prompt.";
    results.push({ workerId: worker.worker_id, before, after: worker.runtime_state, reason: "ambiguous" });
  }

  await saveState(state);
  return { ok: true, probed: results.length, recovered, results, state };
}

async function handleDispatchAlarm(workerId, scheduledTime) {
  const slotKey = `${workerId}:${Math.floor(scheduledTime / 60_000)}`;
  await dispatchAttempt(workerId, slotKey, scheduledTime, false);
  await scheduleWorker(workerId, Date.now() + 1_000);
}

async function handleRetryAlarm(workerId) {
  const state = await ensureState();
  const worker = workerById(state, workerId);
  if (!worker?.pending) return;
  await dispatchAttempt(workerId, worker.pending.slot_key, worker.pending.scheduled_time, true);
}

async function initialize() {
  await ensureState();
  await reconcileSchedules();
}

chrome.runtime.onInstalled.addListener(() => {
  void serializeControllerOperation(initialize);
});
chrome.runtime.onStartup.addListener(() => {
  void serializeControllerOperation(initialize);
});

chrome.alarms.onAlarm.addListener((alarm) => {
  void serializeControllerOperation(async () => {
    if (alarm.name.startsWith(DISPATCH_PREFIX)) {
      await handleDispatchAlarm(alarm.name.slice(DISPATCH_PREFIX.length), alarm.scheduledTime);
    } else if (alarm.name.startsWith(RETRY_PREFIX)) {
      await handleRetryAlarm(alarm.name.slice(RETRY_PREFIX.length));
    } else if (alarm.name.startsWith(POLL_PREFIX)) {
      await pollWorker(alarm.name.slice(POLL_PREFIX.length));
    }
  });
});

chrome.tabs.onRemoved.addListener((tabId) => {
  void serializeControllerOperation(async () => {
    const state = await ensureState();
    let changed = false;
    for (const worker of state.workers) {
      if (worker.tab_id === tabId) {
        worker.tab_id = null;
        worker.runtime_state = worker.ever_bound ? "TAB_MISSING" : "UNBOUND";
        worker.last_error = "Bound tab was closed.";
        changed = true;
      }
    }
    if (changed) await saveState(state);
  });
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  void serializeControllerOperation(async () => {
    try {
      if (message?.type === "SALAMANDA_GET_CONTROLLER_STATE") {
        sendResponse({ ok: true, state: await ensureState() });
        return;
      }

      if (message?.type === "SALAMANDA_RECONCILE_NOW") {
        sendResponse(await manualReconcilePendingWorkers());
        return;
      }

      if (message?.type === "SALAMANDA_BIND_TAB") {
        const state = await ensureState();
        const worker = workerById(state, message.workerId);
        const tab = await getTab(Number(message.tabId));
        if (!worker || !tab || !isChatGptUrl(tab.url || "")) {
          sendResponse({ ok: false, reason: "invalid_worker_or_tab" });
          return;
        }
        const owner = anotherWorkerUsingTab(state, worker.worker_id, tab.id);
        if (owner) {
          sendResponse({ ok: false, reason: "tab_already_bound", owner: owner.worker_id });
          return;
        }
        await bindTab(worker, tab);
        await saveState(state);
        sendResponse({ ok: true, worker });
        return;
      }

      if (message?.type === "SALAMANDA_UPDATE_WORKER") {
        const state = await ensureState();
        const worker = workerById(state, message.workerId);
        if (!worker) {
          sendResponse({ ok: false, reason: "unknown_worker" });
          return;
        }
        const patch = message.patch || {};
        if (typeof patch.enabled === "boolean") worker.enabled = patch.enabled;
        if (typeof patch.auto_rollover === "boolean") worker.auto_rollover = patch.auto_rollover;
        if (typeof patch.anchor_time === "string") {
          parseAnchor(patch.anchor_time);
          worker.anchor_time = patch.anchor_time;
        }
        if (Number.isFinite(Number(patch.interval_minutes)) && Number(patch.interval_minutes) >= 1) {
          worker.interval_minutes = Number(patch.interval_minutes);
        }
        if (Number.isFinite(Number(patch.max_retries)) && Number(patch.max_retries) >= 0) {
          worker.max_retries = Math.floor(Number(patch.max_retries));
        }
        await saveState(state);
        await scheduleWorker(worker.worker_id);
        sendResponse({ ok: true, worker });
        return;
      }

      if (message?.type === "SALAMANDA_RUN_NOW") {
        const state = await ensureState();
        const worker = workerById(state, message.workerId);
        if (!worker) {
          sendResponse({ ok: false, reason: "unknown_worker" });
          return;
        }
        const scheduledTime = Date.now();
        const slotKey = `${message.workerId}:manual:${scheduledTime}`;
        await dispatchAttempt(message.workerId, slotKey, scheduledTime, false);
        sendResponse({ ok: true });
        return;
      }

      if (message?.type === "SALAMANDA_REPLACE_TAB") {
        const state = await ensureState();
        const worker = workerById(state, message.workerId);
        if (!worker) {
          sendResponse({ ok: false, reason: "unknown_worker" });
          return;
        }
        const tab = await openReplacementTab(worker);
        await saveState(state);
        sendResponse({ ok: true, tabId: tab.id });
        return;
      }

      if (message?.type === "SALAMANDA_OPEN_ALL_UNBOUND") {
        const state = await ensureState();
        const opened = [];
        for (const worker of state.workers) {
          const existing = await getTab(worker.tab_id);
          if (existing) continue;
          const tab = await openReplacementTab(worker);
          opened.push({ workerId: worker.worker_id, tabId: tab.id });
        }
        await saveState(state);
        sendResponse({ ok: true, opened });
        return;
      }

      sendResponse({ ok: false, reason: "unknown_message" });
    } catch (error) {
      sendResponse({ ok: false, reason: "controller_error", detail: String(error) });
    }
  });
  return true;
});

void serializeControllerOperation(initialize);