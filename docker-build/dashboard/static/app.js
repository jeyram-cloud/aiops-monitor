// Vagrant VM Monitor — frontend
// Talks to the FastAPI backend on the same host.

const $output  = document.getElementById('output');
const $title   = document.getElementById('title');
const $status  = document.getElementById('status');
const $select  = document.getElementById('host-select');
const $cmdForm = document.getElementById('cmd-form');
const $cmdIn   = document.getElementById('cmd-input');
const $cwdIn   = document.getElementById('cwd-input');

let currentHost = '';

function setStatus(text, cls) {
  $status.textContent = text;
  $status.className = 'status ' + cls;
}

function selectedHost() {
  return $select.value;
}

function showError(e) {
  setStatus('error', 'error');
  $output.textContent = '[error] ' + (e.message || e);
}

async function call(path, options = {}) {
  setStatus('loading…', 'loading');
  try {
    const url = new URL(path, window.location.origin);
    if (options.method !== 'POST') {
      url.searchParams.set('host', selectedHost());
    }
    const r = await fetch(url, options);
    const j = await r.json();
    if (!r.ok) {
      setStatus('error', 'error');
      $output.textContent = JSON.stringify(j, null, 2);
      return;
    }
    setStatus('ok', 'ok');
    return j;
  } catch (e) {
    showError(e);
  }
}

// Render helpers ----------------------------------------------------------

function gauge(label, pct, suffix = '%') {
  const v = (pct == null || isNaN(pct)) ? null : Number(pct);
  const color = v == null ? '#888'
              : v < 60 ? '#22c55e'
              : v < 85 ? '#f59e0b'
              :        '#ef4444';
  const text  = v == null ? '—' : v.toFixed(1) + suffix;
  const width = v == null ? 0 : Math.max(0, Math.min(100, v));
  return `
    <div class="gauge">
      <div class="gauge-head"><span>${label}</span><span class="gauge-val" style="color:${color}">${text}</span></div>
      <div class="gauge-bar"><div class="gauge-fill" style="width:${width}%;background:${color}"></div></div>
    </div>`;
}

function card(title, body) {
  return `<div class="card"><div class="card-title">${title}</div><div class="card-body">${body}</div></div>`;
}

function kvTable(obj) {
  if (!obj) return '<em>(empty)</em>';
  return '<table class="kv">' +
    Object.entries(obj).map(([k, v]) =>
      `<tr><th>${k}</th><td>${typeof v === 'object' ? JSON.stringify(v) : v}</td></tr>`
    ).join('') + '</table>';
}

function deviceTable(devices) {
  if (!devices || !devices.length) return '<em>no devices</em>';
  const cols = Object.keys(devices[0]);
  return '<table class="kv wide"><thead><tr>' +
    cols.map(c => `<th>${c}</th>`).join('') + '</tr></thead><tbody>' +
    devices.map(d => '<tr>' + cols.map(c => `<td>${d[c]}</td>`).join('') + '</tr>').join('') +
    '</tbody></table>';
}

function renderCpu(j) {
  const la = j.load_average || {};
  return card('CPU', `
    ${gauge('CPU used', j.cpu_used_percent)}
    <div class="row">${gauge('Load 1m',  la['1m'] * 100 / (j.cores || 1))}${gauge('Load 5m', la['5m'] * 100 / (j.cores || 1))}${gauge('Load 15m', la['15m'] * 100 / (j.cores || 1))}</div>
    ${kvTable({ cores: j.cores, uptime: j.uptime, ...j.cpu })}
  `);
}

function renderMemory(j) {
  return card('Memory', `
    ${gauge('Mem used', j.memory.used_percent)}
    ${gauge('Swap used', j.swap.used_percent)}
    ${kvTable({...j.memory})}
    ${kvTable({...j.swap})}
  `);
}

