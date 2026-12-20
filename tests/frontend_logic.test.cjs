// 仅验证 JS 逻辑与接口处理。轻量 DOM 替身无法验证浏览器布局、媒体和下载。
// 在项目根目录运行 node tests/frontend_logic.test.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'static/app.js'), 'utf8');
const html = fs.readFileSync(path.join(root, 'static/index.html'), 'utf8');

class Element {
  constructor() {
    this.textContent = ''; this.hidden = false; this.disabled = false;
    this.value = ''; this.checked = false; this.style = {}; this.dataset = {};
    this.children = []; this.attributes = {}; this.open = false;
    this.validity = { badInput: false };
    const classes = new Set();
    this.classList = {
      add: (...names) => names.forEach((name) => classes.add(name)),
      remove: (...names) => names.forEach((name) => classes.delete(name)),
      toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
      contains: (name) => classes.has(name),
    };
  }
  setAttribute(key, value) { this.attributes[key] = value; }
  removeAttribute(key) { delete this.attributes[key]; }
  replaceChildren(...children) { this.children = children; }
  append(...children) { this.children.push(...children); }
  insertRow() { const row = new Element(); this.children.push(row); return row; }
  insertCell() { const cell = new Element(); this.children.push(cell); return cell; }
  addEventListener() {}
  getBoundingClientRect() { return { width: 600 }; }
  getContext() { return null; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() { this.focused = true; }
}

function harness({ live = false, responses = {}, file = false, storage = new Map() } = {}) {
  const elements = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map((match) => [match[1], new Element()]));
  const presets = [25, 45, 60].map((minutes) => Object.assign(new Element(), { dataset: { minutes: String(minutes) } }));
  const controls = Array.from({ length: 5 }, () => new Element());
  const close = new Element();
  const notice = new Element();
  elements.get('environment-notice').lastElementChild = notice;
  elements.get('sound-enabled').checked = false;
  let clock = 100000;
  const requests = [];
  const streams = [];
  const document = {
    getElementById(id) {
      if (!elements.has(id)) throw new Error(`Missing element ${id}`);
      return elements.get(id);
    },
    querySelectorAll(selector) {
      if (selector === '[data-minutes]') return presets;
      if (selector.includes('[data-event]')) return controls;
      return [];
    },
    querySelector() { return close; },
    createElement() { return new Element(); },
    createTextNode(value) { return value; },
  };
  const base = file ? 'file:///project/static/index.html' : 'http://localhost:5000/';
  const location = new URL(base + (live ? '?mode=live' : ''));
  const context = vm.createContext({
    document, location, URL, URLSearchParams, AbortController, console,
    localStorage: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
    performance: { now: () => clock },
    window: { devicePixelRatio: 1 },
    setTimeout: (callback, delay) => { if (delay < 1000) queueMicrotask(callback); return 1; },
    clearTimeout() {}, setInterval() {},
    EventSource: class {
      constructor(url) { this.url = url; streams.push(this); }
      close() { this.closed = true; }
    },
    fetch: async (url, options) => {
      requests.push({ url, ...options });
      const result = responses[url];
      if (result instanceof Error) throw result;
      return { ok: !result?.httpError, status: result?.httpError || 200, json: async () => result };
    },
  });
  const exposed = source.replace(/  init\(\);\s*\}\)\(\);\s*$/, `
    globalThis.fm = { state, initDemo, setDuration, startSession, stopSession, applyStatus,
      demoSample, normalizeSession, normalizeReport, timeText, validScore, dateText,
      loadHistory, toggleReading, openCalibration, calibrate, api, connectEvents,
      clearLiveRecovery, resetRecoveredSession };
  })();`);
  assert.notEqual(exposed, source, 'test seam must match source ending');
  vm.runInContext(exposed, context);
  return { fm: context.fm, el: (id) => elements.get(id), requests, streams, storage,
    advance: (seconds) => { clock += seconds * 1000; } };
}

