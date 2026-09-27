const STORAGE_KEY = "salamanda_guard_controller_v2";
const LEGACY_STORAGE_KEY = "salamanda_worker_controller_v1";
const DISPATCH_PREFIX = "dispatch:";
const RETRY_PREFIX = "retry:";
const POLL_PREFIX = "poll:";
const RETRY_DELAY_MS = 30_000;
const POLL_DELAY_MS = 30_000;
const MAX_STATUS_POLLS = 120;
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

async function getStored(key) {
  const result = await chrome.storage.local.get(key);
  return result[key] || null;
}

async function saveState(state) {
  state.updated_at = nowIso();
  await chrome.storage.local.set({ [STORAGE_KEY]: state });
  return state;
}

function migrateLegacy(defaults, legacy) {
  if (!legacy?.workers?.length) return null;
  const oldByAnchor = new Map(legacy.workers.map((slot) => [slot.anchor_time, slot]));
  return {
    schema_version: defaults.schema_version,
    expected_timezone: defaults.expected_timezone,
    workers: defaults.workers.map((base) => {
      const old = oldByAnchor.get(base.anchor_time) || {};
      return {
        ...base,
        tab_id: old.tab_id ?? null,
        conversation_url: old.conversation_url ?? null,
        ever_bound: old.ever_bound ?? false,
        runtime_state: old.tab_id ? "IDLE" : "UNBOUND",
        retry_count: 0,
        pending: null,
        last_slot_key: null,
        last_dispatch_at: null,
        last_complete_at: null,
        last_skipped_at: null,
        last_error: null,
        next_run_at: null
      };
    }),
    installed_at: legacy.installed_at || nowIso(),
    migrated_from: LEGACY_STORAGE_KEY
  };
}

async function ensureState() {
  const defaults = await loadDefaults();
  let raw = await getStored(STORAGE_KEY);
  if (!raw) {
    raw = migrateLegacy(defaults, await getStored(LEGACY_STORAGE_KEY));
  }
  const oldById = new Map((raw?.workers || []).map((slot) => [slot.worker_id, slot]));
  const workers = defaults.workers.map((base) => {
    const old = oldById.get(base.worker_id) || {};
    return {
      ...base,
      enabled: typeof old.enabled === "boolean" ? old.enabled : base.enabled,
      auto_rollover: typeof old.auto_rollover === "boolean" ? old.auto_rollover : base.auto_rollover,
      interval_minutes: Number(old.interval_minutes || base.interval_minutes),
      max_retries: Number.isFinite(Number(old.max_retries)) ? Number(old.max_retries) : base.max_retries,
      tab_id: old.tab_id ?? null,
      conversation_url: old.conversation_url ?? null,
      ever_bound: old.ever_bound ?? false,
      runtime_state: old.runtime_state ?? "UNBOUND",
      retry_count: old.retry_count ?? 0,
      pending: old.pending ?? null,
      last_slot_key: old.last_slot_key ?? null,
      last_dispatch_at: old.last_dispatch_at ?? null,
      last_complete_at: old.last_complete_at ?? null,
      last_skipped_at: old.last_skipped_at ?? null,
      last_error: old.last_error ?? null,
      next_run_at: old.next_run_at ?? null
    };
  });
  const state = {
    schema_version: defaults.schema_version,
    controller_role: "wake_guard_only",
    expected_timezone: defaults.expected_timezone,
    detected_timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    workers,
    installed_at: raw?.installed_at || nowIso(),
    migrated_from: raw?.migrated_from || null,
    updated_at: raw?.updated_at || nowIso()
  };
  await saveState(state);
  return state;
}

function slotById(state, guardId) {
  return state.workers.find((slot) => slot.worker_id === guardId) || null;
}

function parseAnchor(anchorTime) {
  const match = /^(\d{2}):(\d{2})$/.exec(anchorTime || "");
  if (!match) throw new Error(`invalid anchor_time: ${anchorTime}`);
  const hour = Number(match[1]);
  const minute = Number(match[2]);
  if (hour > 23 || minute > 59) throw new Error(`invalid anchor_time: ${anchorTime}`);
  return { hour, minute };
}

function computeNextRunMs(slot, fromMs = Date.now()) {
  const { hour, minute } = parseAnchor(slot.anchor_time);
  const periodMs = Math.max(1, Number(slot.interval_minutes || 60)) * 60_000;
  const from = new Date(fromMs);
  const anchor = new Date(from.getFullYear(), from.getMonth(), from.getDate(), hour, minute, 0, 0).getTime();
  if (anchor > fromMs) return anchor;
  return anchor + (Math.floor((fromMs - anchor) / periodMs) + 1) * periodMs;
}

