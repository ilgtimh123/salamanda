import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { webcrypto } from "node:crypto";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..");
const EXT = path.join(ROOT, "extensions", "salamanda-worker-controller");
const serviceWorkerSource = fs.readFileSync(path.join(EXT, "service_worker.js"), "utf8");
const workerDefaults = JSON.parse(fs.readFileSync(path.join(EXT, "workers.json"), "utf8"));
const STORAGE_KEY = "salamanda_worker_controller_v1";

const clone = (value) => value == null ? value : structuredClone(value);
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
async function settle(rounds = 8) { for (let i = 0; i < rounds; i += 1) await tick(); }

function eventHook() {
  const listeners = [];
  return {
    listeners,
    addListener(fn) { listeners.push(fn); },
    fire(...args) { for (const fn of listeners) fn(...args); }
  };
}

class Harness {
  constructor(initialStorage = {}) {
    this.storage = clone(initialStorage);
    this.alarms = new Map();
    this.tabs = new Map();
    this.tabBehaviors = new Map();
    this.sendCounts = new Map();
    this.reloadCounts = new Map();
    this.injectCounts = new Map();
    this.nextTabId = 1000;
    this.createdTabs = [];
    this.onAlarm = eventHook();
    this.onRemoved = eventHook();
    this.onInstalled = eventHook();
    this.onStartup = eventHook();
    this.onMessage = eventHook();

    this.chrome = {
      storage: {
        local: {
          get: async (key) => {
            if (typeof key === "string") return { [key]: clone(this.storage[key]) };
            return clone(this.storage);
          },
          set: async (obj) => Object.assign(this.storage, clone(obj))
        }
      },
      alarms: {
        create: async (name, info) => { this.alarms.set(name, { name, ...clone(info) }); },
        clear: async (name) => this.alarms.delete(name),
        getAll: async () => [...this.alarms.values()].map(clone),
        onAlarm: this.onAlarm
      },
      runtime: {
        getURL: (file) => `chrome-extension://sim/${file}`,
        onInstalled: this.onInstalled,
        onStartup: this.onStartup,
        onMessage: this.onMessage
      },
      tabs: {
        get: async (id) => {
          const tab = this.tabs.get(id);
          if (!tab) throw new Error(`No tab ${id}`);
          return clone(tab);
        },
        update: async (id, patch) => {
          const tab = this.tabs.get(id);
          if (!tab) throw new Error(`No tab ${id}`);
          Object.assign(tab, clone(patch));
          return clone(tab);
        },
        create: async (info) => {
          const id = this.nextTabId++;
          const tab = { id, url: info.url, active: Boolean(info.active), discarded: false, autoDiscardable: true };
          this.tabs.set(id, tab);
          this.createdTabs.push(id);
          return clone(tab);
        },
        reload: async (id) => {
          const tab = this.tabs.get(id);
          if (!tab) throw new Error(`No tab ${id}`);
          tab.discarded = false;
          this.reloadCounts.set(id, (this.reloadCounts.get(id) || 0) + 1);
        },
        sendMessage: async (id, message) => {
          this.sendCounts.set(id, (this.sendCounts.get(id) || 0) + 1);
          const behavior = this.tabBehaviors.get(id);
          if (!behavior) throw new Error(`No receiver for tab ${id}`);
          return await behavior(message, this);
        },
        onRemoved: this.onRemoved
      },
      scripting: {
        executeScript: async ({ target }) => {
          const id = target.tabId;
          this.injectCounts.set(id, (this.injectCounts.get(id) || 0) + 1);
          if (!this.tabs.has(id)) throw new Error(`Cannot inject tab ${id}`);
          return [];
        }
      }
    };

    const context = {
      chrome: this.chrome,
      console,
      crypto: webcrypto,
      structuredClone,
      setTimeout,
      clearTimeout,
      Intl,
      Date,
      fetch: async (url) => {
        if (!String(url).endsWith("workers.json")) throw new Error(`Unexpected fetch ${url}`);
        return { ok: true, status: 200, json: async () => clone(workerDefaults) };
      }
    };
    context.globalThis = context;
    this.context = vm.createContext(context);
    vm.runInContext(serviceWorkerSource, this.context, { filename: "service_worker.js" });
  }

  addTab(id, url = "https://chatgpt.com/c/sim", extra = {}) {
    this.tabs.set(id, { id, url, active: false, discarded: false, autoDiscardable: true, ...extra });
  }

  behavior(id, fn) { this.tabBehaviors.set(id, fn); }

  state() { return clone(this.storage[STORAGE_KEY]); }

  worker(id) { return this.state().workers.find((worker) => worker.worker_id === id); }