const sample = (overrides = {}) => ({ focus_score: 85, event: null, remaining_sec: 100, mode: 'normal', ts: '2026-12-20T10:00:00Z', ...overrides });
const drain = () => new Promise((resolve) => setImmediate(resolve));

test('all literal element IDs used by JS exist exactly once in HTML', () => {
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]);
  assert.equal(new Set(ids).size, ids.length);
  for (const match of source.matchAll(/\$\("([^"]+)"\)/g)) assert.ok(ids.includes(match[1]), match[1]);
  assert.ok(!html.includes('https://'), 'page must have no remote assets');
});

test('JavaScript syntax compiles and timer handles boundaries', () => {
  new vm.Script(source);
  const { fm } = harness();
  assert.equal(fm.timeText(1500), '25:00');
  assert.equal(fm.timeText(10800), '180:00');
  assert.equal(fm.timeText(-5), '00:00');
  assert.equal(fm.timeText(1.2), '00:02');
});

test('demo initializes seven clearly isolated sample sessions', async () => {
  const { fm, storage, el, requests } = harness();
  fm.initDemo(); await fm.loadHistory();
  assert.equal(fm.state.history.length, 7);
  assert.equal(el('history-rows').children.length, 7);
  assert.equal(requests.length, 0);
  assert.ok(storage.has('focusmirror.demo.v1'));
  assert.ok(el('history-source').textContent.includes('示例'));
});

test('custom valid duration starts demo without backend requests', async () => {
  const { fm, el, requests } = harness();
  fm.initDemo(); el('custom-minutes').value = '3'; await fm.startSession();
  assert.equal(fm.state.active, true); assert.equal(fm.state.remaining, 180);
  assert.equal(el('timer').textContent, '03:00'); assert.equal(requests.length, 0);
});

test('invalid, fractional and out-of-range durations cannot start', async () => {
  for (const value of ['0', '181', '1.5', 'oops']) {
    const { fm, el } = harness(); fm.initDemo(); el('custom-minutes').value = value;
    await fm.startSession(); assert.equal(fm.state.active, false, value);
    assert.equal(el('custom-minutes').focused, true);
  }
});

test('duration is locked during an active session', async () => {
  const { fm } = harness(); fm.initDemo(); await fm.startSession();
  fm.setDuration(60); assert.equal(fm.state.duration, 25);
});

test('repeated start creates only one session', async () => {
  const { fm } = harness(); fm.initDemo(); await fm.startSession();
  const id = fm.state.sessionId; await fm.startSession(); assert.equal(fm.state.sessionId, id);
});

test('reading mode suppresses head-down reminders and counts', () => {
  const { fm, el } = harness(); fm.state.active = true;
  fm.state.lastBlink = 100000;
  el('state-overlay').hidden = true;
  fm.applyStatus(sample({ mode: 'reading', event: 'head_down' }));
  assert.equal(fm.state.counts.head_down, 0);
  assert.equal(el('reading-mode').checked, true);
  assert.equal(el('state-overlay').hidden, true);
  assert.equal(el('state-overlay').textContent, '');
});

test('normal head-down and blink events update counters', () => {
  const { fm } = harness(); fm.state.active = true;
  fm.applyStatus(sample({ event: 'head_down' })); fm.applyStatus(sample({ event: 'blink' }));
  assert.equal(fm.state.counts.head_down, 1); assert.equal(fm.state.counts.blink, 1);
});

test('sustained away counts once and normal sample resumes state', () => {
  const { fm } = harness(); fm.state.active = true;
  fm.applyStatus(sample({ event: 'away' })); fm.applyStatus(sample({ event: 'away' }));
  assert.equal(fm.state.counts.away, 1); assert.equal(fm.state.away, true);
  fm.applyStatus(sample()); assert.equal(fm.state.away, false);
});