function renderDisk(j) {
  const rows = j.filesystems.map(fs => `
    <tr>
      <td>${fs.mount}</td>
      <td>${fs.filesystem || ''}</td>
      <td>${fs.size}</td>
      <td>${fs.used}</td>
      <td>${fs.avail}</td>
      <td>${gauge('', fs.use_percent)}</td>
    </tr>`).join('');
  return card('Disk', `
    <table class="kv wide"><thead><tr>
      <th>Mount</th><th>FS</th><th>Size</th><th>Used</th><th>Avail</th><th>Use%</th>
    </tr></thead><tbody>${rows}</tbody></table>
  `);
}

function renderIo(j) {
  if (!j.iostat_available) {
    return card('I/O (from /proc/diskstats)', deviceTable(j.devices));
  }
  return card('I/O (iostat)', `
    ${j.devices.map(d => `
      <div class="dev">
        <div class="dev-head"><strong>${d.device}</strong>
          <span>${d.throughput_kB_per_s} kB/s · await ${d.await_ms}ms · util ${d.util_pct}%</span>
        </div>
        ${gauge('Util%', d.util_pct)}
      </div>`).join('')}
  `);
}

// --- populate host dropdown ---
async function loadHosts() {
  const r = await fetch('/api/hosts');
  const hosts = await r.json();
  $select.innerHTML = '';
  for (const h of hosts) {
    const opt = document.createElement('option');
    opt.value = h.name;
    opt.textContent = `${h.name}  (${h.host})`;
    $select.appendChild(opt);
  }
  if (hosts.length) {
    currentHost = hosts[0].name;
    $title.textContent = `Connected to ${currentHost}`;
    // We intentionally do NOT auto-generate the AI perf report on landing
    // — the chooser modal is the single entry point now.
  }
}

$select.addEventListener('change', () => {
  currentHost = $select.value;
  $title.textContent = `Connected to ${currentHost}`;
  // No auto-run on host change either; user opens the chooser explicitly.
});

// --- AI performance report (landing-page chooser modal) ---
// On the landing page the "AI Performance Report" quick-card now opens a
// chooser modal (Server / DB / Schema) instead of auto-generating.  When
// the user clicks Generate we hit /api/pg/ai/report with the chosen target
// and open the resulting report in a new tab.
const $aiModal   = () => document.getElementById('ai-report-modal');
const $aiHost    = () => document.getElementById('ai-rpt-host');
const $aiDb      = () => document.getElementById('ai-rpt-db');
const $aiSchema  = () => document.getElementById('ai-rpt-schema');
const $aiStatus  = () => document.getElementById('ai-rpt-status');
const $aiRun     = () => document.getElementById('ai-rpt-run');

function openAiReportModal() {
  const m = $aiModal();
  if (!m) {
    // Defensive fallback: no modal in DOM → behave like the old auto flow.
    generatePerfReport({ openInNewTab: true, showStatus: true });
    return;
  }
  m.hidden = false;
  populateAiReportHosts().then(populateAiReportDbs).then(populateAiReportSchemas);
}

function closeAiReportModal() {
  const m = $aiModal();
  if (m) m.hidden = true;
}

async function populateAiReportHosts() {
  const sel = $aiHost();
  if (!sel) return;
  let hosts = [];
  try {
    const r = await fetch('/api/pg/hosts');
    hosts = await r.json();
  } catch {}
  // Fallback to /api/hosts (Oracle side) so the modal still works if the
  // PG endpoint isn't reachable.
  if (!Array.isArray(hosts) || !hosts.length) {
    try {
      const r = await fetch('/api/hosts');
      const alt = await r.json();
      hosts = (alt || []).map(h => ({ name: h.name, host: h.host }));
    } catch {}
  }
  sel.innerHTML = (hosts || []).map(h =>
    `<option value="${h.name}">${h.name} (${h.host})</option>`
  ).join('');
  // Default to the Patroni leader if we have one, otherwise currentHost.
  try {
    const lr = await fetch('/api/pg/leader').then(r => r.json()).catch(() => ({}));
    if (lr && lr.name && (hosts || []).some(h => h.name === lr.name)) sel.value = lr.name;
  } catch {}
  if (!sel.value && currentHost) sel.value = currentHost;
}

