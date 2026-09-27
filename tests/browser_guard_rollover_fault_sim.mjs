import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import { webcrypto } from 'node:crypto';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');
const EXT = path.join(ROOT, 'extensions', 'salamanda-worker-controller');
const source = await fs.readFile(path.join(EXT, 'service_worker.js'), 'utf8');
const defaults = JSON.parse(await fs.readFile(path.join(EXT, 'workers.json'), 'utf8'));

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const clone = (value) => value == null ? value : structuredClone(value);
const events = {};
const alarms = new Map();
const tabs = new Map([
  [1, { id: 1, url: 'https://chatgpt.com/c/old-limit', discarded: false }],
  [3, { id: 3, url: 'https://chatgpt.com/c/auth-gate', discarded: false }],
  [4, { id: 4, url: 'https://chatgpt.com/c/missing-composer', discarded: false }]
]);
let nextTabId = 100;
let stored = {};
const createdTabs = [];

function event(name) {
  return { addListener(fn) { events[name] = fn; } };
}

const chrome = {
  runtime: {
    getURL: (name) => `chrome-extension://test/${name}`,
    onInstalled: event('installed'),
    onStartup: event('startup'),
    onMessage: event('message')
  },
  storage: {
    local: {
      async get(key) { return { [key]: clone(stored[key]) }; },
      async set(obj) { stored = { ...stored, ...clone(obj) }; }
    }
  },
  alarms: {
    onAlarm: event('alarm'),
    async create(name, info) { alarms.set(name, clone(info)); },
    async clear(name) { return alarms.delete(name); },
    async getAll() { return [...alarms].map(([name, info]) => ({ name, ...clone(info) })); }
  },
  tabs: {
    onRemoved: event('tabRemoved'),
    async get(id) {
      if (!tabs.has(id)) throw new Error(`tab ${id} missing`);
      return clone(tabs.get(id));
    },
    async update(id, patch) {
      const current = tabs.get(id) || { id, url: 'https://chatgpt.com/' };
      const updated = { ...current, ...clone(patch) };
      tabs.set(id, updated);
      return clone(updated);
    },
    async create({ url }) {
      const tab = { id: nextTabId++, url, discarded: false };
      tabs.set(tab.id, tab);
      createdTabs.push(tab.id);
      return clone(tab);
    },
    async reload() {},
    async sendMessage(tabId, message) {
      if (message.type === 'SALAMANDA_DISPATCH_PROMPT') {
        if (tabId === 1) {
          return { ok: false, reason: 'conversation_limit', conversationUrl: tabs.get(tabId).url };
        }
        if (tabId === 3) {
          return { ok: false, reason: 'auth_required', conversationUrl: tabs.get(tabId).url };
        }
        if (tabId === 4) {
          return { ok: false, reason: 'composer_missing', conversationUrl: tabs.get(tabId).url };
        }
        if (createdTabs.includes(tabId)) {
          return {
            ok: true,
            submitted: true,
            generating: false,
            conversationUrl: `https://chatgpt.com/c/replacement-${tabId}`
          };
        }
      }
      if (message.type === 'SALAMANDA_GET_STATUS') {
        return {
          ok: true,
          generating: false,
          nonceSeen: true,
          responseAfterNonce: true,
          conversationUrl: tabs.get(tabId)?.url || 'https://chatgpt.com/'
        };
      }
      return { ok: false, reason: 'unexpected_message' };
    }
  },
  scripting: { async executeScript() {} }
};

const context = vm.createContext({
  chrome,
  crypto: webcrypto,
  fetch: async (url) => {
    if (!String(url).endsWith('/workers.json')) throw new Error(`unexpected fetch ${url}`);
    return { ok: true, async json() { return clone(defaults); } };
  },
  Intl,
  Date,
  Math,
  Number,
  String,
  Array,
  Map,
  Promise,
  console,
  setTimeout,
  clearTimeout,
  structuredClone
});
vm.runInContext(source, context, { filename: 'service_worker.js' });

async function waitFor(predicate, timeoutMs = 3000) {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    if (await predicate()) return;
    await sleep(10);
  }
  throw new Error('timeout waiting for condition');
}

function worker(id) {
  return stored.salamanda_worker_controller_v1?.workers?.find((w) => w.worker_id === id);
}

function send(message) {
  return new Promise((resolve, reject) => {
    let responded = false;
    const keepAlive = events.message(message, {}, (response) => {
      responded = true;
      resolve(response);
    });
    if (keepAlive !== true) reject(new Error('listener did not keep channel alive'));
    setTimeout(() => {
      if (!responded) reject(new Error(`no response for ${message.type}`));
    }, 3000);
  });
}

await waitFor(() => stored.salamanda_worker_controller_v1?.workers?.length === 10);
assert.equal(typeof events.alarm, 'function');

// Explicit conversation-limit is the only missing-composer class allowed to
// create a replacement chat. The pending nonce must survive the rollover.
assert.equal((await send({ type: 'SALAMANDA_BIND_TAB', workerId: 'W00', tabId: 1 })).ok, true);
assert.equal((await send({ type: 'SALAMANDA_RUN_NOW', workerId: 'W00' })).ok, true);
await waitFor(() => worker('W00')?.tab_id === 100 && worker('W00')?.pending?.rollover_count === 1);
const nonceBeforeRetry = worker('W00').pending.nonce;
assert.equal(createdTabs.length, 1);
assert.equal(worker('W00').runtime_state, 'WAKING');
assert.ok(alarms.has('retry:W00'));

events.alarm({ name: 'retry:W00', scheduledTime: Date.now() });
await waitFor(() => worker('W00')?.pending?.status === 'SUBMITTED');
assert.equal(worker('W00').pending.nonce, nonceBeforeRetry, 'rollover must preserve dispatch identity');
assert.equal(worker('W00').tab_id, 100);
assert.equal(createdTabs.length, 1, 'retry must not create a second replacement chat');

// Authentication gates are human-action waits, never rollover/retry loops.
assert.equal((await send({ type: 'SALAMANDA_BIND_TAB', workerId: 'W06', tabId: 3 })).ok, true);
assert.equal((await send({ type: 'SALAMANDA_RUN_NOW', workerId: 'W06' })).ok, true);
await waitFor(() => worker('W06')?.runtime_state === 'WAITING_USER');
assert.equal(worker('W06').pending.status, 'AUTH_REQUIRED');
assert.equal(worker('W06').tab_id, 3);
assert.equal(createdTabs.length, 1);
assert.ok(!alarms.has('retry:W06'));

// Unclassified composer loss fails closed to VERIFY and cannot destroy the
// original context by opportunistically opening a new chat.
assert.equal((await send({ type: 'SALAMANDA_BIND_TAB', workerId: 'W12', tabId: 4 })).ok, true);
assert.equal((await send({ type: 'SALAMANDA_RUN_NOW', workerId: 'W12' })).ok, true);
await waitFor(() => worker('W12')?.runtime_state === 'VERIFY');
assert.equal(worker('W12').pending.status, 'VERIFY');
assert.equal(worker('W12').tab_id, 4);
assert.equal(createdTabs.length, 1);
assert.ok(!alarms.has('retry:W12'));

console.log('browser guard rollover fault simulation: PASS');