test('malformed SSE samples do not change displayed countdown or counts', () => {
  const { fm } = harness(); fm.state.active = true; fm.state.remaining = 321;
  for (const bad of [sample({ event: 'unknown' }), sample({ focus_score: 101 }), sample({ remaining_sec: -1 }), sample({ ts: 'broken' }), sample({ mode: 'other' })]) fm.applyStatus(bad);
  assert.equal(fm.state.remaining, 321); assert.equal(fm.state.series.length, 0);
});

test('demo stop persists report and subsequent history can retrieve it', async () => {
  const { fm, el } = harness(); fm.initDemo(); await fm.startSession();
  fm.applyStatus(sample({ event: 'blink' })); await fm.stopSession();
  assert.equal(fm.state.active, false); assert.equal(fm.state.history.length, 8);
  assert.equal(el('report-dialog').open, true); assert.equal(el('report-blinks').textContent, 1);
  assert.ok(el('report-meta').textContent.includes('模拟会话'));
});

test('two-stage mock calibration completes without camera or backend', async () => {
  const { fm, el, requests } = harness(); fm.openCalibration();
  await fm.calibrate(); assert.equal(fm.state.calibrationPhase, 'close');
  await fm.calibrate(); assert.equal(fm.state.calibrated, true);
  assert.equal(el('calibration-status').textContent, '演示校准已完成');
  assert.equal(requests.length, 0);
});

test('session normalization tolerates documented id alias and missing optional fields', () => {
  const { fm } = harness();
  assert.equal(fm.normalizeSession({ session_id: 9 }).id, 9);
  assert.equal(fm.normalizeSession({ id: 9 }).avg_score, null);
  assert.equal(fm.normalizeSession({ id: '<script>' }), null);
});

test('report normalization filters malformed samples and event types', () => {
  const { fm } = harness();
  const result = fm.normalizeReport({ avg_score: 90, score_series: [{ t: 1, score: 90 }, { t: -1, score: 90 }, { t: 2, score: 999 }], events: [{ type: 'blink' }, { type: 'unknown' }] }, 4);
  assert.equal(result.score_series.length, 1); assert.equal(result.events.length, 1);
  assert.throws(() => fm.normalizeReport({}, 1));
});

test('live mode refuses start until SSE is connected', async () => {
  const { fm, requests } = harness({ live: true }); await fm.startSession();
  assert.equal(fm.state.active, false); assert.equal(requests.length, 0);
});

test('live start sends configured duration, persists id, does not synthesize score', async () => {
  const { fm, el, requests, storage } = harness({ live: true, responses: { '/api/session/start': { session_id: 42, started_at: '2026-12-20T10:00:00Z' } } });
  fm.state.connected = true; el('custom-minutes').value = '45'; await fm.startSession();
  assert.equal(JSON.parse(requests[0].body).duration_min, 45);
  assert.equal(fm.state.sessionId, 42); assert.equal(fm.state.score, null);
  assert.ok(storage.has('focusmirror.live-session.v1'));
});

test('live timer follows SSE remaining_sec even for a non-default duration', () => {
  const { fm, el } = harness({ live: true }); fm.state.active = true; fm.state.duration = 60;
  fm.applyStatus(sample({ remaining_sec: 3540 })); assert.equal(el('timer').textContent, '59:00');
});

test('mode request failure rolls back checkbox', async () => {
  const { fm, el } = harness({ live: true, responses: { '/api/mode': { httpError: 500, error: 'mode failed' } } });
  el('reading-mode').checked = true; await fm.toggleReading();
  assert.equal(fm.state.reading, false); assert.equal(el('reading-mode').checked, false);
});

test('failed automatic stop is not retried for every zero SSE sample', async () => {
  const { fm, requests } = harness({ live: true, responses: { '/api/session/stop': { httpError: 500, error: 'failed' } } });
  fm.state.active = true; fm.applyStatus(sample({ remaining_sec: 0 })); await drain();
  fm.applyStatus(sample({ remaining_sec: 0 })); await drain();
  assert.equal(requests.length, 1); assert.equal(fm.state.active, true);
});