async function clearSlotAlarms(guardId) {
  await Promise.all([
    chrome.alarms.clear(`${DISPATCH_PREFIX}${guardId}`),
    chrome.alarms.clear(`${RETRY_PREFIX}${guardId}`),
    chrome.alarms.clear(`${POLL_PREFIX}${guardId}`)
  ]);
}

async function scheduleSlot(guardId, fromMs = Date.now()) {
  const state = await ensureState();
  const slot = slotById(state, guardId);
  if (!slot) return;
  if (!slot.enabled) {
    await clearSlotAlarms(guardId);
    slot.next_run_at = null;
    await saveState(state);
    return;
  }
  const when = computeNextRunMs(slot, fromMs);
  await chrome.alarms.create(`${DISPATCH_PREFIX}${guardId}`, { when });
  slot.next_run_at = new Date(when).toISOString();
  await saveState(state);
}

async function scheduleRetry(guardId) {
  await chrome.alarms.create(`${RETRY_PREFIX}${guardId}`, { when: Date.now() + RETRY_DELAY_MS });
}

async function schedulePoll(guardId) {
  await chrome.alarms.create(`${POLL_PREFIX}${guardId}`, { when: Date.now() + POLL_DELAY_MS });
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
  for (const slot of state.workers) {
    if (!slot.enabled) continue;
    const when = computeNextRunMs(slot);
    await chrome.alarms.create(`${DISPATCH_PREFIX}${slot.worker_id}`, { when });
    slot.next_run_at = new Date(when).toISOString();
    if (slot.pending && ["PREPARED", "RETRY_WAIT", "WAKING"].includes(slot.runtime_state)) {
      await scheduleRetry(slot.worker_id);
    } else if (slot.pending && ["SUBMITTED", "RUNNING"].includes(slot.runtime_state)) {
      await schedulePoll(slot.worker_id);
    }
  }
  await saveState(state);
}

function buildBootPrompt(slot, nonce) {
  const role = slot.guard_role === "backup" ? "backup recovery guard" : "primary wake guard";
  return [
    `Salamanda browser guard ${slot.worker_id} (${role}) fired. The guard itself is NOT a Factory worker, executor, owner, or source of truth.`,
    `Candidate Factory worker identity for this guard slot: ${slot.factory_worker_id}. Use that identity only if the CURRENT Core roster still contains it and the CURRENT Shift/lease protocol authorizes this conversation to resume or claim authority.`,
    "Open the current nguyen1234asdasd/GPT-CONTROL-CORE/BOOTSTRAP.md and execute it against current Core + canonical GPT-DISPATCH.",
    "If another session/shift is fresh and authoritative, do not duplicate work: defer/exit as required by current Core. If the prior session is stale/lost, use the current recovery/rollover protocol. If there is no actionable work, exit without inventing work.",
    "Salamanda executors perform machine work; this browser guard only wakes ChatGPT to reason and supervise.",
    `Browser guard nonce: ${nonce}`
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

function anotherSlotUsingTab(state, guardId, tabId) {
  return state.workers.find((slot) => slot.worker_id !== guardId && slot.tab_id === tabId) || null;
}

async function bindTab(slot, tab) {
  slot.tab_id = tab.id;
  slot.conversation_url = tab.url || CHATGPT_URL;
  slot.ever_bound = true;
  slot.runtime_state = "IDLE";
  slot.last_error = null;
  try {
    await chrome.tabs.update(tab.id, { autoDiscardable: false });
  } catch {}
}

async function openReplacementTab(slot) {
  const tab = await chrome.tabs.create({ url: CHATGPT_URL, active: false });
  await bindTab(slot, tab);
  slot.runtime_state = "WAKING";
  return tab;
}

async function injectContentScript(tabId) {
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["content_script.js"] });
    return true;
  } catch {
    return false;
  }
}

async function sendToTab(tabId, message) {
  try {
    return await chrome.tabs.sendMessage(tabId, message);
  } catch (firstError) {
    if (!(await injectContentScript(tabId))) {
      return { ok: false, reason: "content_script_unavailable", detail: String(firstError) };
    }
    try {
      return await chrome.tabs.sendMessage(tabId, message);
    } catch (secondError) {
      return { ok: false, reason: "content_script_unavailable", detail: String(secondError) };
    }
  }
}

function preparePending(slot, slotKey, scheduledTime, reusePending) {
  if (reusePending && slot.pending?.slot_key === slotKey) return slot.pending;
  const pending = {
    slot_key: slotKey,
    nonce: `${slot.worker_id}:${Math.floor(scheduledTime)}:${crypto.randomUUID()}`,
    scheduled_time: scheduledTime,
    prepared_at: nowIso(),
    status: "PREPARED",
    rollover_count: 0,
    poll_count: 0
  };
  slot.pending = pending;
  slot.retry_count = 0;
  slot.runtime_state = "PREPARED";
  slot.last_error = null;
  return pending;
}

