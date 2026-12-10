/**
 * Ride the API — Dashboard Hub Module
 * The vendor-neutral catalog: which devices exist, what each one promises, who is
 * talking to them, and what just happened.
 *
 * This panel is a view of the same contract Home Assistant consumes (`/api/ha/*`),
 * not a second one. If a device is missing here it is missing there too, and that
 * is the point: one catalog, many consumers.
 */

const HUB_CAPABILITY_LABELS = {
  temperature_control: 'Temperature',
  humidity_control: 'Humidity',
  mode_control: 'Mode',
  fan_speed_control: 'Fan speed',
  swing_control: 'Swing',
  power_monitoring: 'Power',
  outdoor_temp_sensor: 'Outdoor temp',
  indoor_temp_sensor: 'Indoor temp',
  humidity_sensor: 'Humidity sensor',
  air_quality_sensor: 'Air quality',
  scheduling: 'Scheduling',
  energy_reporting: 'Energy',
  self_clean: 'Self clean',
  heat_recovery: 'Heat recovery',
  zone_control: 'Zones',
  cleaning_control: 'Cleaning',
  battery_monitoring: 'Battery',
};

function hubCapabilityLabel(name) {
  return HUB_CAPABILITY_LABELS[name] || String(name || '').replace(/_/g, ' ');
}

function hubChip(text, tone) {
  const color = tone === 'on' ? 'var(--green)' : tone === 'off' ? 'var(--text2)' : 'var(--accent)';
  return `<span style="display:inline-block;padding:2px 8px;border-radius:999px;border:1px solid var(--border);font-size:11px;color:${color};">${escapeHtml(text)}</span>`;
}

function hubRelativeTime(seconds) {
  if (!seconds) return 'never';
  const delta = Math.max(0, Math.round(Date.now() / 1000 - seconds));
  if (delta < 60) return delta + 's ago';
  if (delta < 3600) return Math.round(delta / 60) + 'm ago';
  if (delta < 86400) return Math.round(delta / 3600) + 'h ago';
  return Math.round(delta / 86400) + 'd ago';
}

function renderHubDevices(devices) {
  const box = document.getElementById('hubDevicesList');
  if (!box) return;
  if (!devices.length) {
    box.innerHTML = '<div style="font-size:12px;color:var(--text2);">No device has registered with the catalog yet. A device appears here once an adapter or a connector announces it.</div>';
    return;
  }
  box.innerHTML = devices.map(d => {
    const caps = (d.capabilities || []).map(c => hubChip(hubCapabilityLabel(c))).join(' ');
    const dot = d.available ? 'var(--green)' : 'var(--text2)';
    const meta = [d.vendor, d.model, d.protocol].filter(Boolean).map(escapeHtml).join(' · ');
    return `<div style="display:flex;gap:10px;align-items:flex-start;padding:8px 0;border-top:1px solid var(--border);">
      <span aria-hidden="true" style="width:8px;height:8px;border-radius:50%;margin-top:5px;flex:0 0 auto;background:${dot};"></span>
      <div style="min-width:0;flex:1;">
        <div style="font-size:13px;font-weight:600;">${escapeHtml(d.name || d.device_id)}</div>
        <div style="font-size:11px;color:var(--text2);">${meta || escapeHtml(d.device_id)} · seen ${escapeHtml(hubRelativeTime(d.last_seen))}</div>
        ${caps ? `<div style="margin-top:5px;display:flex;flex-wrap:wrap;gap:4px;">${caps}</div>` : ''}
      </div>
    </div>`;
  }).join('');
}

