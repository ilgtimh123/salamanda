const STORAGE_KEY = "salamanda_worker_controller_v1";
const DISPATCH_PREFIX = "dispatch:";
const RETRY_PREFIX = "retry:";
const POLL_PREFIX = "poll:";
const RETRY_DELAY_MS = 15_000;
const POLL_DELAY_MS = 20_000;
const POLL_RUNNING_MS = 30_000;
const CHATGPT_URL = "https://chatgpt.com/";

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
  let anchor = new Date(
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

async function reconcileSchedules() {
  const state = await ensureState();
  const alarms = await chrome.alarms.getAll();
  await Promise.all(
    alarms
      .filter((alarm) => alarm.name.startsWith(DISPATCH_PREFIX))
      .map((alarm) => chrome.alarms.clear(alarm.name))
  );
  for (const worker of state.workers) {
    if (worker.enabled) await scheduleWorker(worker.worker_id);
  }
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

async function bindTab(worker, tab) {
  worker.tab_id = tab.id;
  worker.conversation_url = tab.url || CHATGPT_URL;
  worker.ever_bound = true;
  worker.runtime_state = "IDLE";
  worker.last_error = null;
  try {
    await chrome.tabs.update(tab.id, { autoDiscardable: false });
  } catch {
    // Binding still succeeds even if the browser does not expose autoDiscardable.
  }
}

async function openReplacementTab(worker) {
  const tab = await chrome.tabs.create({ url: CHATGPT_URL, active: false });
  await bindTab(worker, tab);
  worker.runtime_state = "WAKING";
  return tab;
}

async function sendToTab(tabId, message) {
  try {
    return await chrome.tabs.sendMessage(tabId, message);
  } catch (error) {
    return { ok: false, reason: "content_script_unavailable", detail: String(error) };
  }
}

async function scheduleRetry(workerId, delayMs = RETRY_DELAY_MS) {
  await chrome.alarms.create(`${RETRY_PREFIX}${workerId}`, { when: Date.now() + delayMs });
}

async function schedulePoll(workerId, delayMs = POLL_DELAY_MS) {
  await chrome.alarms.create(`${POLL_PREFIX}${workerId}`, { when: Date.now() + delayMs });
}

async function dispatchAttempt(workerId, slotKey, scheduledTime, reusePending = true) {
  const state = await ensureState();
  const worker = workerById(state, workerId);
  if (!worker || !worker.enabled) return;

  if (worker.last_slot_key === slotKey && ["SUBMITTED", "RUNNING", "IDLE"].includes(worker.runtime_state)) {
    return;
  }

  let tab = await getTab(worker.tab_id);
  if (!tab) {
    if (worker.ever_bound && worker.auto_rollover) {
      tab = await openReplacementTab(worker);
      worker.pending = worker.pending?.slot_key === slotKey ? worker.pending : null;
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

  let pending = reusePending && worker.pending?.slot_key === slotKey ? worker.pending : null;
  if (!pending) {
    const nonce = `${workerId}:${Math.floor(scheduledTime)}:${crypto.randomUUID()}`;
    pending = {
      slot_key: slotKey,
      nonce,
      scheduled_time: scheduledTime,
      prepared_at: nowIso(),
      status: "PREPARED",
      rollover_count: 0
    };
    worker.pending = pending;
    worker.retry_count = 0;
    worker.runtime_state = "PREPARED";
    worker.last_error = null;
    await saveState(state);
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
    current.pending.submitted_at = nowIso();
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

  if (reason === "composer_missing" && current.auto_rollover && current.ever_bound && current.pending.rollover_count < 1) {
    current.pending.rollover_count += 1;
    await openReplacementTab(current);
    await saveState(refreshed);
    await scheduleRetry(workerId);
    return;
  }

  current.retry_count = Number(current.retry_count || 0) + 1;
  if (current.retry_count <= Number(current.max_retries || 0)) {
    current.runtime_state = reason === "busy" ? "BUSY" : "RETRY_WAIT";
    await saveState(refreshed);
    await scheduleRetry(workerId, reason === "busy" ? POLL_RUNNING_MS : RETRY_DELAY_MS);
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

  worker.conversation_url = result.conversationUrl || worker.conversation_url;
  if (result.generating) {
    worker.runtime_state = "RUNNING";
    await saveState(state);
    await schedulePoll(workerId, POLL_RUNNING_MS);
    return;
  }

  if (result.nonceSeen) {
    worker.runtime_state = "IDLE";
    worker.last_complete_at = nowIso();
    worker.pending.status = "OBSERVED_COMPLETE";
    worker.last_error = null;
    await saveState(state);
    return;
  }

  worker.runtime_state = "VERIFY";
  worker.last_error = "Generation stopped but the dispatch nonce was not found in the current conversation.";
  await saveState(state);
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

chrome.runtime.onInstalled.addListener(() => void initialize());
chrome.runtime.onStartup.addListener(() => void initialize());

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name.startsWith(DISPATCH_PREFIX)) {
    void handleDispatchAlarm(alarm.name.slice(DISPATCH_PREFIX.length), alarm.scheduledTime);
  } else if (alarm.name.startsWith(RETRY_PREFIX)) {
    void handleRetryAlarm(alarm.name.slice(RETRY_PREFIX.length));
  } else if (alarm.name.startsWith(POLL_PREFIX)) {
    void pollWorker(alarm.name.slice(POLL_PREFIX.length));
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  void (async () => {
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
  })();
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  void (async () => {
    try {
      if (message?.type === "SALAMANDA_GET_CONTROLLER_STATE") {
        sendResponse({ ok: true, state: await ensureState() });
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
  })();
  return true;
});

void initialize();
