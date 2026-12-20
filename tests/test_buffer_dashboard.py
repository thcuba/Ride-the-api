# ruff: noqa: E501 ? embedded JavaScript fixtures keep their lines intact.
"""The open dashboard buffer list shows current traffic, newest first, with timestamps."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BUFFER_JS = REPO_ROOT / "webui" / "static" / "js" / "dashboard" / "buffer.js"
DEVICES_JS = REPO_ROOT / "webui" / "static" / "js" / "dashboard" / "devices.js"


def _run_script(script: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", check=False
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _buffer_harness(body: str) -> str:
    return (
        r"""
const window = globalThis;
const elements = new Map();
function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function escapeJs(s) { return String(s).replace(/\\/g, '\\\\').replace(/'/g, "\\'"); }
function showToast() {}

function makeElement(id) {
  const classes = new Set();
  const attrs = new Map();
  const node = {
    id, _html: '', textContent: '', checked: false, scrollTop: 0, scrollHeight: 0,
    _attrs: attrs, _focused: false,
    classList: {
      add(c) { classes.add(c); },
      contains(c) { return classes.has(c); },
      toggle(c) { if (classes.has(c)) { classes.delete(c); return false; } classes.add(c); return true; },
    },
    get innerHTML() { return node._html; },
    set innerHTML(html) {
      node._html = html;
      for (const [key, child] of [...elements]) {
        if (child._parentList === id) elements.delete(key);
      }
      for (const match of html.matchAll(/id="(buf-(?:chk|entry|detail)-[^"]+)"/g)) {
        const child = makeElement(match[1]);
        child._parentList = id;
        elements.set(match[1], child);
      }
    },
    querySelectorAll(selector) {
      const children = [...elements.values()].filter(x => x._parentList === id);
      if (selector === '.buffer-entry input[type="checkbox"]') return children.filter(x => x.id.startsWith('buf-chk-'));
      if (selector === '.buffer-entry-detail.open') return children.filter(x => x.id.startsWith('buf-detail-') && x.classList.contains('open'));
      if (selector === '.buffer-entry') return children.filter(x => x.id.startsWith('buf-entry-'));
      return [];
    },
    querySelector(selector) {
      if (selector === 'input[type="checkbox"]' && node.id.startsWith('buf-entry-')) {
        return elements.get(node.id.replace('buf-entry-', 'buf-chk-')) || null;
      }
      return null;
    },
    contains(child) { return !!child && child._parentList === id; },
    setAttribute(k, v) { attrs.set(k, v); },
    focus() { node._focused = true; document.activeElement = node; },
  };
  elements.set(id, node);
  return node;
}
const document = { activeElement: null, getElementById(id) { return elements.get(id) || null; } };
function setupDevice(deviceId) {
  for (const prefix of ['buffer-list-', 'buf-count-', 'preview-btn-', 'send-btn-', 'details',
    'stat-total-', 'stat-buffer-', 'stat-flushes-', 'stat-templates-', 'select-all-buf-']) {
    makeElement(prefix + deviceId);
  }
  return document.getElementById('buffer-list-' + deviceId);
}
function entry(id, ts, method = 'get_properties', path = '/v1/robot') {
  return { id, size: 1024, pair: { timestamp: ts, method, path, response_status: 200, request_body: '{"id":1}', response_body: '{"ok":true}' } };
}
function assert(cond, msg) { if (!cond) throw new Error(msg); }
"""
        + BUFFER_JS.read_text(encoding="utf-8")
        + "\n"
        + body
    )


def test_buffer_entries_show_pair_timestamp_newest_first():
    body = r"""
(async () => {
  const list = setupDevice('d1');
  const fixtures = [
    entry(1, '2026-12-20T17:34:39.395841+00:00', 'GET', '/old'),
    entry(2, '2026-12-20T18:54:39.596891+00:00', 'POST', '/newest'),
    entry(3, '2026-12-20T18:40:00+00:00', 'POST', '/middle'),
    { id: 4, size: 512, pair: { timestamp: 'not-a-date', method: 'GET', path: '/invalid' } },
    { id: 5, size: 512, pair: { method: 'GET', path: '/missing' } },
  ];
  const originalOrder = fixtures.map(e => e.id);
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ entries: fixtures, total_size_bytes: 4096 }) });
  await loadBufferEntries('d1');
  const html = list.innerHTML;
  const ids = [...html.matchAll(/id="buf-entry-d1-(\d+)"/g)].map(m => Number(m[1]));
  assert(JSON.stringify(ids) === JSON.stringify([2, 3, 1, 5, 4]), 'Expected newest-first, invalid dates last: ' + JSON.stringify(ids));
  assert(JSON.stringify(fixtures.map(e => e.id)) === JSON.stringify(originalOrder), 'Response entry order must not be mutated');
  const cards = html.split('<div class="buffer-entry"').slice(1);
  const summary = card => card.match(/<div class="be-summary">([\s\S]*?)<\/div>/)[1];
  for (const [index, fixtureIndex] of [1, 2, 0].entries()) {
    const ts = new Date(fixtures[fixtureIndex].pair.timestamp).toLocaleString();
    assert(summary(cards[index]).includes(escapeHtml(ts)), 'Timestamp missing or wrong in card ' + index);
  }
  assert(!summary(cards[3]).includes('Invalid Date') && !summary(cards[4]).includes('Invalid Date'), 'Invalid timestamps must not render');
  assert(document.getElementById('buf-count-d1').textContent === '5 entries (4.0 KB)', 'Incorrect count/size label');
  console.log(JSON.stringify({ ok: true }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    assert _run_script(_buffer_harness(body))["ok"] is True


def test_background_refresh_shows_new_entry_and_preserves_operator_state():
    body = r"""
(async () => {
  const list = setupDevice('d1');
  const entries = [
    entry(1, '2026-12-20T17:34:39+00:00', 'GET', '/one'),
    entry(2, '2026-12-20T18:00:39+00:00', 'GET', '/two'),
  ];
  let payload = { entries, total_size_bytes: 2048 };
  globalThis.fetch = async () => ({ ok: true, json: async () => JSON.parse(JSON.stringify(payload)) });
  await loadBufferEntries('d1');
  document.getElementById('buf-chk-d1-1').checked = true;
  updateSelectedCount('d1');
  document.getElementById('buf-detail-d1-2').classList.add('open');
  document.getElementById('buf-entry-d1-2').setAttribute('aria-expanded', 'true');
  const active = document.getElementById('buf-entry-d1-2');
  document.activeElement = active;
  list.scrollTop = 40;
  list.scrollHeight = 400;

  entries.push(entry(3, '2026-12-20T19:10:00+00:00', 'POST', '/three'));
  payload = { entries, total_size_bytes: 3072 };
  await loadBufferEntries('d1', { background: true });
  const html = list.innerHTML;
  const ids = [...html.matchAll(/id="buf-entry-d1-(\d+)"/g)].map(m => Number(m[1]));
  assert(JSON.stringify(ids) === JSON.stringify([3, 2, 1]), 'New entry must appear at top: ' + JSON.stringify(ids));
  assert(document.getElementById('buf-chk-d1-1').checked === true, 'Selection must survive refresh');
  assert(document.getElementById('buf-chk-d1-3').checked === false, 'New entry must start unchecked');
  assert(document.getElementById('buf-detail-d1-2').classList.contains('open'), 'Expanded detail must stay open');
  assert(document.getElementById('buf-entry-d1-2')._attrs.get('aria-expanded') === 'true', 'aria-expanded must stay true');
  assert(document.getElementById('buf-entry-d1-2')._focused === true, 'Focused entry must regain focus');
  assert(active !== document.getElementById('buf-entry-d1-2'), 'Refresh must replace entry nodes');
  assert(list.scrollTop === 40 + (list.scrollHeight - 400), 'Scrolled reader must keep their position');
  assert(document.getElementById('preview-btn-d1').textContent.includes('(1)'), 'Preview label must keep selection count');
  assert(document.getElementById('buf-count-d1').textContent === '3 entries (3.0 KB)', 'Count must update');

  const before = list.innerHTML;
  const newCard = document.getElementById('buf-entry-d1-3');
  await loadBufferEntries('d1', { background: true });
  assert(list.innerHTML === before && document.getElementById('buf-entry-d1-3') === newCard, 'Unchanged refresh must be a DOM no-op');
  console.log(JSON.stringify({ ok: true }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    assert _run_script(_buffer_harness(body))["ok"] is True


def test_failed_background_refresh_keeps_list_and_stale_response_is_ignored():
    body = r"""
(async () => {
  const list = setupDevice('d1');
  const entries = [entry(1, '2026-12-20T17:34:39+00:00', 'GET', '/one')];
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ entries, total_size_bytes: 1024 }) });
  await loadBufferEntries('d1');
  const html = list.innerHTML;
  globalThis.fetch = async () => ({ ok: false, status: 503 });
  await loadBufferEntries('d1', { background: true });
  assert(list.innerHTML === html, 'Background failure must keep existing entries');

  let resolveSlow;
  let resolveFast;
  globalThis.fetch = () => new Promise(resolve => { if (!resolveSlow) resolveSlow = resolve; else resolveFast = resolve; });
  const slow = loadBufferEntries('d1', { background: true });
  const fast = loadBufferEntries('d1', { background: true });
  const newer = { entries: [entry(2, '2026-12-20T19:00:00+00:00', 'GET', '/fast')], total_size_bytes: 1024 };
  resolveFast({ ok: true, json: async () => newer });
  await fast;
  resolveSlow({ ok: true, json: async () => ({ entries, total_size_bytes: 1024 }) });
  await slow;
  assert(list.innerHTML.includes('/fast'), 'Newer response must win');
  assert(!list.innerHTML.includes('/one'), 'Stale response must not replace newer list');
  console.log(JSON.stringify({ ok: true }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    assert _run_script(_buffer_harness(body))["ok"] is True


def test_open_device_poll_silently_refreshes_buffer_list():
    source = DEVICES_JS.read_text(encoding="utf-8").replace(
        "window.refreshOpenDeviceStats = refreshOpenDeviceStats;",
        "window._setOpenDevice = id => { openDeviceId = id; };\nwindow.refreshOpenDeviceStats = refreshOpenDeviceStats;",
    )
    script = (
        r"""
const window = globalThis;
const fetched = [];
const bufferCalls = [];
const details = { classList: { contains: () => false } };
globalThis.document = {
  getElementById(id) { return id === 'details' ? details : null; },
  body: { contains: () => false },
  querySelector: () => null,
};
function showToast() {}
async function loadBufferEntries(id, options) { bufferCalls.push([id, options]); }
async function fetch(url) {
  fetched.push(url);
  if (url.endsWith('/stats')) return { ok: true, json: async () => ({ stats: { total_requests: 4, current_buffer_size_bytes: 1024, context_buffer_size: 2048, buffer_flushes: 0, templates_created: 0 } }) };
  throw new Error('unexpected fetch ' + url);
}
"""
        + source
        + r"""
(async () => {
  window._setOpenDevice('dev1');
  await refreshOpenDeviceStats();
  assert(fetched.length === 1 && fetched[0].endsWith('/api/devices/dev1/stats'), 'Stats must be fetched');
  assert(bufferCalls.length === 1 && bufferCalls[0][0] === 'dev1' && bufferCalls[0][1].background === true, 'Open buffer list must refresh in background');
  window._setOpenDevice(null);
  await refreshOpenDeviceStats();
  assert(bufferCalls.length === 1, 'Closed detail must not refresh its buffer');
  console.log(JSON.stringify({ ok: true }));
})().catch(e => { console.error(e); process.exit(1); });
function assert(cond, msg) { if (!cond) throw new Error(msg); }
"""
    )
    assert _run_script(script)["ok"] is True