  async message(message) {
    assert.equal(this.onMessage.listeners.length, 1, "service worker should register one runtime message listener");
    return await new Promise((resolve, reject) => {
      let resolved = false;
      const sendResponse = (response) => { resolved = true; resolve(clone(response)); };
      try {
        const keepAlive = this.onMessage.listeners[0](clone(message), {}, sendResponse);
        if (keepAlive !== true && !resolved) reject(new Error("message listener did not keep async channel alive"));
      } catch (error) { reject(error); }
      setTimeout(() => { if (!resolved) reject(new Error(`Timed out: ${message.type}`)); }, 1000);
    });
  }

  async fireAlarm(name, scheduledTime = Date.now()) {
    assert.equal(this.onAlarm.listeners.length, 1, "service worker should register one alarm listener");
    this.onAlarm.fire({ name, scheduledTime });
    await settle();
  }

  async removeTab(id) {
    this.tabs.delete(id);
    this.onRemoved.fire(id, { isWindowClosing: false });
    await settle();
  }
}

function submitted(generating = true) {
  return async (message) => {
    if (message.type === "SALAMANDA_DISPATCH_PROMPT") {
      return { ok: true, submitted: true, generating, conversationUrl: "https://chatgpt.com/c/sim" };
    }
    if (message.type === "SALAMANDA_GET_STATUS") {
      return { ok: true, generating: false, nonceSeen: true, responseAfterNonce: true, conversationUrl: "https://chatgpt.com/c/sim" };
    }
    throw new Error(`Unexpected message ${message.type}`);
  };
}

async function bind(h, workerId, tabId) {
  const result = await h.message({ type: "SALAMANDA_BIND_TAB", workerId, tabId });
  assert.equal(result.ok, true, `bind ${workerId}`);
}