async function dispatchAttempt(guardId, slotKey, scheduledTime, reusePending = true) {
  const state = await ensureState();
  const slot = slotById(state, guardId);
  if (!slot || !slot.enabled) return;
  if (slot.last_slot_key === slotKey) return;
  if (["SUBMITTED", "RUNNING"].includes(slot.runtime_state) && slot.pending?.status === "SUBMITTED") {
    slot.last_slot_key = slotKey;
    slot.last_skipped_at = nowIso();
    slot.last_error = "Wake skipped because this guard conversation is still active.";
    await saveState(state);
    return;
  }

  const pending = preparePending(slot, slotKey, scheduledTime, reusePending);
  await saveState(state);
  let tab = await getTab(slot.tab_id);
  if (!tab) {
    if (slot.ever_bound && slot.auto_rollover) {
      if (pending.rollover_count >= 1) {
        slot.runtime_state = "WAITING_USER";
        pending.status = "FAILED";
        slot.last_error = "Bound guard tab is still missing after one automatic rollover.";
        await saveState(state);
        return;
      }
      pending.rollover_count += 1;
      await openReplacementTab(slot);
      await saveState(state);
      await scheduleRetry(guardId);
      return;
    }
    slot.runtime_state = "WAITING_BIND";
    slot.last_error = "No ChatGPT tab is bound to this guard slot.";
    await saveState(state);
    return;
  }
  if (!isChatGptUrl(tab.url || "")) {
    slot.runtime_state = "WAITING_USER";
    slot.last_error = `Bound tab is not ChatGPT: ${tab.url || "unknown"}`;
    await saveState(state);
    return;
  }
  if (tab.discarded) {
    slot.runtime_state = "WAKING";
    slot.last_error = "Guard tab was discarded; reloading before wake retry.";
    await chrome.tabs.reload(tab.id);
    await saveState(state);
    await scheduleRetry(guardId);
    return;
  }

  const result = await sendToTab(tab.id, {
    type: "SALAMANDA_DISPATCH_PROMPT",
    workerId: guardId,
    nonce: pending.nonce,
    prompt: buildBootPrompt(slot, pending.nonce)
  });
  const refreshed = await ensureState();
  const current = slotById(refreshed, guardId);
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
    await schedulePoll(guardId);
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
  if (reason === "composer_missing" && current.auto_rollover && current.ever_bound && current.pending.rollover_count < 1) {
    current.pending.rollover_count += 1;
    await openReplacementTab(current);
    await saveState(refreshed);
    await scheduleRetry(guardId);
    return;
  }
  current.retry_count = Number(current.retry_count || 0) + 1;
  if (current.retry_count <= Number(current.max_retries || 0)) {
    current.runtime_state = "RETRY_WAIT";
    await saveState(refreshed);
    await scheduleRetry(guardId);
  } else {
    current.runtime_state = "WAITING_USER";
    current.pending.status = "FAILED";
    await saveState(refreshed);
  }
}

async function pollSlot(guardId) {
  const state = await ensureState();
  const slot = slotById(state, guardId);
  if (!slot?.pending || !["SUBMITTED", "RUNNING"].includes(slot.runtime_state)) return;
  const tab = await getTab(slot.tab_id);
  if (!tab) {
    slot.runtime_state = "WAITING_USER";
    slot.last_error = "Guard tab disappeared after wake submission; reconcile manually before retry.";
    await saveState(state);
    return;
  }
  const result = await sendToTab(tab.id, { type: "SALAMANDA_GET_STATUS", nonce: slot.pending.nonce });
  if (!result?.ok) {
    slot.runtime_state = "VERIFY";
    slot.last_error = result?.reason || "status_probe_failed";
    await saveState(state);
    return;
  }
  slot.conversation_url = result.conversationUrl || slot.conversation_url;
  slot.pending.poll_count = Number(slot.pending.poll_count || 0) + 1;
  if (result.generating) {
    slot.runtime_state = "RUNNING";
    slot.last_error = null;
    await saveState(state);
    await schedulePoll(guardId);
    return;
  }
  if (result.nonceSeen && result.responseAfterNonce) {
    slot.runtime_state = "IDLE";
    slot.last_complete_at = nowIso();
    slot.pending.status = "OBSERVED_COMPLETE";
    slot.last_error = null;
    await saveState(state);
    return;
  }
  if (slot.pending.poll_count < MAX_STATUS_POLLS) {
    slot.runtime_state = "SUBMITTED";
    slot.last_error = result.nonceSeen
      ? "Wake is visible; waiting for ChatGPT response."
      : "Waiting for wake nonce to become visible.";
    await saveState(state);
    await schedulePoll(guardId);
    return;
  }
  slot.runtime_state = "VERIFY";
  slot.last_error = "Wake status remained ambiguous until bounded poll limit.";
  await saveState(state);
}