async function populateAiReportDbs() {
  const sel = $aiDb();
  if (!sel) return;
  const host = $aiHost()?.value || currentHost;
  let dbs = ['postgres'];
  try {
    const r = await fetch(`/api/pg/databases?host=${encodeURIComponent(host)}`);
    const j = await r.json();
    if (j && Array.isArray(j.databases) && j.databases.length) {
      dbs = j.databases.map(d => d.datname);
    }
  } catch {}
  sel.innerHTML = dbs.map(d => `<option value="${d}">${d}</option>`).join('');
}

async function populateAiReportSchemas() {
  const sel = $aiSchema();
  if (!sel) return;
  const host = $aiHost()?.value || currentHost;
  const db   = $aiDb()?.value || 'postgres';
  let schemas = ['public'];
  try {
    const r = await fetch(`/api/pg/schemas?host=${encodeURIComponent(host)}&dbname=${encodeURIComponent(db)}`);
    const j = await r.json();
    if (j && Array.isArray(j.schemas) && j.schemas.length) schemas = j.schemas;
  } catch {}
  // Always include an "all" option first so users can disable schema scoping.
  sel.innerHTML = '<option value="all">all (every schema)</option>' +
    schemas.map(s => `<option value="${s}">${s}</option>`).join('');
}

async function runAiReportFromModal() {
  const run   = $aiRun();
  const stat  = $aiStatus();
  const host  = $aiHost()?.value;
  const db    = $aiDb()?.value || 'postgres';
  const schema = $aiSchema()?.value || 'all';
  if (!host) { if (stat) { stat.textContent = 'No host selected.'; stat.className = 'ai-modal-status error'; } return; }
  if (run) run.disabled = true;
  if (stat) { stat.textContent = `Connecting to ${host} (db=${db}, schema=${schema}) and generating the AI report…`; stat.className = 'ai-modal-status'; }
  try {
    const r = await fetch(`/api/pg/ai/report?host=${encodeURIComponent(host)}&dbname=${encodeURIComponent(db)}&schema=${encodeURIComponent(schema)}`, {
      headers: { 'Accept': 'application/json' },
    });
    let j;
    try { j = await r.json(); } catch { j = { ok: false, error: `HTTP ${r.status}` }; }
    if (!j.ok) throw new Error(j.error || `HTTP ${r.status}`);
    if (stat) { stat.textContent = `Report ready → ${j.leader} · ${j.mode} · ${j.file}`; stat.className = 'ai-modal-status ok'; }
    if (j.url) window.open(j.url, '_blank', 'noopener');
    // Refresh the desc text on the landing card and close the modal shortly after.
    const desc = document.getElementById('qc-ai-desc');
    if (desc) desc.textContent = `Last report → ${j.leader} · ${j.mode} · ${j.file}`;
    setTimeout(closeAiReportModal, 600);
  } catch (e) {
    if (stat) { stat.textContent = `❌ ${e.message || e}`; stat.className = 'ai-modal-status error'; }
  } finally {
    if (run) run.disabled = false;
  }
}

// Backwards-compatible: other pages / legacy callers can still invoke
// generatePerfReport() to auto-fire a report for the current host.
async function generatePerfReport({ openInNewTab = true, showStatus = false } = {}) {
  const card = document.getElementById('qc-ai-report');
  const desc = document.getElementById('qc-ai-desc');
  if (showStatus && desc) {
    desc.dataset.prev = desc.dataset.prev || desc.textContent;
    desc.textContent = `Connecting to ${currentHost} and generating the AI performance report…`;
  }
  if (card) card.classList.add('is-loading');
  try {
    const r = await fetch(`/api/pg/ai/report?host=${encodeURIComponent(currentHost)}&dbname=postgres`, {
      headers: { 'Accept': 'application/json' },
    });
    let j;
    try { j = await r.json(); } catch { j = { ok: false, error: `HTTP ${r.status}` }; }
    if (!j.ok) throw new Error(j.error || `HTTP ${r.status}`);
    if (desc) desc.textContent = `Report ready → ${j.leader} · ${j.mode} · ${j.file}`;
    if (openInNewTab && j.url) {
      window.open(j.url, '_blank', 'noopener');
    }
    return j;
  } catch (e) {
    if (desc) desc.textContent = `❌ ${e.message || e}`;
    return null;
  } finally {
    if (card) card.classList.remove('is-loading');
  }
}