async function run() {
  const h = new Harness();
  await settle();

  // 1. Boot creates exactly ten independent dispatch alarms.
  assert.equal(h.state().workers.length, 10);
  const dispatchNames = [...h.alarms.keys()].filter((name) => name.startsWith("dispatch:"));
  assert.equal(dispatchNames.length, 10);
  assert.equal(new Set(dispatchNames).size, 10);
  for (const id of ["W00","W06","W12","W18","W24","W30","W36","W42","W48","W54"]) {
    assert(h.alarms.has(`dispatch:${id}`), `missing alarm for ${id}`);
  }

  // 2. Bind ten distinct tabs, and reject double ownership.
  const ids = h.state().workers.map((worker) => worker.worker_id);
  for (let index = 0; index < ids.length; index += 1) {
    const tabId = 200 + index;
    h.addTab(tabId, `https://chatgpt.com/c/${ids[index]}`);
    h.behavior(tabId, submitted(true));
    await bind(h, ids[index], tabId);
  }
  const duplicate = await h.message({ type: "SALAMANDA_BIND_TAB", workerId: "W06", tabId: 200 });
  assert.deepEqual(duplicate, { ok: false, reason: "tab_already_bound", owner: "W00" });

  // 3. Happy path: one wake, generation, one completed response.
  await h.message({ type: "SALAMANDA_RUN_NOW", workerId: "W00" });
  let w = h.worker("W00");
  assert.equal(w.runtime_state, "RUNNING");
  assert.equal(w.pending.status, "SUBMITTED");
  const happyNonce = w.pending.nonce;
  assert(h.alarms.has("poll:W00"));
  await h.fireAlarm("poll:W00");
  w = h.worker("W00");
  assert.equal(w.runtime_state, "IDLE");
  assert.equal(w.pending.status, "OBSERVED_COMPLETE");
  assert.equal(w.pending.nonce, happyNonce);

  // 4. A second worker can execute independently without mutating W00 identity.
  const w00Slot = h.worker("W00").last_slot_key;
  await h.message({ type: "SALAMANDA_RUN_NOW", workerId: "W06" });
  assert.equal(h.worker("W06").runtime_state, "RUNNING");
  assert.equal(h.worker("W00").last_slot_key, w00Slot);

  // 5. Existing generation and user draft are fail-closed, not spammed/overwritten.
  h.behavior(202, async () => ({ ok: false, reason: "busy", generating: true }));
  await h.message({ type: "SALAMANDA_RUN_NOW", workerId: "W12" });
  assert.equal(h.worker("W12").runtime_state, "EXTERNAL_BUSY");
  assert.equal(h.worker("W12").pending.status, "SKIPPED_BUSY");

  h.behavior(203, async () => ({ ok: false, reason: "composer_not_empty", detail: "draft" }));
  await h.message({ type: "SALAMANDA_RUN_NOW", workerId: "W18" });
  assert.equal(h.worker("W18").runtime_state, "WAITING_USER");
  assert.equal(h.worker("W18").pending.status, "BLOCKED_USER_DRAFT");

  // 6. Discarded tab is reloaded and same pending nonce is retried.
  const discardTab = 204;
  h.tabs.get(discardTab).discarded = true;
  await h.message({ type: "SALAMANDA_RUN_NOW", workerId: "W24" });
  const discardPending = h.worker("W24").pending.nonce;
  assert.equal(h.worker("W24").runtime_state, "WAKING");
  assert.equal(h.reloadCounts.get(discardTab), 1);
  assert(h.alarms.has("retry:W24"));
  h.behavior(discardTab, submitted(true));
  await h.fireAlarm("retry:W24");
  assert.equal(h.worker("W24").pending.nonce, discardPending);
  assert.equal(h.worker("W24").runtime_state, "RUNNING");

  // 7. Closed bound tab rolls over once and preserves dispatch identity.
  await h.removeTab(205);
  await h.message({ type: "SALAMANDA_RUN_NOW", workerId: "W30" });
  let rollover = h.worker("W30");
  assert.equal(rollover.runtime_state, "WAKING");
  assert.equal(rollover.pending.rollover_count, 1);
  const rolloverNonce = rollover.pending.nonce;
  const replacementTab = rollover.tab_id;
  assert(h.createdTabs.includes(replacementTab));
  h.behavior(replacementTab, submitted(true));
  await h.fireAlarm("retry:W30");
  rollover = h.worker("W30");
  assert.equal(rollover.pending.nonce, rolloverNonce);
  assert.equal(rollover.runtime_state, "RUNNING");

  // 8. Missing content-script receiver is injected once, then dispatch succeeds.
  let first = true;
  h.behavior(206, async (message) => {
    if (first) { first = false; throw new Error("Receiving end does not exist"); }
    return submitted(true)(message);
  });
  await h.message({ type: "SALAMANDA_RUN_NOW", workerId: "W36" });
  assert.equal(h.injectCounts.get(206), 1);
  assert.equal(h.worker("W36").runtime_state, "RUNNING");

  // 9. Same slot is idempotent; next slot while active is skipped without a second send.
  const before = h.sendCounts.get(206) || 0;
  const fixed = Date.now();
  await h.context.dispatchAttempt("W36", "W36:fixed", fixed, false);
  const afterFirst = h.sendCounts.get(206) || 0;
  await h.context.dispatchAttempt("W36", "W36:fixed", fixed, false);
  assert.equal(h.sendCounts.get(206) || 0, afterFirst);
  assert(afterFirst >= before);
  await h.context.dispatchAttempt("W36", "W36:next-slot", fixed + 60_000, false);
  assert.equal(h.sendCounts.get(206) || 0, afterFirst, "active worker must not receive overlapping wake");
  assert.equal(h.worker("W36").last_slot_key, "W36:next-slot");

  // 10. Browser/service-worker restart rebuilds poll alarm from durable pending state.
  const persisted = clone(h.storage);
  const restarted = new Harness(persisted);
  await settle();
  const restartedW36 = restarted.worker("W36");
  assert.equal(restartedW36.pending.nonce, h.worker("W36").pending.nonce);
  assert(restarted.alarms.has("poll:W36"), "RUNNING/SUBMITTED worker must regain poll alarm after restart");
  assert.equal([...restarted.alarms.keys()].filter((name) => name.startsWith("dispatch:")).length, 10);

  // 11. Rollover is bounded: if the replacement disappears before retry, stop at WAITING_USER.
  await h.removeTab(207);
  await h.message({ type: "SALAMANDA_RUN_NOW", workerId: "W42" });
  const boundedReplacement = h.worker("W42").tab_id;
  await h.removeTab(boundedReplacement);
  await h.fireAlarm("retry:W42");
  assert.equal(h.worker("W42").runtime_state, "WAITING_USER");
  assert.equal(h.worker("W42").pending.status, "FAILED");
  assert.equal(h.worker("W42").pending.rollover_count, 1);

  // 12. One worker's custom schedule does not rewrite another worker's schedule.
  const oldW54 = h.worker("W54").next_run_at;
  const update = await h.message({
    type: "SALAMANDA_UPDATE_WORKER",
    workerId: "W48",
    patch: { anchor_time: "00:49", interval_minutes: 73, enabled: true }
  });
  assert.equal(update.ok, true);
  assert.equal(h.worker("W48").anchor_time, "00:49");
  assert.equal(h.worker("W48").interval_minutes, 73);
  assert.equal(h.worker("W54").next_run_at, oldW54);
  assert(h.alarms.has("dispatch:W48"));
  assert(h.alarms.has("dispatch:W54"));

  console.log("browser-worker-controller runtime simulation: PASS");
  console.log(JSON.stringify({
    workers: h.state().workers.length,
    dispatch_alarms: [...h.alarms.keys()].filter((name) => name.startsWith("dispatch:")).length,
    recovery_cases: ["discard", "closed-tab-rollover", "content-script-reinject", "restart", "bounded-rollover"],
    concurrency_cases: ["independent-workers", "duplicate-slot", "active-slot-skip", "exclusive-tab-ownership"],
    safety_cases: ["external-busy", "user-draft"]
  }, null, 2));
}

run().catch((error) => {
  console.error("browser-worker-controller runtime simulation: FAIL");
  console.error(error?.stack || error);
  process.exitCode = 1;
});