test('live stop uses bodyless POST and clears recovery only on success', async () => {
  const { fm, requests, storage } = harness({ live: true, responses: {
    '/api/session/stop': { ended_at: '2026-12-20T10:25:00Z', avg_score: 90, summary: {} },
    '/api/history': [], '/api/report/42': { avg_score: 90, score_series: [], events: [] },
  } });
  storage.set('focusmirror.live-session.v1', '{}'); fm.state.active = true; fm.state.sessionId = 42;
  await fm.stopSession(); assert.equal(requests[0].method, 'POST'); assert.equal(requests[0].body, undefined);
  assert.equal(storage.has('focusmirror.live-session.v1'), false); assert.equal(fm.state.active, false);
});

test('file opened in live mode gives an error without network fallback', async () => {
  const { fm, requests } = harness({ live: true, file: true });
  await assert.rejects(() => fm.api('/api/history'), /Flask/); assert.equal(requests.length, 0);
});

test('SSE reconnect status does not turn real mode into demo', () => {
  const { fm, streams, el } = harness({ live: true }); fm.connectEvents();
  assert.equal(streams.length, 1); streams[0].onopen(); assert.equal(fm.state.connected, true);
  streams[0].onerror(); assert.equal(fm.state.connected, false);
  assert.ok(el('connection-status').children.includes('连接中断 · 自动重连'));
});

test('number input in badInput state cannot fall back to a preset silently', async () => {
  const { fm, el } = harness(); fm.initDemo();
  el('custom-minutes').value = ''; el('custom-minutes').validity.badInput = true;
  await fm.startSession(); assert.equal(fm.state.active, false);
});

test('history reconciles recovered session already ended on backend', async () => {
  const { fm, storage, el } = harness({ live: true, responses: { '/api/history': [
    { id: 42, started_at: '2026-12-20T10:00:00Z', ended_at: '2026-12-20T10:25:00Z', duration_min: 25, avg_score: 90 },
  ] } });
  fm.state.recovered = true; fm.state.active = true; fm.state.sessionId = 42;
  storage.set('focusmirror.live-session.v1', '{}'); await fm.loadHistory();
  assert.equal(fm.state.active, false); assert.equal(storage.has('focusmirror.live-session.v1'), false);
  assert.equal(el('reset-local-session').hidden, true);
});

test('manual recovery reset does not send backend requests', () => {
  const { fm, requests, storage } = harness({ live: true });
  fm.state.active = true; fm.state.recovered = true; storage.set('focusmirror.live-session.v1', '{}');
  fm.resetRecoveredSession('reset'); assert.equal(fm.state.active, false);
  assert.equal(fm.state.recovered, false); assert.equal(requests.length, 0);
});

test('SSE reconnect replaces and closes previous connection', () => {
  const { fm, streams } = harness({ live: true });
  fm.connectEvents(); fm.connectEvents();
  assert.equal(streams.length, 2); assert.equal(streams[0].closed, true);
});

test('asset loader resolves direct file and Flask root without changing SVG fragment references', () => {
  const code = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  assert.ok(!html.includes('<base'));
  for (const [url, expected] of [
    ['file:///project/static/index.html', './'],
    ['http://localhost:5000/', '/static/'],
    ['http://localhost:5000/static/index.html', './'],
  ]) {
    const head = [], body = [];
    let onReady;
    vm.runInNewContext(code, { location: new URL(url), document: {
      createElement: () => ({}), head: { append: (el) => head.push(el) },
      body: { append: (el) => body.push(el) },
      addEventListener: (event, callback) => { assert.equal(event, 'DOMContentLoaded'); onReady = callback; },
    } });
    assert.equal(head[0].href, expected + 'style.css', url);
    assert.equal(body.length, 0);
    onReady(); assert.equal(body[0].src, expected + 'app.js', url);
  }
});