async function handleDispatchAlarm(guardId, scheduledTime) {
  const slotKey = `${guardId}:${Math.floor(scheduledTime / 60_000)}`;
  await dispatchAttempt(guardId, slotKey, scheduledTime, false);
  await scheduleSlot(guardId, Date.now() + 1000);
}

async function handleRetryAlarm(guardId) {
  const state = await ensureState();
  const slot = slotById(state, guardId);
  if (!slot?.pending) return;
  await dispatchAttempt(guardId, slot.pending.slot_key, slot.pending.scheduled_time, true);
}

async function initialize() {
  await ensureState();
  await reconcileSchedules();
}

chrome.runtime.onInstalled.addListener(() => void initialize());
chrome.runtime.onStartup.addListener(() => void initialize());
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name.startsWith(DISPATCH_PREFIX)) void handleDispatchAlarm(alarm.name.slice(DISPATCH_PREFIX.length), alarm.scheduledTime);
  else if (alarm.name.startsWith(RETRY_PREFIX)) void handleRetryAlarm(alarm.name.slice(RETRY_PREFIX.length));
  else if (alarm.name.startsWith(POLL_PREFIX)) void pollSlot(alarm.name.slice(POLL_PREFIX.length));
});

chrome.tabs.onRemoved.addListener((tabId) => {
  void (async () => {
    const state = await ensureState();
    let changed = false;
    for (const slot of state.workers) {
      if (slot.tab_id === tabId) {
        slot.tab_id = null;
        slot.runtime_state = slot.ever_bound ? "TAB_MISSING" : "UNBOUND";
        slot.last_error = "Bound guard tab was closed.";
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
        const slot = slotById(state, message.workerId);
        const tab = await getTab(Number(message.tabId));
        if (!slot || !tab || !isChatGptUrl(tab.url || "")) {
          sendResponse({ ok: false, reason: "invalid_guard_or_tab" });
          return;
        }
        const owner = anotherSlotUsingTab(state, slot.worker_id, tab.id);
        if (owner) {
          sendResponse({ ok: false, reason: "tab_already_bound", owner: owner.worker_id });
          return;
        }
        await bindTab(slot, tab);
        await saveState(state);
        sendResponse({ ok: true, worker: slot });
        return;
      }
      if (message?.type === "SALAMANDA_UPDATE_WORKER") {
        const state = await ensureState();
        const slot = slotById(state, message.workerId);
        if (!slot) {
          sendResponse({ ok: false, reason: "unknown_guard" });
          return;
        }
        const patch = message.patch || {};
        if (typeof patch.enabled === "boolean") slot.enabled = patch.enabled;
        if (typeof patch.auto_rollover === "boolean") slot.auto_rollover = patch.auto_rollover;
        if (typeof patch.anchor_time === "string") {
          parseAnchor(patch.anchor_time);
          slot.anchor_time = patch.anchor_time;
        }
        if (Number.isFinite(Number(patch.interval_minutes)) && Number(patch.interval_minutes) >= 1) slot.interval_minutes = Number(patch.interval_minutes);
        await saveState(state);
        await scheduleSlot(slot.worker_id);
        sendResponse({ ok: true, worker: slot });
        return;
      }
      if (message?.type === "SALAMANDA_RUN_NOW") {
        const state = await ensureState();
        const slot = slotById(state, message.workerId);
        if (!slot) {
          sendResponse({ ok: false, reason: "unknown_guard" });
          return;
        }
        const scheduledTime = Date.now();
        await dispatchAttempt(slot.worker_id, `${slot.worker_id}:manual:${scheduledTime}`, scheduledTime, false);
        sendResponse({ ok: true });
        return;
      }
      if (message?.type === "SALAMANDA_REPLACE_TAB") {
        const state = await ensureState();
        const slot = slotById(state, message.workerId);
        if (!slot) {
          sendResponse({ ok: false, reason: "unknown_guard" });
          return;
        }
        const tab = await openReplacementTab(slot);
        await saveState(state);
        sendResponse({ ok: true, tabId: tab.id });
        return;
      }
      if (message?.type === "SALAMANDA_OPEN_ALL_UNBOUND") {
        const state = await ensureState();
        const opened = [];
        for (const slot of state.workers) {
          const existing = await getTab(slot.tab_id);
          if (existing) continue;
          const tab = await openReplacementTab(slot);
          opened.push({ workerId: slot.worker_id, tabId: tab.id });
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
