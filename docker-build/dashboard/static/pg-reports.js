// PostgreSQL Reports — pgBadger-style overview
// Calls /api/pg/* endpoints and renders charts/tables on each tab.
const $ = (id) => document.getElementById(id);

const COLORS = ['#2c5cdc','#0d9488','#d97706','#dc2626','#7c3aed','#0891b2','#65a30d','#db2777'];

let currentDb = 'postgres';
let currentSchema = 'all';
let charts = {};

// ------- helpers -------
function esc(s) {
  return (s == null ? '' : String(s))
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function fmtBytes(n) {
  if (n == null) return '—';
  if (typeof n === 'string') return n;
  const v = Number(n);
  if (Number.isNaN(v)) return esc(n);
  if (v < 1024) return v + ' B';
  if (v < 1024*1024) return (v/1024).toFixed(1) + ' KB';
  if (v < 1024*1024*1024) return (v/1024/1024).toFixed(1) + ' MB';
  return (v/1024/1024/1024).toFixed(2) + ' GB';
}
function fmtNum(n) {
  if (n == null) return '—';
  const v = Number(n);
  return Number.isNaN(v) ? esc(n) : v.toLocaleString();
}
function fmtSec(s) {
  if (s == null) return '—';
  if (typeof s === 'number') return s.toFixed(1) + 's';
  return esc(s);
}
function currentHost() { return $('host-select').value; }
function setStatus(kind, text) {
  const s = $('status'); s.className = 'status ' + kind; s.textContent = text;
}

async function api(path) {
  const sep = path.includes('?') ? '&' : '?';
  const url = path + (path.startsWith('/api/') ? sep + 'host=' + encodeURIComponent(currentHost()) : '');
  const r = await fetch(url);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

function destroyChart(name) {
  if (charts[name]) { charts[name].destroy(); delete charts[name]; }
}

function kpi(label, value, sub) {
  return `<div class="kpi"><div class="kpi-l">${esc(label)}</div>
    <div class="kpi-v">${esc(value ?? '—')}</div>
    ${sub ? `<div class="kpi-s">${esc(sub)}</div>` : ''}</div>`;
}

// ------- tabs -------
function showTab(name) {
  document.querySelectorAll('.rep-tab').forEach(t => t.classList.toggle('active', t.dataset.tab === name));
  document.querySelectorAll('.rep-pane').forEach(p => p.classList.toggle('active', p.id === 'pane-' + name));
  const loaders = {
    ai: loadAI, slow: loadSlowQueries, autovac: loadAutovacuum, check: loadCheckpoints,
    locks: loadLocks, logs: loadLogs, sys: loadSystem, recs: loadRecs,
    errors: loadErrors, overall: loadOverall, dbstats: loadDbStats, conn: loadConnections,
    sess: loadSessions, qtypes: loadQueryTypes, temp: loadTempFiles, bgwriter: loadBgwriter,
    repl: loadReplication,
    topq: loadTopQueries, waits: loadWaits, histo: loadHistograms,
    toperr: loadTopErrors, work: loadWorkload, hourly: loadHourly, pgb: loadPgbouncer,
  };
  if (loaders[name]) loaders[name]();
}

document.addEventListener('click', (ev) => {
  const t = ev.target.closest('.rep-tab');
  if (!t) return;
  ev.preventDefault();
  showTab(t.dataset.tab);
});

// ------- host dropdown -------
async function loadHosts() {
  const r = await fetch('/api/hosts');
  const hosts = await r.json();
  const sel = $('host-select');
  sel.innerHTML = '';
  for (const h of hosts) {
    const opt = document.createElement('option');
    opt.value = h.name; opt.textContent = `${h.name}  (${h.host})`;
    sel.appendChild(opt);
  }
  if (hosts.length) {
    $('host-cur').textContent = hosts[0].name;
    refreshSchemaList();
    // Pre-load the first tab
    showTab('sys');
  }
}

$('host-select').addEventListener('change', () => {
  $('host-cur').textContent = $('host-select').value;
  refreshSchemaList();
  showTab($('.rep-tab.active')?.dataset.tab || 'sys');
});

async function refreshSchemaList() {
  const sel = $('schema-select');
  const prev = sel.value || 'all';
  sel.innerHTML = '<option value="all">all</option>';
  try {
    const r = await fetch(`/api/pg/schemas?host=${encodeURIComponent(currentHost())}&dbname=${encodeURIComponent(currentDb)}`);
    if (!r.ok) return;
    const j = await r.json();
    for (const s of (j.schemas || [])) {
      const opt = document.createElement('option');
      opt.value = s; opt.textContent = s;
      sel.appendChild(opt);
    }
    // restore previous selection if still valid, otherwise default to public
    const has = Array.from(sel.options).some(o => o.value === prev);
    sel.value = has ? prev : 'public';
    currentSchema = sel.value;
  } catch (e) { /* keep 'all' */ }
}

$('schema-select').addEventListener('change', () => {
  currentSchema = $('schema-select').value || 'all';
});

// ------- System metrics -------
async function loadSystem() {
  setStatus('loading', 'loading system metrics');
  const pane = $('pane-sys');
  try {
    const [cpu, mem, disk, io] = await Promise.all([
      api('/metrics/cpu'), api('/metrics/memory'), api('/metrics/disk'), api('/metrics/io'),
    ]);
    const load = (cpu.load || []).join(' / ');
    pane.innerHTML = `
      <div class="kpi-grid">
        ${kpi('Host', currentHost(), cpu.cores ? cpu.cores + ' cores' : '')}
        ${kpi('Load avg', load || '—', '1m / 5m / 15m')}
        ${kpi('Memory used', mem.used_pretty || (mem.used ? fmtBytes(mem.used) : '—'), mem.total ? 'of ' + (mem.total/1024/1024/1024).toFixed(1) + ' GB' : '')}
        ${kpi('Disk used', disk.used_pct ? disk.used_pct + '%' : '—', disk.mount || '')}
        ${kpi('IO util', io.util_pct != null ? io.util_pct + '%' : '—', io.devices ? io.devices + ' devices' : '')}
      </div>
      <h3>Per-device IO</h3>
      <div class="chart-box"><canvas id="chart-io" height="120"></canvas></div>
      <h3>Memory</h3>
      <div class="chart-box"><canvas id="chart-mem" height="120"></canvas></div>
    `;
    // IO bar chart
    if (io.disks && io.disks.length) {
      destroyChart('io');
      charts.io = new Chart($('chart-io'), {
        type: 'bar',
        data: { labels: io.disks.map(d => d.name), datasets: [
          { label: 'read kB/s',  data: io.disks.map(d => d.read_kB_s  || 0), backgroundColor: COLORS[0] },
          { label: 'write kB/s', data: io.disks.map(d => d.write_kB_s || 0), backgroundColor: COLORS[1] },
        ]},
        options: { responsive: true, plugins: { legend: { position: 'bottom' } } },
      });
    }
    // Mem doughnut
    if (mem && (mem.used || mem.total)) {
      destroyChart('mem');
      const used = mem.used || 0, free = (mem.total || 0) - used, buf = mem.buff_cache || 0;
      charts.mem = new Chart($('chart-mem'), {
        type: 'doughnut',
        data: { labels: ['Used', 'Buffers/Cache', 'Free'],
                datasets: [{ data: [used, buf, Math.max(0, free)], backgroundColor: [COLORS[3], COLORS[1], COLORS[4]] }] },
        options: { plugins: { legend: { position: 'bottom' } } },
      });
    }
    setStatus('idle', 'system metrics ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Slow queries -------
async function loadSlowQueries() {
  setStatus('loading', 'loading slow queries');
  const pane = $('pane-slow');
  try {
    const j = await api('/api/pg/ai/long_running?dbname=' + encodeURIComponent(currentDb));
    const rows = j.queries || j.long || j.rows || [];
    let html = `<p class="muted">${rows.length} long-running query(s) on <b>${esc(j.host || currentHost())}</b> (threshold 5m)</p>`;
    if (rows.length) {
      html += '<table class="kv"><thead><tr><th>pid</th><th>user</th><th>db</th><th>state</th><th>duration</th><th>query</th></tr></thead><tbody>';
      for (const r of rows) {
        html += `<tr><td>${r.pid || '—'}</td><td>${esc(r.usename)}</td><td>${esc(r.datname)}</td>
          <td>${esc(r.state || '')}</td><td>${esc(r.duration || '')}</td>
          <td><code>${esc((r.query || '').slice(0, 240))}</code></td></tr>`;
      }
      html += '</tbody></table>';
    } else {
      html += '<p class="ok">✅ No long-running queries.</p>';
    }
    pane.innerHTML = html;
    setStatus('idle', 'slow queries ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Autovacuum -------
async function loadAutovacuum() {
  setStatus('loading', 'loading autovacuum status');
  const pane = $('pane-autovac');
  try {
    const [stale, prog, wal] = await Promise.all([
      api('/api/pg/ai/stale_tables?dbname=' + encodeURIComponent(currentDb)),
      api('/api/pg/progress?dbname=' + encodeURIComponent(currentDb)),
      api('/api/pg/wal?dbname=' + encodeURIComponent(currentDb)),
    ]);
    const staleRows = stale.tables || stale.rows || stale.stale || [];
    const progRows  = prog.progress || prog.rows || [];
    let html = `
      <div class="kpi-grid">
        ${kpi('Stale tables',  staleRows.length, 'no vacuum/analyze recently')}
        ${kpi('Active ops',    progRows.length,  'vacuum / analyze / create_index / cluster / copy')}
        ${kpi('Checkpoints',   wal.checkpointer ? fmtNum(wal.checkpointer.num_timed + wal.checkpointer.num_requested) : '—', 'timed + requested')}
        ${kpi('WAL records',   wal.wal ? fmtNum(wal.wal.wal_records) : '—', wal.current_wal ? 'current: ' + wal.current_wal : '')}
      </div>
      <h3>Tables needing vacuum/analyze</h3>`;
    if (staleRows.length) {
      html += '<table class="kv"><thead><tr><th>schema.table</th><th>last vacuum</th><th>last autovacuum</th><th>last analyze</th><th>last autoanalyze</th></tr></thead><tbody>';
      for (const r of staleRows.slice(0, 30)) {
        html += `<tr><td>${esc(r.schemaname || '')}.${esc(r.relname || r.table_name || '')}</td>
          <td>${esc(r.last_vacuum || '—')}</td><td>${esc(r.last_autovacuum || '—')}</td>
          <td>${esc(r.last_analyze || '—')}</td><td>${esc(r.last_autoanalyze || '—')}</td></tr>`;
      }
      html += '</tbody></table>';
    } else { html += '<p class="ok">✅ All tables vacuumed/analyzed recently.</p>'; }

    html += '<h3>In-flight autovacuum / analyze / index operations</h3>';
    if (progRows.length) {
      html += '<table class="kv"><thead><tr><th>op</th><th>pid</th><th>db</th><th>object</th><th>phase</th></tr></thead><tbody>';
      for (const r of progRows) {
        html += `<tr><td>${esc(r.op)}</td><td>${r.pid || '—'}</td><td>${esc(r.datname || '')}</td>
          <td>${esc(r.object || '—')}</td><td>${esc(r.phase || '')}</td></tr>`;
      }
      html += '</tbody></table>';
    } else { html += '<p class="muted">No in-flight maintenance operations.</p>'; }

    pane.innerHTML = html;
    setStatus('idle', 'autovacuum ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Checkpoints -------
async function loadCheckpoints() {
  setStatus('loading', 'loading checkpoint stats');
  const pane = $('pane-check');
  try {
    const wal = await api('/api/pg/wal?dbname=' + encodeURIComponent(currentDb));
    const cp = wal.checkpointer || {};
    const bg = wal.bgwriter || {};
    const io = wal.io || [];
    let html = `
      <div class="kpi-grid">
        ${kpi('Timed checkpoints',    fmtNum(cp.num_timed),     'scheduled')}
        ${kpi('Requested checkpoints',fmtNum(cp.num_requested), 'forced by WAL')}
        ${kpi('Buffers written',      fmtNum(cp.buffers_written), 'checkpointer')}
        ${kpi('Avg write time',       cp.write_time != null ? (cp.write_time/1000).toFixed(1) + 's' : '—', 'per checkpoint')}
        ${kpi('Bgwriter buffers',     fmtNum(bg.buffers_clean + bg.buffers_backend), 'clean + backend')}
        ${kpi('Current WAL',          wal.current_wal || '—', 'pg_current_wal_lsn()')}
      </div>
      <h3>Top IO ops (client backend)</h3>`;
    if (io.length) {
      html += '<table class="kv"><thead><tr><th>object</th><th>context</th><th>reads</th><th>writes</th><th>extends</th><th>hits</th><th>fsyncs</th></tr></thead><tbody>';
      for (const r of io.slice(0, 20)) {
        html += `<tr><td>${esc(r.object)}</td><td>${esc(r.context)}</td>
          <td>${fmtNum(r.reads)}</td><td>${fmtNum(r.writes)}</td>
          <td>${fmtNum(r.extends)}</td><td>${fmtNum(r.hits)}</td>
          <td>${fmtNum(r.fsyncs)}</td></tr>`;
      }
      html += '</tbody></table>';
    } else { html += '<p class="muted">No IO rows.</p>'; }
    pane.innerHTML = html;
    setStatus('idle', 'checkpoints ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Locks -------
async function loadLocks() {
  setStatus('loading', 'loading locks');
  const pane = $('pane-locks');
  try {
    const [lk, bl] = await Promise.all([
      api('/api/pg/locks?dbname=' + encodeURIComponent(currentDb)),
      api('/api/pg/ai/blocking?dbname=' + encodeURIComponent(currentDb)),
    ]);
    const allLocks  = lk.locks || lk.rows || [];
    const blockers  = bl.blockers || bl.blocking || bl.rows || [];
    const waitCounts = {};
    for (const r of allLocks) {
      const m = r.mode || r.locktype || 'unknown';
      waitCounts[m] = (waitCounts[m] || 0) + 1;
    }
    let html = `
      <div class="kpi-grid">
        ${kpi('Total locks',   allLocks.length, 'all modes')}
        ${kpi('Blocking pairs', blockers.length, blockers.length ? '⚠ review' : '✅ clear')}
        ${kpi('Modes in use',   Object.keys(waitCounts).length, 'distinct lock modes')}
      </div>
      <h3>Blocking sessions</h3>`;
    if (blockers.length) {
      html += '<table class="kv"><thead><tr><th>blocked pid</th><th>blocked for</th><th>blocking pid</th><th>blocking for</th><th>query</th></tr></thead><tbody>';
      for (const r of blockers) {
        html += `<tr><td>${r.blocked_pid || r.pid || '—'}</td>
          <td>${esc(r.blocked_duration || r.duration || '')}</td>
          <td>${r.blocking_pid || '—'}</td><td>${esc(r.blocking_duration || '')}</td>
          <td><code>${esc((r.blocked_query || r.query || '').slice(0, 240))}</code></td></tr>`;
      }
      html += '</tbody></table>';
    } else { html += '<p class="ok">✅ No blocking sessions.</p>'; }
    html += '<h3>Lock mode distribution</h3><div class="chart-box" style="max-width:340px"><canvas id="chart-locks" height="140"></canvas></div>';
    pane.innerHTML = html;
    if (Object.keys(waitCounts).length) {
      destroyChart('locks');
      charts.locks = new Chart($('chart-locks'), {
        type: 'bar',
        data: { labels: Object.keys(waitCounts),
                datasets: [{ label: 'count', data: Object.values(waitCounts), backgroundColor: COLORS }] },
        options: { indexAxis: 'y', plugins: { legend: { display: false } } },
      });
    }
    setStatus('idle', 'locks ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Logs (tail) -------
async function loadLogs() {
  setStatus('loading', 'tailing PostgreSQL log');
  const pane = $('pane-logs');
  try {
    const j = await api('/logs/postgres');
    const lines = (j.lines || j.stdout || '').split('\n').slice(-200);
    pane.innerHTML = `<p class="muted">Last ${lines.length} line(s) from <code>${esc(j.path || '?')}</code> on <b>${esc(j.host || currentHost())}</b></p>
      <pre class="log-tail">${esc(lines.join('\n'))}</pre>`;
    setStatus('idle', 'logs ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- AI report -------
async function loadAI() {
  setStatus('loading', 'generating AI performance report…');
  const pane = $('pane-ai');
  pane.innerHTML = `<p class="muted">Connecting to <b>${esc(currentHost())}</b> / <b>${esc(currentDb)}</b>${currentSchema && currentSchema !== 'all' ? ` / <b>${esc(currentSchema)}</b>` : ''}, gathering metrics and asking the local LLM to analyze. This can take 10–30 seconds…</p>
    <div class="spinner"></div>`;
  try {
    const r = await fetch(`/api/pg/ai/report?host=${encodeURIComponent(currentHost())}&dbname=${encodeURIComponent(currentDb)}&schema=${encodeURIComponent(currentSchema || 'all')}`);
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || 'report failed');
    pane.innerHTML = `
      <div class="report-meta">
        <span class="pill ok">${esc(j.mode || 'PRIMARY')}</span>
        <span class="pill">host: <b>${esc(j.leader || j.host)}</b></span>
        <span class="pill">db: <b>${esc(j.dbname)}</b></span>
        <span class="pill">schema: <b>${esc(j.schema || currentSchema || 'all')}</b></span>
        <a class="pill primary" href="${esc(j.url)}" target="_blank" rel="noopener">Open full report →</a>
      </div>
      <div class="kpi-grid">
        ${kpi('Tables',    j.kpis?.tables ?? '—')}
        ${kpi('Stale',     j.kpis?.stale_tables ?? '—')}
        ${kpi('Indexes',   j.kpis?.indexes ?? '—')}
        ${kpi('Long qrys', j.kpis?.long_queries ?? '—')}
        ${kpi('Blocking',  j.kpis?.blocking ?? '—')}
        ${kpi('Replicas',  j.kpis?.replicas ?? '—')}
      </div>
      <p class="muted">Saved to <code>${esc(j.path)}</code> · generated ${esc(j.generated_at || '')}</p>`;
    setStatus('idle', 'AI report ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Recommendations -------
async function loadRecs() {
  setStatus('loading', 'loading recommendations');
  const pane = $('pane-recs');
  try {
    const r = await api('/api/pg/ai/recommendations?dbname=' + encodeURIComponent(currentDb));
    const recs = r.recommendations || r.recs || [];
    if (!recs.length) {
      pane.innerHTML = '<p class="ok">✅ No issues detected — cluster looks healthy.</p>';
    } else {
      let html = '<ul class="recs">';
      for (const rec of recs) {
        const sev = (rec.severity || 'info').toLowerCase();
        const emoji = sev === 'critical' ? '🔴' : sev === 'warning' ? '🟡' : '🔵';
        html += `<li class="rec ${esc(sev)}">
          <div class="rec-title">${emoji} ${esc(rec.title || '')}</div>
          <div class="rec-detail">${esc(rec.detail || '')}</div>
          ${rec.fix ? `<div class="rec-fix">${esc(rec.fix)}</div>` : ''}
        </li>`;
      }
      html += '</ul>';
      pane.innerHTML = html;
    }
    setStatus('idle', 'recommendations ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Top queries (most-frequent, slowest, most-time, temp, cancellation) -------
function tableTopQueries(rows) {
  if (!rows || !rows.length) return '<p class="muted">No rows.</p>';
  return `<table class="grid-table">
    <thead><tr>
      <th>Calls</th><th>Total ms</th><th>Mean ms</th><th>Rows</th>
      <th>Temp read</th><th>Temp written</th><th>Query</th>
    </tr></thead>
    <tbody>${rows.map(r => `<tr>
      <td><strong>${fmtNum(r.calls)}</strong></td>
      <td>${fmtNum(r.total_ms)}</td>
      <td>${r.mean_ms ?? '—'}</td>
      <td>${fmtNum(r.rows)}</td>
      <td>${fmtNum(r.temp_blks_read)}</td>
      <td>${fmtNum(r.temp_blks_written)}</td>
      <td><code>${esc((r.query || '').slice(0, 240))}${(r.query||'').length>240?'…':''}</code></td>
    </tr>`).join('')}</tbody></table>`;
}

async function loadTopQueries() {
  setStatus('loading', 'loading top queries');
  const pane = $('pane-topq');
  try {
    const j = await api('/api/pgbadger/top_queries');
    if (!j.available) {
      pane.innerHTML = `<div class="empty">ℹ️ ${esc(j.reason || 'pg_stat_statements not loaded')}.<br>
        Enable it on the leader with: <code>shared_preload_libraries = 'pg_stat_statements'</code>
        and <code>CREATE EXTENSION pg_stat_statements;</code></div>`;
      setStatus('idle', 'top queries not available'); return;
    }
    const total = (j.by_calls?.length || 0) + (j.by_total_time?.length || 0);
    pane.innerHTML = `
      <p class="muted">${total} rows pulled from <code>pg_stat_statements</code> on <b>${esc(j.host || currentHost())}</b></p>
      <h3>🏆 Most frequent queries (by calls)</h3>${tableTopQueries(j.by_calls)}
      <h3>🐢 Slowest queries (by mean exec time)</h3>${tableTopQueries(j.by_mean_time)}
      <h3>⏳ Most time-consuming queries (by total time)</h3>${tableTopQueries(j.by_total_time)}
      <h3>🧊 Queries generating the most temp bytes</h3>${tableTopQueries(j.by_temp_bytes)}
      <h3>🧊 Queries generating the most temp files</h3>${tableTopQueries(j.by_temp_files)}`;
    setStatus('idle', 'top queries ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Wait events -------
async function loadWaits() {
  setStatus('loading', 'loading wait events');
  const pane = $('pane-waits');
  try {
    const j = await api('/api/pgbadger/wait_queries');
    let html = `<p class="muted">Currently waiting backends on <b>${esc(j.host || currentHost())}</b></p>
      <h3>⏸ Most-frequent waiting event types</h3>`;
    if (j.by_event?.length) {
      html += `<table class="grid-table"><thead><tr>
        <th>wait_event_type</th><th>wait_event</th><th>sessions</th>
        <th>avg wait (s)</th><th>max wait (s)</th></tr></thead>
        <tbody>${j.by_event.map(r => `<tr>
          <td>${esc(r.wait_event_type||'')}</td>
          <td><code>${esc(r.wait_event||'')}</code></td>
          <td>${fmtNum(r.sessions)}</td>
          <td>${r.avg_wait_s ?? '—'}</td>
          <td>${r.max_wait_s ?? '—'}</td>
        </tr>`).join('')}</tbody></table>`;
    } else { html += '<p class="ok">✅ No sessions currently waiting.</p>'; }
    html += `<h3>⏳ Queries that waited the most (top 25 by current wait time)</h3>`;
    if (j.by_session?.length) {
      html += `<table class="grid-table"><thead><tr>
        <th>pid</th><th>user</th><th>db</th><th>app</th>
        <th>wait_event_type / event</th><th>wait s</th><th>query</th></tr></thead>
        <tbody>${j.by_session.map(r => `<tr>
          <td>${r.pid}</td><td>${esc(r.usename||'')}</td><td>${esc(r.datname||'')}</td>
          <td>${esc(r.application_name||'')}</td>
          <td><code>${esc((r.wait_event_type||'')+' / '+(r.wait_event||''))}</code></td>
          <td class="long-dur">${r.wait_s}</td>
          <td><code>${esc((r.query||'').slice(0,200))}${(r.query||'').length>200?'…':''}</code></td>
        </tr>`).join('')}</tbody></table>`;
    } else { html += '<p class="muted">No waiting sessions.</p>'; }
    html += `<h3>📊 Waits by database</h3>`;
    if (j.by_db?.length) {
      html += `<table class="grid-table"><thead><tr>
        <th>datname</th><th>waiting</th><th>total</th></tr></thead>
        <tbody>${j.by_db.map(r => `<tr>
          <td><b>${esc(r.datname||'(null)')}</b></td>
          <td>${fmtNum(r.waiting)}</td>
          <td>${fmtNum(r.total)}</td>
        </tr>`).join('')}</tbody></table>`;
    }
    pane.innerHTML = html;
    setStatus('idle', 'waits ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Histograms of query times + session times -------
function histoChart(canvasId, rows, title) {
  destroyChart(canvasId);
  if (!rows || !rows.length) return null;
  charts[canvasId] = new Chart($(canvasId), {
    type: 'bar',
    data: { labels: rows.map(r => r.label),
            datasets: [{ label: title, data: rows.map(r => r.n), backgroundColor: COLORS[0] }] },
    options: { plugins: { legend: { display: false } } },
  });
  return charts[canvasId];
}

async function loadHistograms() {
  setStatus('loading', 'loading histograms');
  const pane = $('pane-histo');
  try {
    const j = await api('/api/pgbadger/histograms');
    pane.innerHTML = `
      <p class="muted">Distribution of mean execution time and session age on <b>${esc(j.host || currentHost())}</b></p>
      <h3>⏱ Histogram of query times (mean exec, from pg_stat_statements)</h3>
      <div class="chart-box"><canvas id="chart-qhist" height="140"></canvas></div>
      <h3>🪑 Histogram of session times (age of client backends)</h3>
      <div class="chart-box"><canvas id="chart-shist" height="140"></canvas></div>
      ${!j.query_time?.length ? '<p class="hint">pg_stat_statements is not loaded — query-time histogram unavailable.</p>' : ''}`;
    histoChart('qhist', j.query_time, 'queries');
    histoChart('shist', j.session_time, 'sessions');
    setStatus('idle', 'histograms ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Top errors (most-frequent log lines) -------
async function loadTopErrors() {
  setStatus('loading', 'loading top errors');
  const pane = $('pane-toperr');
  try {
    const j = await api('/api/pgbadger/top_errors');
    const counts = j.counts || {};
    const total = (counts.PANIC||0)+(counts.FATAL||0)+(counts.ERROR||0)+(counts.WARNING||0);
    let html = `
      <p class="muted">Log file: <code>${esc(j.path || '—')}</code> on <b>${esc(j.host || currentHost())}</b></p>
      <div class="kpi-grid">
        ${kpi('Total events', fmtNum(total))}
        ${kpi('PANIC',   fmtNum(counts.PANIC||0))}
        ${kpi('FATAL',   fmtNum(counts.FATAL||0))}
        ${kpi('ERROR',   fmtNum(counts.ERROR||0))}
        ${kpi('WARNING', fmtNum(counts.WARNING||0))}
      </div>
      <h3>🔥 Most frequent error messages (grouped)</h3>`;
    if (j.examples?.length) {
      html += `<table class="grid-table"><thead><tr>
        <th>Count</th><th>Level</th><th>Message</th></tr></thead>
        <tbody>${j.examples.map(e => `<tr class="${e.level==='FATAL'?'critical':e.level==='ERROR'?'warn':''}">
          <td><strong>${fmtNum(e.n)}</strong></td>
          <td><span class="ai-rec-sev" style="background:${e.level==='FATAL'?'#b91c1c':e.level==='ERROR'?'#a16207':'#1e40af'};color:#fff">${esc(e.level)}</span></td>
          <td><code>${esc(e.msg)}</code></td>
        </tr>`).join('')}</tbody></table>`;
    } else { html += '<p class="ok">✅ No errors in the log tail.</p>'; }
    pane.innerHTML = html;
    setStatus('idle', 'top errors ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Workload distribution pies -------
function pieFor(canvasId, rows, key, title) {
  destroyChart(canvasId);
  if (!rows || !rows.length) return null;
  charts[canvasId] = new Chart($(canvasId), {
    type: 'doughnut',
    data: { labels: rows.map(r => String(r[key] ?? '?')),
            datasets: [{ data: rows.map(r => r.n), backgroundColor: COLORS }] },
    options: { plugins: { legend: { position: 'right' }, title: { display: !!title, text: title } } },
  });
  return charts[canvasId];
}

async function loadWorkload() {
  setStatus('loading', 'loading workload distribution');
  const pane = $('pane-work');
  try {
    const j = await api('/api/pgbadger/workload');
    pane.innerHTML = `
      <p class="muted">Live distribution of <b>${esc(j.host || currentHost())}</b> by user / app / db / client</p>
      <div class="pie-grid">
        <div class="chart-box" style="max-width:260px"><canvas id="pie-qu" height="160"></canvas></div>
        <div class="chart-box" style="max-width:260px"><canvas id="pie-su" height="160"></canvas></div>
        <div class="chart-box" style="max-width:260px"><canvas id="pie-cdb" height="160"></canvas></div>
        <div class="chart-box" style="max-width:260px"><canvas id="pie-cu" height="160"></canvas></div>
        <div class="chart-box" style="max-width:260px"><canvas id="pie-cc" height="160"></canvas></div>
      </div>
      <p class="hint">The top-5 client list is bounded so the doughnut stays readable. The full client list is in <code>/api/pg/connections</code>.</p>`;
    pieFor('pie-qu',  j.queries_by_user, 'usename', 'Queries by user');
    pieFor('pie-su',  j.sessions_by_app, 'app',     'Sessions by app');
    pieFor('pie-cdb', j.conns_by_db,     'datname', 'Connections by db');
    pieFor('pie-cu',  j.conns_by_user,   'usename', 'Connections by user');
    pieFor('pie-cc',  j.conns_by_client, 'client',  'Connections by client (top 10)');
    setStatus('idle', 'workload ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Hourly / 5-min time-series -------
async function loadHourly() {
  setStatus('loading', 'loading hourly time-series');
  const pane = $('pane-hourly');
  try {
    const j = await api('/api/pgbadger/hourly');
    const db0 = (j.database && j.database[0]) || {};
    const cp0 = (j.checkpointer && j.checkpointer[0]) || {};
    const w0  = (j.wal && j.wal[0]) || {};
    pane.innerHTML = `
      <p class="muted">Cumulative pg_stat_* snapshot for <b>${esc(j.host || currentHost())}</b>. pg_stat views don't keep history; integrate a TSDB to get true 5-min buckets like pgBadger.</p>
      <h3>📊 SQL queries statistics</h3>
      <div class="kpi-grid">
        ${kpi('xact_commit',      fmtNum(db0.xact_commit))}
        ${kpi('xact_rollback',    fmtNum(db0.xact_rollback))}
        ${kpi('blks_read',        fmtNum(db0.blks_read))}
        ${kpi('blks_hit',         fmtNum(db0.blks_hit))}
        ${kpi('temp_files',       fmtNum(db0.temp_files))}
        ${kpi('temp_bytes',       fmtBytes(db0.temp_bytes))}
        ${kpi('deadlocks',        fmtNum(db0.deadlocks))}
        ${kpi('conflicts',        fmtNum(db0.conflicts))}
      </div>
      <h3>🛑 Checkpoints statistics</h3>
      <div class="kpi-grid">
        ${kpi('Timed checkpoints',   fmtNum(cp0.num_timed))}
        ${kpi('Requested checkpoints',fmtNum(cp0.num_requested))}
        ${kpi('Buffers written',     fmtNum(cp0.buffers_written))}
        ${kpi('Write time (ms)',     fmtNum(cp0.write_time))}
      </div>
      <h3>🧹 Autovacuum / autoanalyze &amp; WAL</h3>
      <div class="kpi-grid">
        ${kpi('WAL records', fmtNum(w0.wal_records))}
        ${kpi('WAL FPI',     fmtNum(w0.wal_fpi))}
        ${kpi('WAL bytes',   fmtBytes(w0.wal_bytes))}
      </div>
      <h3>🚨 Error events (see Top errors tab)</h3>
      <p class="muted">Cross-reference with the <a href="#toperr" data-act-tab="toperr">🚨 Top errors</a> tab for grouped log lines.</p>
      <p class="hint">${esc(j.note || '')}</p>`;
    setStatus('idle', 'hourly ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- PgBouncer (placeholder) -------
async function loadPgbouncer() {
  setStatus('loading', 'loading PgBouncer report');
  const pane = $('pane-pgb');
  try {
    const j = await api('/api/pgbadger/pgbouncer');
    if (!j.available) {
      pane.innerHTML = `<div class="empty">ℹ️ ${esc(j.reason || 'PgBouncer not configured')}</div>`;
      setStatus('idle', 'pgbouncer not available'); return;
    }
    pane.innerHTML = '<p class="muted">PgBouncer overview.</p>';
    setStatus('idle', 'pgbouncer ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Error events -------
async function loadErrors() {
  setStatus('loading', 'tailing PostgreSQL log for errors');
  const pane = $('pane-errors');
  try {
    const j = await api('/api/pg/error_events');
    const counts = j.counts || {};
    const total = (counts.PANIC||0) + (counts.FATAL||0) + (counts.ERROR||0) + (counts.WARNING||0);
    let html = `
      <p class="muted">Log file: <code>${esc(j.path || '—')}</code> on <b>${esc(j.host || currentHost())}</b></p>
      <div class="kpi-grid">
        ${kpi('Total events', fmtNum(total))}
        ${kpi('PANIC', fmtNum(counts.PANIC), counts.PANIC ? '🔴 critical' : '✅ none')}
        ${kpi('FATAL', fmtNum(counts.FATAL), counts.FATAL ? '🔴 critical' : '✅ none')}
        ${kpi('ERROR', fmtNum(counts.ERROR), counts.ERROR ? '🟡 review' : '✅ none')}
        ${kpi('WARNING', fmtNum(counts.WARNING), counts.WARNING ? '🟡 review' : '✅ none')}
      </div>
      <h3>Severity mix (last 2000 log lines)</h3>
      <div class="chart-box" style="max-width:340px"><canvas id="chart-errors" height="200"></canvas></div>
      <h3>Most recent error samples</h3>`;
    const ex = j.examples || {};
    for (const lvl of ['FATAL','ERROR','WARNING','PANIC']) {
      const arr = ex[lvl] || [];
      if (!arr.length) continue;
      html += `<h3 style="text-transform:uppercase;letter-spacing:.05em;color:${lvl==='FATAL'?'var(--err)':'var(--warn)'}">${lvl}</h3>
        <ul class="recs">${arr.map(m => `<li class="rec ${lvl==='FATAL'?'critical':'warning'}"><div class="rec-detail"><code>${esc(m)}</code></div></li>`).join('')}</ul>`;
    }
    pane.innerHTML = html;
    destroyChart('errors');
    charts.errors = new Chart($('chart-errors'), {
      type: 'doughnut',
      data: { labels: ['FATAL','ERROR','WARNING','PANIC'],
              datasets: [{ data: [counts.FATAL||0, counts.ERROR||0, counts.WARNING||0, counts.PANIC||0],
                           backgroundColor: [COLORS[3], COLORS[2], COLORS[1], '#7c2d12'] }] },
      options: { plugins: { legend: { position: 'bottom' } } },
    });
    setStatus('idle', 'errors ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Overall statistics (pgBadger) -------
async function loadOverall() {
  setStatus('loading', 'loading overall statistics');
  const pane = $('pane-overall');
  try {
    const r = await api('/api/pg/overview');
    const r0 = r.row || {};
    let html = `
      <p class="muted">Snapshot of <b>${esc(r.host || currentHost())}</b> at ${esc(r0.now || '')}</p>
      <div class="kpi-grid">
        ${kpi('Connections', fmtNum(r0.current_conns) + ' / ' + fmtNum(r0.max_conns), '%' + (r0.max_conns ? (r0.current_conns/r0.max_conns*100).toFixed(1) : '—') + ' of max')}
        ${kpi('Transactions', fmtNum(r0.total_xact), 'commits + rollbacks')}
        ${kpi('Rows returned/fetched', fmtNum(r0.total_rows))}
        ${kpi('Cache hit', (r0.cache_hit_pct ?? '—') + '%', 'target ≥ 99%')}
        ${kpi('Temp written', fmtBytes(r0.temp_bytes), 'since stats reset')}
        ${kpi('Conflicts', fmtNum(r0.conflicts))}
        ${kpi('Deadlocks', fmtNum(r0.deadlocks))}
        ${kpi('Uptime since', esc(r0.uptime_since || '—'))}
      </div>`;
    pane.innerHTML = html;
    setStatus('idle', 'overall ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Per-database stats (pgBadger) -------
async function loadDbStats() {
  setStatus('loading', 'loading per-database stats');
  const pane = $('pane-dbstats');
  try {
    const j = await api('/api/pg/database_stats');
    const rows = j.databases || [];
    if (!rows.length) { pane.innerHTML = '<p class="muted">No data.</p>'; setStatus('idle', 'no db stats'); return; }
    let html = `<p class="muted">${rows.length} database(s) on <b>${esc(j.host || currentHost())}</b></p>
      <div class="chart-box" style="max-width:520px"><canvas id="chart-db-cache" height="160"></canvas></div>
      <h3>Per-database rollup</h3>
      <table class="kv"><thead><tr><th>database</th><th>size</th><th>commits</th><th>rollbacks</th>
        <th>cache hit</th><th>tup returned</th><th>tup inserted</th>
        <th>tup updated</th><th>tup deleted</th><th>temp</th><th>deadlocks</th></tr></thead><tbody>`;
    for (const r of rows) {
      html += `<tr>
        <td><b>${esc(r.datname)}</b></td>
        <td>${esc(r.size || '—')}</td>
        <td>${fmtNum(r.xact_commit)}</td>
        <td>${fmtNum(r.xact_rollback)}</td>
        <td>${r.cache_hit_pct ?? '—'}%</td>
        <td>${fmtNum(r.tup_returned)}</td>
        <td>${fmtNum(r.tup_inserted)}</td>
        <td>${fmtNum(r.tup_updated)}</td>
        <td>${fmtNum(r.tup_deleted)}</td>
        <td>${esc(r.temp_pretty || '—')}</td>
        <td>${fmtNum(r.deadlocks)}</td>
      </tr>`;
    }
    html += '</tbody></table>';
    pane.innerHTML = html;
    destroyChart('db-cache');
    charts['db-cache'] = new Chart($('chart-db-cache'), {
      type: 'bar',
      data: { labels: rows.map(r => r.datname),
              datasets: [{ label: 'cache hit %', data: rows.map(r => r.cache_hit_pct || 0),
                           backgroundColor: COLORS[1] }] },
      options: { plugins: { legend: { display: false } }, scales: { y: { min: 0, max: 100 } } },
    });
    setStatus('idle', 'db stats ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Connections (pgBadger) -------
async function loadConnections() {
  setStatus('loading', 'loading connections');
  const pane = $('pane-conn');
  try {
    const j = await api('/api/pg/connections');
    pane.innerHTML = `
      <p class="muted">Current connection distribution on <b>${esc(j.host || currentHost())}</b></p>
      <div class="conn-grid">
        <div><h3>By database</h3><div class="chart-box"><canvas id="chart-conn-db" height="80"></canvas></div></div>
        <div><h3>By user</h3>    <div class="chart-box"><canvas id="chart-conn-user" height="80"></canvas></div></div>
        <div><h3>By state</h3>   <div class="chart-box"><canvas id="chart-conn-state" height="60"></canvas></div></div>
        <div><h3>By client</h3>  <div class="chart-box"><canvas id="chart-conn-client" height="60"></canvas></div></div>
      </div>`;
    const bar = (name, key, target) => {
      const rows = (j[key] || []).slice(0, 8);
      if (!rows.length) { $(target).parentElement.innerHTML += '<p class="muted">No data.</p>'; return; }
      destroyChart(name);
      charts[name] = new Chart($(target), {
        type: 'bar',
        data: { labels: rows.map(r => r[Object.keys(r)[0]] || '?'),
                datasets: [{ label: 'conns', data: rows.map(r => r.n), backgroundColor: COLORS[0] }] },
        options: { indexAxis: 'y', plugins: { legend: { display: false } },
                   scales: { x: { ticks: { precision: 0 } } } },
      });
    };
    bar('conn-db',     'by_db',     'chart-conn-db');
    bar('conn-user',   'by_user',   'chart-conn-user');
    bar('conn-state',  'by_state',  'chart-conn-state');
    bar('conn-client', 'by_client', 'chart-conn-client');
    setStatus('idle', 'connections ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Sessions (pg_stat_activity) -------
async function loadSessions() {
  setStatus('loading', 'loading sessions');
  const pane = $('pane-sess');
  try {
    const j = await api('/api/pg/sessions');
    const rows = j.sessions || [];
    let html = `<p class="muted">${rows.length} client backend(s) on <b>${esc(j.host || currentHost())}</b></p>`;
    if (rows.length) {
      html += '<table class="kv"><thead><tr><th>pid</th><th>user</th><th>db</th><th>app</th><th>client</th><th>state</th><th>wait</th><th>backend age</th><th>query age</th><th>query</th></tr></thead><tbody>';
      for (const r of rows.slice(0, 80)) {
        const wait = [r.wait_event_type, r.wait_event].filter(Boolean).join('/') || '—';
        html += `<tr>
          <td>${r.pid || '—'}</td><td>${esc(r.usename)}</td><td>${esc(r.datname)}</td>
          <td>${esc(r.application_name || '')}</td>
          <td><code>${esc(r.client_addr || '')}</code></td>
          <td>${esc(r.state || '')}</td>
          <td>${esc(wait)}</td>
          <td>${fmtSec(r.backend_age_s)}</td>
          <td>${fmtSec(r.query_age_s)}</td>
          <td><code>${esc((r.query || '').slice(0, 200))}</code></td>
        </tr>`;
      }
      html += '</tbody></table>';
    } else { html += '<p class="muted">No sessions.</p>'; }
    pane.innerHTML = html;
    setStatus('idle', 'sessions ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Query types distribution -------
async function loadQueryTypes() {
  setStatus('loading', 'loading query types');
  const pane = $('pane-qtypes');
  try {
    const j = await api('/api/pg/query_types');
    const rows = j.types || [];
    if (!rows.length) { pane.innerHTML = '<p class="muted">No queries observed yet.</p>'; setStatus('idle', 'no query types'); return; }
    const total = rows.reduce((a, b) => a + (b.n || 0), 0);
    let html = `<p class="muted">${fmtNum(total)} statement(s) classified on <b>${esc(j.host || currentHost())}</b></p>
      <div class="kpi-grid">${rows.map(r => kpi(r.qtype, fmtNum(r.n), total ? (r.n/total*100).toFixed(1)+'%' : '')).join('')}</div>
      <h3>Distribution</h3>
      <div class="chart-box" style="max-width:340px"><canvas id="chart-qtypes" height="200"></canvas></div>`;
    pane.innerHTML = html;
    destroyChart('qtypes');
    charts.qtypes = new Chart($('chart-qtypes'), {
      type: 'doughnut',
      data: { labels: rows.map(r => r.qtype),
              datasets: [{ data: rows.map(r => r.n), backgroundColor: COLORS }] },
      options: { plugins: { legend: { position: 'right' } } },
    });
    setStatus('idle', 'query types ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Temp files (pgBadger) -------
async function loadTempFiles() {
  setStatus('loading', 'loading temp file usage');
  const pane = $('pane-temp');
  try {
    const j = await api('/api/pg/temp_files');
    const rows = j.databases || [];
    const total = rows.reduce((a, b) => a + (b.temp_bytes || 0), 0);
    let html = `<p class="muted">Temp files written to disk by queries that spilled work_mem on <b>${esc(j.host || currentHost())}</b></p>
      <div class="kpi-grid">
        ${kpi('Total temp', fmtBytes(total))}
        ${kpi('Databases', rows.length)}
      </div>
      <h3>Per database</h3>
      <table class="kv"><thead><tr><th>database</th><th>temp files</th><th>temp size</th></tr></thead><tbody>`;
    for (const r of rows) {
      html += `<tr><td><b>${esc(r.datname)}</b></td><td>${fmtNum(r.temp_files)}</td><td>${esc(r.temp_pretty || fmtBytes(r.temp_bytes))}</td></tr>`;
    }
    html += '</tbody></table>';
    pane.innerHTML = html;
    setStatus('idle', 'temp files ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Background writer / WAL -------
async function loadBgwriter() {
  setStatus('loading', 'loading background writer / WAL');
  const pane = $('pane-bgwriter');
  try {
    const j = await api('/api/pg/bgwriter');
    const bg = j.bgwriter || {};
    const cp = j.checkpointer || {};
    const w  = j.wal || {};
    let html = `
      <p class="muted">Background writer, checkpointer, and WAL activity on <b>${esc(j.host || currentHost())}</b></p>
      <h3>Background writer</h3>
      <div class="kpi-grid">
        ${kpi('Buffers clean', fmtNum(bg.buffers_clean))}
        ${kpi('Max written clean', fmtNum(bg.maxwritten_clean), 'stopped cleaning')}
        ${kpi('Buffers alloc', fmtNum(bg.buffers_alloc))}
      </div>
      <h3>Checkpointer</h3>
      <div class="kpi-grid">
        ${kpi('Timed', fmtNum(cp.num_timed), 'scheduled')}
        ${kpi('Requested', fmtNum(cp.num_requested), 'forced by WAL pressure')}
        ${kpi('Buffers written', fmtNum(cp.buffers_written))}
        ${kpi('Write time', cp.write_time != null ? (cp.write_time/1000).toFixed(1)+'s' : '—')}
        ${kpi('Sync time', cp.sync_time != null ? (cp.sync_time/1000).toFixed(1)+'s' : '—')}
        ${kpi('Restartpoints done', fmtNum(cp.restartpoints_done))}
      </div>
      <h3>WAL</h3>
      <div class="kpi-grid">
        ${kpi('WAL records', fmtNum(w.wal_records))}
        ${kpi('WAL FPI', fmtNum(w.wal_fpi), 'full-page images')}
        ${kpi('WAL bytes', fmtBytes(w.wal_bytes))}
        ${kpi('WAL write', fmtNum(w.wal_write))}
        ${kpi('WAL sync', fmtNum(w.wal_sync))}
        ${kpi('Buffers full', fmtNum(w.wal_buffers_full), 'WAL buffers reused')}
      </div>
      <p class="muted">Stats reset: <code>${esc(bg.stats_reset || cp.stats_reset || '—')}</code></p>`;
    pane.innerHTML = html;
    setStatus('idle', 'background writer ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- Replication lag -------
async function loadReplication() {
  setStatus('loading', 'loading replication state');
  const pane = $('pane-repl');
  try {
    const j = await api('/api/pg/replication_lag');
    const rows = j.replicas || [];
    if (!rows.length) {
      pane.innerHTML = `<p class="muted">No replicas attached to <b>${esc(j.host || currentHost())}</b> right now.
        This node is a replica or all replicas are disconnected.</p>`;
      setStatus('idle', 'no replicas');
      return;
    }
    let html = `<p class="muted">${rows.length} replica(s) connected to <b>${esc(j.host || currentHost())}</b></p>
      <h3>Replay lag (seconds)</h3>
      <div class="chart-box"><canvas id="chart-repl" height="120"></canvas></div>
      <h3>Per-replica detail</h3>
      <table class="kv"><thead><tr><th>client_addr</th><th>state</th><th>sync_state</th>
        <th>sync_priority</th><th>replay_lag_s</th><th>sent_lsn</th><th>replay_lsn</th><th>write_lag</th><th>flush_lag</th><th>replay_lag</th></tr></thead><tbody>`;
    for (const r of rows) {
      html += `<tr>
        <td><code>${esc(r.client_addr || '')}</code></td>
        <td>${esc(r.state || '')}</td>
        <td>${esc(r.sync_state || '')}</td>
        <td>${fmtNum(r.sync_priority)}</td>
        <td>${fmtSec(r.replay_lag_s)}</td>
        <td><code>${esc(r.sent_lsn || '')}</code></td>
        <td><code>${esc(r.replay_lsn || '')}</code></td>
        <td>${fmtSec(r.write_lag_s)}</td>
        <td>${fmtSec(r.flush_lag_s)}</td>
        <td>${fmtSec(r.replay_lag_s)}</td>
      </tr>`;
    }
    html += '</tbody></table>';
    pane.innerHTML = html;
    destroyChart('repl');
    charts.repl = new Chart($('chart-repl'), {
      type: 'bar',
      data: { labels: rows.map(r => r.client_addr || '?'),
              datasets: [{ label: 'replay lag (s)', data: rows.map(r => r.replay_lag_s || 0), backgroundColor: COLORS[0] }] },
      options: { plugins: { legend: { display: false } } },
    });
    setStatus('idle', 'replication ready');
  } catch (e) {
    pane.innerHTML = `<pre style="color:var(--err)">${esc(String(e))}</pre>`;
    setStatus('error', String(e));
  }
}

// ------- init -------
$('db-input').addEventListener('change', () => {
  currentDb = $('db-input').value || 'postgres';
  refreshSchemaList();
});
$('db-input').value = currentDb;
$('schema-select').value = currentSchema;

loadHosts();