function renderHubConnectors(connectors) {
  const box = document.getElementById('hubConnectorsList');
  if (!box) return;
  if (!connectors.length) {
    box.innerHTML = '<div style="font-size:12px;color:var(--text2);">No connector is configured. Devices ride-the-api hosts itself need none; a connector is for hardware it talks to.</div>';
    return;
  }
  box.innerHTML = connectors.map(c => {
    const state = c.running ? hubChip('running', 'on') : hubChip('stopped', 'off');
    const count = (c.devices || []).length;
    const err = c.last_error
      ? `<div style="font-size:11px;color:var(--red);margin-top:3px;">${escapeHtml(c.last_error)}</div>`
      : '';
    return `<div style="padding:8px 0;border-top:1px solid var(--border);">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <span style="font-size:13px;font-weight:600;">${escapeHtml(c.name)}</span>
        ${hubChip(c.kind || 'connector')}
        ${state}
        <span style="font-size:11px;color:var(--text2);margin-left:auto;">${count} device${count === 1 ? '' : 's'}</span>
      </div>${err}
    </div>`;
  }).join('');
}

function renderHubEvents(events) {
  const box = document.getElementById('hubEventsList');
  if (!box) return;
  if (!events.length) {
    box.innerHTML = '<div style="font-size:12px;color:var(--text2);">Nothing has happened yet. An event is a point-in-time fact — a cycle finished, a door opened — not state.</div>';
    return;
  }
  box.innerHTML = events.slice().reverse().map(e => `<div style="display:flex;gap:8px;align-items:baseline;padding:6px 0;border-top:1px solid var(--border);font-size:12px;">
    <span style="color:var(--accent);font-weight:600;">${escapeHtml(e.kind)}</span>
    <span style="color:var(--text2);">${escapeHtml(e.device_id)}</span>
    <span style="color:var(--text2);margin-left:auto;">${escapeHtml(hubRelativeTime(e.timestamp))}</span>
  </div>`).join('');
}

async function loadHub() {
  const counts = document.getElementById('hubCounts');
  // Each endpoint is settled on its own: a connector module that failed to import
  // must not blank the device list next to it.
  const results = await Promise.allSettled([
    fetch('/api/ha/devices').then(r => (r.ok ? r.json() : Promise.reject(new Error('HTTP ' + r.status)))),
    fetch('/api/ha/connectors').then(r => (r.ok ? r.json() : Promise.reject(new Error('HTTP ' + r.status)))),
    fetch('/api/ha/events?limit=10').then(r => (r.ok ? r.json() : Promise.reject(new Error('HTTP ' + r.status)))),
  ]);
  const devices = results[0].status === 'fulfilled' ? (results[0].value.devices || []) : [];
  const connectors = results[1].status === 'fulfilled' ? (results[1].value.connectors || []) : [];
  const events = results[2].status === 'fulfilled' ? (results[2].value.events || []) : [];

  renderHubDevices(devices);
  renderHubConnectors(connectors);
  renderHubEvents(events);

  if (counts) {
    const capabilities = new Set();
    devices.forEach(d => (d.capabilities || []).forEach(c => capabilities.add(c)));
    const running = connectors.filter(c => c.running).length;
    counts.textContent = devices.length + ' device' + (devices.length === 1 ? '' : 's')
      + ' · ' + capabilities.size + ' capabilit' + (capabilities.size === 1 ? 'y' : 'ies')
      + ' · ' + running + '/' + connectors.length + ' connector' + (connectors.length === 1 ? '' : 's') + ' running';
  }
}

async function refreshHub(btn) {
  const target = btn instanceof HTMLElement ? btn : null;
  const origText = target ? target.textContent : '';
  if (target) { target.disabled = true; target.textContent = 'Refreshing…'; }
  try {
    await loadHub();
    showToast('Hub refreshed', 'success');
  } catch (e) {
    showToast(await errorFrom(e, 'Failed to refresh the hub'), 'error');
  } finally {
    if (target) { target.disabled = false; target.textContent = origText; }
  }
}


// Global exports for inline HTML event handlers
window.hubCapabilityLabel = hubCapabilityLabel;
window.loadHub = loadHub;
window.refreshHub = refreshHub;
