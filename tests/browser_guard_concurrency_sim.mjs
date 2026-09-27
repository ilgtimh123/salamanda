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
let stored = {};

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
      async get(key) {
        // Deliberate latency widens the stale read-modify-write window. The
        // production serializer must make this harmless.
        await sleep(12);
        return { [key]: clone(stored[key]) };
      },
      async set(obj) {
        await sleep(12);
        stored = { ...stored, ...clone(obj) };
      }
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
    async get() { throw new Error('no tab'); },
    async update(id, patch) { return { id, url: 'https://chatgpt.com/', ...patch }; },
    async create({ url }) { return { id: 999, url, discarded: false }; },
    async reload() {},
    async sendMessage() { return { ok: false, reason: 'not_used' }; }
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

await waitFor(() => stored.salamanda_worker_controller_v1?.workers?.length === 10);
assert.equal(typeof events.message, 'function', 'runtime message listener must be registered');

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

// Fire two independent guard updates at exactly the same time. With the old
// shared-blob implementation (no operation serializer), both callbacks can
// read the same snapshot and the later save erases the first worker update.
const [a, b] = await Promise.all([
  send({ type: 'SALAMANDA_UPDATE_WORKER', workerId: 'W00', patch: { anchor_time: '01:01', interval_minutes: 61 } }),
  send({ type: 'SALAMANDA_UPDATE_WORKER', workerId: 'W06', patch: { anchor_time: '02:02', interval_minutes: 62 } })
]);
assert.equal(a.ok, true);
assert.equal(b.ok, true);

const state = stored.salamanda_worker_controller_v1;
const w00 = state.workers.find((w) => w.worker_id === 'W00');
const w06 = state.workers.find((w) => w.worker_id === 'W06');
assert.equal(w00.anchor_time, '01:01');
assert.equal(w00.interval_minutes, 61);
assert.equal(w06.anchor_time, '02:02');
assert.equal(w06.interval_minutes, 62);

// Retry/poll alarms must never request Chrome's sub-30-second one-shot window.
const delayMatches = [...source.matchAll(/const (?:MIN_ALARM_DELAY_MS|RETRY_DELAY_MS|POLL_DELAY_MS|POLL_RUNNING_MS) = ([^;]+);/g)];
assert.ok(source.includes('const MIN_ALARM_DELAY_MS = 30_000;'));
assert.ok(source.includes('Math.max(MIN_ALARM_DELAY_MS'));
assert.ok(delayMatches.length >= 4);

console.log('browser guard concurrency simulation: PASS');