// Click handler for the "AI Performance Report" quick-card — open the
// chooser modal instead of auto-firing a report.
document.addEventListener('click', (ev) => {
  const a = ev.target.closest('a.quick-card[data-action="ai-report"]');
  if (!a) return;
  ev.preventDefault();
  openAiReportModal();
});

// Modal wiring: close on backdrop / Cancel / × clicks; refresh schemas
// whenever the host or db dropdown changes; run on Generate click.
document.addEventListener('click', (ev) => {
  if (ev.target.closest('[data-close]')) {
    closeAiReportModal();
  }
});
document.addEventListener('change', (ev) => {
  if (ev.target && ev.target.id === 'ai-rpt-host') populateAiReportDbs().then(populateAiReportSchemas);
  if (ev.target && ev.target.id === 'ai-rpt-db')   populateAiReportSchemas();
});
document.addEventListener('DOMContentLoaded', () => {
  const run = document.getElementById('ai-rpt-run');
  if (run) run.addEventListener('click', runAiReportFromModal);
});

// --- sidebar buttons ---
document.querySelectorAll('#sidebar button[data-action]').forEach(btn => {
  btn.addEventListener('click', () => {
    const action = btn.dataset.action;
    const target = btn.dataset.target;
    if (action === 'logs')   return showLogs(target);
    if (action === 'metric') return showMetric(target);
  });
});

function showLogs(target) {
  $title.textContent = `${target} logs — ${selectedHost()}`;
  call(`/logs/${target}`);
}

async function showMetric(target) {
  $title.textContent = `${target.toUpperCase()} — ${selectedHost()}`;
  const j = await call(`/metrics/${target}`);
  if (!j) return;
  if (target === 'cpu')    $output.innerHTML = renderCpu(j);
  else if (target === 'memory') $output.innerHTML = renderMemory(j);
  else if (target === 'disk')   $output.innerHTML = renderDisk(j);
  else if (target === 'io')     $output.innerHTML = renderIo(j);
  else $output.textContent = JSON.stringify(j, null, 2);
}

// --- OS command runner ---
$cmdForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const cmd = $cmdIn.value.trim();
  const cwd = $cwdIn.value.trim();
  if (!cmd) return;
  $title.textContent = (cwd ? `${cwd} $ ` : '$ ') + cmd + `   @   ${selectedHost()}`;
  setStatus('loading…', 'loading');
  try {
    const r = await fetch('/os/run', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({command: cmd, host: selectedHost(), cwd: cwd || null}),
    });
    const j = await r.json();
    if (!r.ok) {
      setStatus('error', 'error');
      $output.textContent = JSON.stringify(j, null, 2);
      return;
    }
    setStatus('ok', 'ok');
    const parts = [];
    if (j.cwd) parts.push(`[cwd: ${j.cwd}]`);
    if (j.stdout) parts.push(j.stdout);
    if (j.stderr) parts.push('[stderr]\n' + j.stderr);
    parts.push(`\n[exit ${j.exit_code}]`);
    $output.textContent = parts.join('\n');
  } catch (e) {
    showError(e);
  }
});

loadHosts();

(function () {
  const btn = document.getElementById('scroll-top-btn');
  if (!btn) return;
  btn.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
  window.addEventListener('scroll', () => {
    if (window.scrollY > 300) btn.classList.add('visible');
    else btn.classList.remove('visible');
  });
})();
