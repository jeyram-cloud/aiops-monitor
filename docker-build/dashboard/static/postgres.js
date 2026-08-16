// PostgreSQL Manager & Monitor — front-end
// Calls /api/pg/* endpoints and renders results.
const $ = (id) => document.getElementById(id);

let autoOn = true;
let timer  = null;

let host = '';
let statesDough, waitBar, replagBar, walTrend;
const walHistory = [];   // [{ts, writes, fsyncs, records}]
const COLORS = ['#2dd4bf','#60a5fa','#a78bfa','#f472b6','#fb923c','#facc15'];

function fmtBytes(n) { if (n == null) return '—'; if (n < 1024) return n + ' B'; if (n < 1024*1024) return (n/1024).toFixed(1) + ' KB'; if (n < 1024*1024*1024) return (n/1024/1024).toFixed(1) + ' MB'; return (n/1024/1024/1024).toFixed(2) + ' GB'; }
function fmtSize(n) { if (n == null) return '—'; if (typeof n === 'string') return n; return fmtBytes(Number(n)); }
function fmtNum(n)  { if (n == null) return '—'; const v = Number(n); return Number.isNaN(v) ? esc(n) : v.toLocaleString(); }
function fmtSec(s)  { if (s == null) return '—'; if (typeof s === 'number') return s.toFixed(0)+'s'; return s; }
function esc(s)     { return (s == null ? '' : String(s)).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function age(interval) { if (!interval) return '—'; return esc(interval); }

function currentHost() { return $('host-select').value; }
function setStatus(kind, text) { const s = $('status'); s.className = 'status ' + kind; s.textContent = text; }

async function api(path, opts) {
  const sep = path.includes('?') ? '&' : '?';
  const url = path + (path.startsWith('/api/') && !path.includes('host=') ? sep + 'host=' + encodeURIComponent(currentHost()) : '');
  const r = await fetch(url, opts || {});
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}
async function post(path) { return api(path, { method: 'POST' }); }

function baseOpts(extra={}) {
  return {
    responsive: true,
    maintainAspectRatio: false,
    animation: { duration: 400 },
    plugins: { legend: { labels: { color: '#e6e8ec' } }, ...(extra.plugins || {}) },
    scales: {
      x: { ticks: { color: '#8b95a3' }, grid: { color: '#232a36' }, ...(extra.scales?.x || {}) },
      y: { ticks: { color: '#8b95a3' }, grid: { color: '#232a36' }, beginAtZero: true, ...(extra.scales?.y || {}) },
    },
  };
}

function initCharts() {
  statesDough = new Chart($('pg-states-dough'), {
    type: 'doughnut',
    data: { labels: [], datasets: [{ data: [], backgroundColor: COLORS }] },
    options: { responsive: true, maintainAspectRatio: false, animation: { duration: 400 },
               plugins: { legend: { position: 'bottom', labels: { color: '#e6e8ec' } } } },
  });
  waitBar = new Chart($('pg-wait-bar'), {
    type: 'bar',
    data: { labels: [], datasets: [{ label: 'Sessions', data: [], backgroundColor: '#60a5fa' }] },
    options: baseOpts(),
  });
  replagBar = new Chart($('pg-replag-bar'), {
    type: 'bar',
    data: { labels: [], datasets: [{ label: 'Replay Lag (s)', data: [], backgroundColor: '#2dd4bf' }] },
    options: baseOpts(),
  });
  walTrend = new Chart($('pg-wal-trend'), {
    type: 'line',
    data: { labels: [], datasets: [
      { label: 'WAL writes/sec',  data: [], borderColor: '#2dd4bf', backgroundColor: 'transparent', tension: 0.3 },
      { label: 'WAL fsyncs/sec',  data: [], borderColor: '#a78bfa', backgroundColor: 'transparent', tension: 0.3 },
    ] },
    options: baseOpts(),
  });
}

async function loadHosts() {
  // Fetch the host list and the current Patroni leader in parallel.  We
  // default to the leader because DDL (CREATE INDEX, etc.) only works on
  // the leader — a replica would return "cannot execute in a read-only
  // transaction" and look like a server error to the user.
  const [hr, lr] = await Promise.all([
    fetch('/api/pg/hosts').then(r => r.json()),
    fetch('/api/pg/leader').then(r => r.json()).catch(() => ({})),
  ]);
  const leader = (lr && lr.name) || '';
  const sel = $('host-select');
  sel.innerHTML = (hr || []).map(h => {
    const tag = h.name === leader ? ' ⭐ leader' : '';
    return `<option value="${esc(h.host)}">${esc(h.name)} (${esc(h.host)})${tag}</option>`;
  }).join('');
  if (leader) sel.value = (hr || []).find(h => h.name === leader)?.host || sel.value;
  host = sel.value;
  // Mirror into the AI Performance Report "Server" selector (uses host
  // name as the value so it lines up with /api/pg/ai/report?host=).
  const perfSel = $('perf-host-select');
  if (perfSel) {
    perfSel.innerHTML = (hr || []).map(h => {
      const tag = h.name === leader ? ' ⭐ leader' : '';
      return `<option value="${esc(h.name)}">${esc(h.name)} (${esc(h.host)})${tag}</option>`;
    }).join('');
    perfSel.value = leader || (hr && hr[0] && hr[0].name) || perfSel.value;
    perfSel.addEventListener('change', () => {
      // When the user picks a different server, refresh the DB + schema
      // selectors so they match the new target.
      const dbSel = $('perf-db-select');
      if (dbSel) dbSel.value = dbSel.options[0]?.value || 'postgres';
      $('host-select').value = (hr || []).find(h => h.name === perfSel.value)?.host || $('host-select').value;
      host = $('host-select').value;
      loadSchemas();
      refresh();
    });
  }
  sel.addEventListener('change', () => {
    host = sel.value;
    // Keep the AI Performance Report server dropdown in sync.
    if (perfSel) {
      const h = (hr || []).find(x => x.host === sel.value);
      if (h) perfSel.value = h.name;
    }
    refresh();
  });
}

function setDetect(j) {
  const pkgs = (j.packages || []).slice(0, 40);
  const bins = (j.binaries || []).slice(0, 40);
  const svcs = (j.services || []).slice(0, 40);
  const acts = (j.active   || []).slice(0, 40);
  const runs = (j.running  || []).slice(0, 20);
  const ok = j.ok !== false;
  $('pg-detect').innerHTML = `
    <h4>psql version</h4><div>${esc(j.psql_version || 'not found')}</div>
    <h4>Packages (${pkgs.length})</h4>
      <ul class="pkg-list">${pkgs.map(p => `<li>${esc(p)}</li>`).join('') || '<li><em>none</em></li>'}</ul>
    <h4>Binaries (${bins.length})</h4>
      <ul class="bin-list">${bins.map(p => `<li>${esc(p)}</li>`).join('') || '<li><em>none</em></li>'}</ul>
    <h4>Systemd units (${svcs.length})</h4>
      <ul class="svc-list">${svcs.map(p => `<li>${esc(p)}</li>`).join('') || '<li><em>none</em></li>'}</ul>
    <h4>Active (${acts.length})</h4>
      <ul class="act-list">${acts.map(p => `<li>${esc(p)}</li>`).join('') || '<li><em>none</em></li>'}</ul>
    <h4>Running (${runs.length})</h4>
      <ul class="run-list">${runs.map(p => `<li>${esc(p)}</li>`).join('') || '<li><em>none</em></li>'}</ul>
  `;
}

function setPatroniCluster(cluster) {
  if (!cluster || cluster.error) {
    $('pg-patroni').innerHTML = `<em>Patroni not reachable: ${esc((cluster && cluster.error) || 'no data')}</em>`;
    return;
  }
  const members = cluster.members || [];
  $('pg-patroni').innerHTML = `
    <div><strong>Scope:</strong> ${esc(cluster.scope || '—')} &nbsp; <strong>Status:</strong> ${esc(cluster.status || '—')}</div>
    <table class="kv" style="margin-top:0.4rem">
      <thead><tr><th>Name</th><th>Role</th><th>State</th><th>Host</th><th>Lag</th></tr></thead>
      <tbody>
      ${members.map(m => `
        <tr>
          <td>${esc(m.name)}</td>
          <td><span class="badge-state ${m.role==='master'||m.role==='leader'?'active':'idle'}">${esc(m.role)}</span></td>
          <td>${esc(m.state)}</td>
          <td>${esc(m.host || '—')}</td>
          <td>${m.lag == null ? '—' : (typeof m.lag === 'number' ? m.lag : esc(m.lag))}</td>
        </tr>`).join('')}
      </tbody>
    </table>
  `;
}

function setDatabases(j) {
  const rows = j.databases || [];
  // Populate the AI Performance Report "DB" selector so the user can
  // pick any database without typing.  Falls back to "postgres" when the
  // current host has no databases (e.g. on a freshly-provisioned replica
  // before the cluster is bootstrapped).
  const dbSel = $('perf-db-select');
  if (dbSel) {
    const prev = dbSel.value;
    dbSel.innerHTML = rows.length
      ? rows.map(r => `<option value="${esc(r.datname)}">${esc(r.datname)}</option>`).join('')
      : '<option value="postgres">postgres</option>';
    if (prev && Array.from(dbSel.options).some(o => o.value === prev)) {
      dbSel.value = prev;
    }
  }
  $('pg-databases').innerHTML = `
    <div style="margin-bottom:0.4rem"><strong>${esc(j.version || '')}</strong></div>
    <table>
      <thead><tr>
        <th>Database</th><th>Size (pretty)</th><th>Size (bytes)</th><th>Backends</th>
        <th>xact_commit</th><th>xact_rollback</th>
        <th>tup_ins/upd/del</th><th>Blks read/hit</th>
        <th>Conflicts</th><th>Deadlocks</th><th>Temp files</th>
      </tr></thead>
      <tbody>
      ${rows.map(r => `
        <tr>
          <td><strong>${esc(r.datname)}</strong></td>
          <td>${fmtSize(r.size_bytes)}</td>
          <td>${fmtNum(r.size_bytes)}</td>
          <td>${fmtNum(r.numbackends)}</td>
          <td>${fmtNum(r.xact_commit)}</td>
          <td>${fmtNum(r.xact_rollback)}</td>
          <td>${fmtNum(r.tup_inserted)} / ${fmtNum(r.tup_updated)} / ${fmtNum(r.tup_deleted)}</td>
          <td>${fmtNum(r.blks_read)} / ${fmtNum(r.blks_hit)}</td>
          <td>${fmtNum(r.conflicts)}</td>
          <td>${fmtNum(r.deadlocks)}</td>
          <td>${fmtNum(r.temp_files)}</td>
        </tr>`).join('')}
      </tbody>
    </table>
  `;
}

function setSchemas(j) {
  const s = j.schemas || [];
  $('pg-schemas').innerHTML = s.length
    ? `<ul>${s.map(x => `<li>${esc(x)}</li>`).join('')}</ul>`
    : '<em>no schemas</em>';
  const sel = $('pg-schema-select');
  const prev = sel.value;  // remember the previous selection so we don't
                           // lose the user's pick across refreshes
  sel.innerHTML = s.map(x => `<option value="${esc(x)}">${esc(x)}</option>`).join('');
  if (s.length) {
    if (prev && s.includes(prev)) {
      sel.value = prev;
    } else {
      sel.value = s.includes('public') ? 'public' : s[0];
    }
  }
  // Mirror the schema list into the AI Performance Report selector with
  // an extra "all" entry.  Keep the user's previous pick if still valid.
  const perfSel = $('perf-schema-select');
  if (perfSel) {
    const prevPerf = perfSel.value || 'all';
    perfSel.innerHTML = '<option value="all">all</option>' +
      s.map(x => `<option value="${esc(x)}">${esc(x)}</option>`).join('');
    const stillThere = Array.from(perfSel.options).some(o => o.value === prevPerf);
    perfSel.value = stillThere ? prevPerf : 'all';
  }
}

function setTables(j) {
  const rows = j.tables || [];
  const hostName = j.host || currentHost();
  const schema   = j.schema || ($('pg-schema-select')?.value || '?');
  if (j.schema_exists === false) {
    $('pg-tables').innerHTML = `
      <div class="warn" style="background:#7f1d1d;color:#fee2e2;padding:0.6rem 0.8rem;
           border-radius:6px;border:1px solid #fca5a5;font-size:0.85rem">
        ⚠️ Schema <code>${esc(schema)}</code> does not exist on
        <code>${esc(hostName)}</code> (db=<code>${esc(j.dbname || '')}</code>).
        <br>This usually means the schema only lives on another node in the
        cluster.  Switch the host selector to the Patroni leader (the
        <b>⭐ leader</b> option) and click <i>Reload Schemas</i> again.
      </div>`;
    return;
  }
  if (!rows.length) {
    $('pg-tables').innerHTML = `
      <div class="hint" style="color:#94a3b8;padding:0.4rem 0">
        <em>no tables in schema <code>${esc(schema)}</code> on
        <code>${esc(hostName)}</code> (db=<code>${esc(j.dbname || '')}</code>).</em>
      </div>`;
    return;
  }
  $('pg-tables').innerHTML = `
    <div class="hint" style="color:#94a3b8;font-size:0.74rem;margin-bottom:0.3rem">
      ${rows.length} table(s) in <code>${esc(schema)}</code> on
      <code>${esc(hostName)}</code> (db=<code>${esc(j.dbname || '')}</code>)
    </div>
    <table>
      <thead><tr>
        <th>Table</th><th>Total</th><th>Table</th><th>Index</th>
        <th>Live/Dead</th><th>Seq/Idx scan</th>
        <th>Ins/Upd/Del</th><th>Last Vacuum</th><th>Last Analyze</th>
      </tr></thead>
      <tbody>
      ${rows.map(r => `
        <tr>
          <td><strong>${esc(r.table_name)}</strong></td>
          <td>${fmtSize(r.total_bytes)}</td>
          <td>${fmtSize(r.table_bytes)}</td>
          <td>${fmtSize(r.index_bytes)}</td>
          <td>${fmtNum(r.n_live_tup)} / ${fmtNum(r.n_dead_tup)}</td>
          <td>${fmtNum(r.seq_scan)} / ${fmtNum(r.idx_scan)}</td>
          <td>${fmtNum(r.n_tup_ins)} / ${fmtNum(r.n_tup_upd)} / ${fmtNum(r.n_tup_del)}</td>
          <td>${age(r.last_autovacuum || r.last_vacuum)}</td>
          <td>${age(r.last_autoanalyze || r.last_analyze)}</td>
        </tr>`).join('')}
      </tbody>
    </table>
  `;
}

function setActivity(j) {
  const rows = j.activity || [];
  $('pg-activity').innerHTML = `
    <table>
      <thead><tr>
        <th>PID</th><th>User</th><th>App</th><th>Client</th>
        <th>State</th><th>Wait Type</th><th>Wait Event</th>
        <th>Xact age (s)</th><th>Query age (s)</th><th>Query</th><th></th>
      </tr></thead>
      <tbody>
      ${rows.map(r => {
        const cls = r.wait_event ? 'blocked' : (r.state === 'active' ? 'active' : (r.state === 'idle in transaction' ? 'long' : 'idle'));
        return `
        <tr class="${cls}">
          <td>${r.pid}</td>
          <td>${esc(r.usename)}</td>
          <td>${esc(r.application_name || '')}</td>
          <td>${esc(r.client_addr || 'local')}</td>
          <td><span class="badge-state ${r.state==='active'?'active':(r.state==='idle in transaction'?'idle-in-transaction':'idle')}">${esc(r.state || 'unknown')}</span></td>
          <td>${esc(r.wait_event_type || '—')}</td>
          <td>${esc(r.wait_event || '—')}</td>
          <td>${fmtNum(r.xact_age_s)}</td>
          <td>${fmtNum(r.query_age_s)}</td>
          <td class="qtext" title="${esc(r.query || '')}">${esc((r.query || '').slice(0, 200))}</td>
          <td><button data-cancel="${r.pid}">✕</button> <button data-term="${r.pid}">⚡</button></td>
        </tr>`;
      }).join('')}
      </tbody>
    </table>
  `;
  $('pg-activity').querySelectorAll('button[data-cancel]').forEach(b =>
    b.addEventListener('click', async () => { await post('/api/pg/cancel?pid=' + b.dataset.cancel); refresh(); }));
  $('pg-activity').querySelectorAll('button[data-term]').forEach(b =>
    b.addEventListener('click', async () => { await post('/api/pg/cancel?pid=' + b.dataset.term + '&mode=terminate'); refresh(); }));
}

function setWaitEvents(j) {
  const rows = j.wait_events || [];
  // Bar
  const labels = rows.slice(0, 20).map(r => r.wait_event_type + ':' + r.wait_event);
  const data   = rows.slice(0, 20).map(r => Number(r.sessions));
  waitBar.data.labels = labels;
  waitBar.data.datasets[0].data = data;
  waitBar.update();
  // Table
  $('pg-wait-events').innerHTML = `
    <table>
      <thead><tr><th>Wait Type</th><th>Wait Event</th><th>Sessions</th></tr></thead>
      <tbody>${rows.map(r => `<tr><td>${esc(r.wait_event_type)}</td><td>${esc(r.wait_event)}</td><td>${r.sessions}</td></tr>`).join('') || '<tr><td colspan=3><em>no waits</em></td></tr>'}</tbody>
    </table>
  `;
}

function setLocks(j) {
  const locks = j.locks || [];
  const blockers = j.blockers || [];
  $('pg-locks').innerHTML = `
    <h4 style="color:var(--accent);margin:0 0 0.4rem 0">Blocking Chains (${blockers.length})</h4>
    ${blockers.length ? `<table>
      <thead><tr><th>Blocked PID</th><th>Blocked by</th><th>Blocked query</th><th>Blocker query</th></tr></thead>
      <tbody>${blockers.map(b => `
        <tr class="blocked-row">
          <td>${b.blocked_pid} (${esc(b.blocked_user || '')})</td>
          <td>${b.blocking_pid} (${esc(b.blocking_user || '')})</td>
          <td class="qtext" title="${esc(b.blocked_query || '')}">${esc((b.blocked_query || '').slice(0, 120))}</td>
          <td class="qtext" title="${esc(b.blocking_query || '')}">${esc((b.blocking_query || '').slice(0, 120))}</td>
        </tr>`).join('')}</tbody>
    </table>` : '<em>no blocking chains</em>'}
    <h4 style="color:var(--accent);margin:0.8rem 0 0.4rem 0">All Locks (${locks.length})</h4>
    <table>
      <thead><tr><th>PID</th><th>Type</th><th>Mode</th><th>Granted</th><th>Relation</th><th>User/App</th><th>State</th><th>Wait</th><th>Query</th></tr></thead>
      <tbody>${locks.slice(0, 200).map(r => `
        <tr class="${r.granted ? '' : 'blocked-row'}">
          <td>${r.pid}</td>
          <td>${esc(r.locktype)}</td>
          <td>${esc(r.mode)}</td>
          <td>${r.granted ? '✓' : '✗'}</td>
          <td>${esc(r.rel || '—')}</td>
          <td>${esc(r.usename || '')} / ${esc(r.application_name || '')}</td>
          <td>${esc(r.state || '')}</td>
          <td>${esc((r.wait_event_type || '') + ' ' + (r.wait_event || ''))}</td>
          <td class="qtext" title="${esc(r.query || '')}">${esc((r.query || '').slice(0, 80))}</td>
        </tr>`).join('')}</tbody>
    </table>
  `;
}

function setReplication(j) {
  const reps = j.replicas || [];
  const slotRows = j.slots || [];
  const rx = j.wal_receiver || [];
  const fromPatroni = (j.patroni_replicas || []).length > 0
                      && reps.length === (j.patroni_replicas || []).length;
  // Bar — replay_lag (seconds, derived from interval)
  replagBar.data.labels = reps.map(r => r.application_name || ('pid ' + r.pid));
  replagBar.data.datasets[0].data = reps.map(r => {
    if (r.replay_lag == null) return 0;
    if (typeof r.replay_lag === 'number') return r.replay_lag;
    return 0;  // can't parse interval client-side, fall back to 0
  });
  replagBar.update();
  // Replication table
  $('pg-replication').innerHTML = `
    <div style="margin-bottom:0.4rem">
      <strong>In recovery:</strong> ${j.in_recovery ? 'YES' : 'NO (primary)'}
      &nbsp;|&nbsp; <strong>Patroni:</strong> ${j.patroni && j.patroni.scope ? esc(j.patroni.scope) : 'n/a'}
      ${fromPatroni ? '&nbsp;<span class="badge-state idle" style="font-size:0.7em">via Patroni (this node is a replica)</span>' : ''}
    </div>
    <table>
      <thead><tr>
        <th>App</th><th>Client</th><th>State</th><th>Sync</th>
        <th>Sent LSN</th><th>Replay LSN</th>
        <th>Replay lag (bytes)</th>
        <th>Replay lag</th>
      </tr></thead>
      <tbody>${reps.length ? reps.map(r => `
        <tr>
          <td>${esc(r.application_name || '')}</td>
          <td>${esc(r.client_addr || '—')}</td>
          <td>${esc(r.state || '')}</td>
          <td>${esc(r.sync_state || '')}</td>
          <td>${esc(r.sent_lsn || '')}</td>
          <td>${esc(r.replay_lsn || '')}</td>
          <td>${fmtNum(r.replay_lag_bytes)}</td>
          <td>${age(r.replay_lag)}</td>
        </tr>`).join('') : '<tr><td colspan=8><em>no replicas connected</em></td></tr>'}</tbody>
    </table>
    ${slotRows.length ? `<h4 style="color:var(--accent);margin:0.6rem 0 0.3rem 0">Replication Slots (${slotRows.length})</h4>
      <table>
        <thead><tr><th>Slot</th><th>Type</th><th>DB</th><th>Active</th><th>PID</th></tr></thead>
        <tbody>${slotRows.map(s => `<tr><td>${esc(s.slot_name)}</td><td>${esc(s.slot_type)}</td><td>${esc(s.database || '—')}</td><td>${s.active ? '✓' : '✗'}</td><td>${s.active_pid || '—'}</td></tr>`).join('')}</tbody>
      </table>` : ''}
    ${rx.length ? `<h4 style="color:var(--accent);margin:0.6rem 0 0.3rem 0">WAL Receiver (this node)</h4>
      <table>
        <thead><tr><th>PID</th><th>Status</th><th>Slot</th><th>Last msg</th></tr></thead>
        <tbody>${rx.map(r => `<tr><td>${r.pid}</td><td>${esc(r.status)}</td><td>${esc(r.slot_name || '')}</td><td>${esc(r.last_msg_receipt_time || '')}</td></tr>`).join('')}</tbody>
      </table>` : ''}
  `;
  if (j.patroni && !j.patroni.error) setPatroniCluster(j.patroni);
}

function setWalStats(j) {
  const wal = j.wal || {};
  $('pg-wal-table').innerHTML = `
    <table>
      <tbody>
        <tr><th>WAL records</th><td>${fmtNum(wal.wal_records)}</td><th>WAL FPI</th><td>${fmtNum(wal.wal_fpi)}</td></tr>
        <tr><th>WAL bytes</th><td>${fmtBytes(wal.wal_bytes)}</td><th>WAL buffers full</th><td>${fmtNum(wal.wal_buffers_full)}</td></tr>
        <tr><th>WAL writes</th><td>${fmtNum(wal.wal_writes)}</td><th>WAL write time</th><td>${wal.wal_write_time == null ? '—' : (wal.wal_write_time).toFixed(1) + 's'}</td></tr>
        <tr><th>WAL sync time</th><td>${wal.wal_sync_time == null ? '—' : (wal.wal_sync_time).toFixed(2) + 's'}</td><th>Current WAL LSN</th><td>${esc(j.current_wal || '—')}</td></tr>
      </tbody>
    </table>`;
  const cp = j.checkpointer || {};
  const bg = j.bgwriter || {};
  $('pg-bgwriter').innerHTML = `
    <table>
      <tbody>
        <tr><th>Checkpoints timed</th><td>${fmtNum(cp.num_timed)}</td><th>requested</th><td>${fmtNum(cp.num_requested)}</td></tr>
        <tr><th>Checkpoint write time</th><td>${cp.write_time == null ? '—' : cp.write_time.toFixed(1)+'s'}</td><th>sync time</th><td>${cp.sync_time == null ? '—' : cp.sync_time.toFixed(1)+'s'}</td></tr>
        <tr><th>Buffers checkpoint</th><td>${fmtNum(cp.buffers_checkpoint)}</td><th>clean</th><td>${fmtNum(cp.buffers_clean)}</td></tr>
        <tr><th>Bgwriter buffers</th><td>${fmtNum(bg.buffers_clean)}</td><th>maxwritten</th><td>${fmtNum(bg.maxwritten_clean)}</td></tr>
        <tr><th>Bgwriter backend fsync</th><td colspan=3>${fmtNum(bg.buffers_backend_fsync)}</td></tr>
      </tbody>
    </table>`;
  const io = j.io || [];
  $('pg-io').innerHTML = `
    <table>
      <thead><tr>
        <th>Backend</th><th>Object</th><th>Context</th>
        <th>Reads</th><th>Writes</th><th>Extends</th>
        <th>Hits</th><th>Evictions</th>
        <th>Read time</th><th>Write time</th>
      </tr></thead>
      <tbody>${io.map(r => `
        <tr>
          <td>${esc(r.backend_type)}</td>
          <td>${esc(r.object || '—')}</td>
          <td>${esc(r.context || '—')}</td>
          <td>${fmtNum(r.reads)}</td>
          <td>${fmtNum(r.writes)}</td>
          <td>${fmtNum(r.extends)}</td>
          <td>${fmtNum(r.hits)}</td>
          <td>${fmtNum(r.evictions)}</td>
          <td>${r.read_time == null ? '—' : r.read_time.toFixed(1)}</td>
          <td>${r.write_time == null ? '—' : r.write_time.toFixed(1)}</td>
        </tr>`).join('') || '<tr><td colspan=10><em>no I/O data (pg_stat_io may not be available)</em></td></tr>'}</tbody>
    </table>
  `;
  // WAL trend (per-second since last poll)
  const now = new Date().toLocaleTimeString();
  walHistory.push({ ts: now, writes: Number(wal.wal_writes) || 0, fsyncs: Number(wal.wal_buffers_full) || 0 });
  if (walHistory.length > 60) walHistory.shift();
  if (walHistory.length >= 2) {
    const labels = walHistory.map(h => h.ts);
    const writesPer = [], fsyncsPer = [];
    for (let i = 1; i < walHistory.length; i++) {
      writesPer.push(Math.max(0, (walHistory[i].writes  - walHistory[i-1].writes)  / 5));
      fsyncsPer.push(Math.max(0, (walHistory[i].fsyncs  - walHistory[i-1].fsyncs)  / 5));
    }
    walTrend.data.labels = labels.slice(1);
    walTrend.data.datasets[0].data = writesPer;
    walTrend.data.datasets[1].data = fsyncsPer;
    walTrend.update();
  }
}

function setProgress(j) {
  const rows = j.progress || [];
  $('pg-progress').innerHTML = rows.length ? `
    <table>
      <thead><tr><th>Op</th><th>PID</th><th>Database</th><th>Object</th><th>Phase</th><th>Total</th><th>Done</th></tr></thead>
      <tbody>${rows.map(r => `
        <tr>
          <td><strong>${esc(r.op)}</strong></td>
          <td>${r.pid}</td>
          <td>${esc(r.datname || '')}</td>
          <td>${esc(r.object || '—')}</td>
          <td>${esc(r.phase || '')}</td>
          <td>${fmtNum(r.heap_blks_total != null ? r.heap_blks_total : (r.sample_blks_total != null ? r.sample_blks_total : (r.blocks_total != null ? r.blocks_total : null)))}</td>
          <td>${fmtNum(r.heap_blks_scanned != null ? r.heap_blks_scanned : (r.sample_blks_scanned != null ? r.sample_blks_scanned : (r.blocks_done != null ? r.blocks_done : null)))}</td>
        </tr>`).join('')}</tbody>
    </table>` : '<em>no operations in progress</em>';
}

function setStatesDoughnut(j) {
  const counts = {};
  for (const r of (j.activity || [])) {
    const k = r.state || 'unknown';
    counts[k] = (counts[k] || 0) + 1;
  }
  const labels = Object.keys(counts);
  const data   = labels.map(k => counts[k]);
  statesDough.data.labels = labels;
  statesDough.data.datasets[0].data = data;
  statesDough.update();
}

async function runSql() {
  const sql = $('pg-sql').value;
  const out = $('pg-sql-out');
  out.innerHTML = '<em>running…</em>';
  try {
    const r = await fetch('/api/pg/exec?host=' + encodeURIComponent(currentHost()), {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({
        sql,
        dbname: $('pg-db-input').value || 'testdb',
        host: currentHost(),
      })
    });
    const j = await r.json();
    // 1. SELECT-style response: render rows + columns as a real table.
    if (j.columns && j.rows && j.rows.length) {
      let html = '<table class="kv"><thead><tr>' +
        j.columns.map(c => `<th>${esc(c)}</th>`).join('') + '</tr></thead><tbody>';
      for (const row of j.rows) {
        html += '<tr>' + j.columns.map(c => {
          let v = row[c];
          if (v == null) v = '—';
          else if (typeof v === 'object') v = JSON.stringify(v);
          else if (typeof v === 'string' && /^-?\d+$/.test(v)) {
            // numeric-looking strings get right-aligned via CSS
          }
          return `<td>${esc(v)}</td>`;
        }).join('') + '</tr>';
      }
      html += '</tbody></table>';
      html += `<div class="kv-meta">rows: <b>${j.row_count ?? j.rows.length}</b>`
            + (j.truncated ? ' (truncated)' : '')
            + (j.dbname ? ` &middot; db: <b>${esc(j.dbname)}</b>` : '')
            + (j.host   ? ` &middot; host: <b>${esc(j.host)}</b>` : '')
            + '</div>';
      out.innerHTML = html;
      return;
    }
    // 2. SELECT that returned 0 rows.
    if (j.columns) {
      out.innerHTML = `<div class="kv-meta">Query returned 0 rows.`
                    + (j.dbname ? ` db: <b>${esc(j.dbname)}</b>` : '')
                    + (j.host   ? ` &middot; host: <b>${esc(j.host)}</b>` : '')
                    + '</div>';
      return;
    }
    // 3. DDL/DML/utility: show command_tag, stderr, exit_code, and any other metadata.
    if (j.command_tag || j.exit_code !== undefined) {
      const ok = (j.exit_code === 0 || j.exit_code === undefined);
      const tag = j.command_tag ? esc(j.command_tag) : 'OK';
      const cls = ok ? 'kv-ok' : 'kv-err';
      let html = `<div class="kv-meta ${cls}">`
        + `<span class="pill">${tag}</span>`
        + (j.dbname ? ` db: <b>${esc(j.dbname)}</b>` : '')
        + (j.host   ? ` &middot; host: <b>${esc(j.host)}</b>` : '')
        + (j.exit_code !== undefined ? ` &middot; exit: <b>${j.exit_code}</b>` : '')
        + '</div>';
      if (j.stderr && j.stderr.trim()) {
        html += `<pre class="kv-stderr">${esc(j.stderr.trim())}</pre>`;
      }
      if (j.detail) html += `<pre class="kv-stderr">${esc(j.detail)}</pre>`;
      if (j.rows && j.rows.length) {
        html += '<table class="kv"><thead><tr>' +
          Object.keys(j.rows[0]).map(c => `<th>${esc(c)}</th>`).join('') +
          '</tr></thead><tbody>';
        for (const row of j.rows) {
          html += '<tr>' + Object.keys(j.rows[0]).map(c => {
            let v = row[c]; if (v == null) v = '—';
            else if (typeof v === 'object') v = JSON.stringify(v);
            return `<td>${esc(v)}</td>`;
          }).join('') + '</tr>';
        }
        html += '</tbody></table>';
      }
      out.innerHTML = html;
      return;
    }
    // 4. Error / unknown.
    if (j.error || j.detail) {
      out.innerHTML = `<pre class="kv-stderr">${esc(j.error || j.detail)}</pre>`;
      return;
    }
    // 5. Fallback: pretty JSON.
    out.innerHTML = `<pre>${esc(JSON.stringify(j, null, 2))}</pre>`;
  } catch (e) {
    out.innerHTML = `<pre class="kv-stderr">${esc(String(e))}</pre>`;
  }
}

async function refresh() {
  setStatus('loading', 'loading');
  try {
    const [dbs, sch, act, wait, lk, rep, wal, prog] = await Promise.all([
      api('/api/pg/databases'),
      api('/api/pg/schemas?dbname=' + encodeURIComponent($('pg-db-input').value || 'testdb')),
      api('/api/pg/activity?dbname=' + encodeURIComponent($('pg-db-input').value || 'testdb')),
      api('/api/pg/wait_events?dbname=' + encodeURIComponent($('pg-db-input').value || 'testdb')),
      api('/api/pg/locks?dbname=' + encodeURIComponent($('pg-db-input').value || 'testdb')),
      api('/api/pg/replication'),
      api('/api/pg/wal'),
      api('/api/pg/progress'),
    ]);
    setDatabases(dbs);
    setSchemas(sch);
    setStatesDoughnut(act);
    setActivity(act);
    setWaitEvents(wait);
    setLocks(lk);
    setReplication(rep);
    setWalStats(wal);
    setProgress(prog);
    $('pg-db-label').textContent = $('pg-db-input').value || 'testdb';
    $('last-updated').textContent = new Date().toLocaleTimeString();
    setStatus('ok', 'ok');
    // Cross-feed the HAProxy panel with the Patroni cluster from the rep call
    setHAClusterFromReplication(rep);
    // Refresh HAProxy/VIP/ports in parallel
    refreshHA();
  } catch (e) {
    setStatus('error', 'error');
    console.error(e);
  }
}

function scheduleRefresh() {
  if (timer) clearInterval(timer);
  if (autoOn) timer = setInterval(refresh, 5000);
}

// Auto-reload tables whenever the user changes the schema select — picking
// "company" from the dropdown should immediately show its tables without
// having to click "Reload Tables".  Same for the DB input.
function bindAutoReload() {
  const schemaSel = $('pg-schema-select');
  if (schemaSel && !schemaSel._wired) {
    schemaSel.addEventListener('change', () => loadTables());
    schemaSel._wired = true;
  }
  const dbInput = $('pg-db-input');
  if (dbInput && !dbInput._wired) {
    dbInput.addEventListener('change', () => loadSchemas());
    dbInput._wired = true;
  }
  // Also reload tables when the host selector changes — the user might have
  // just switched to the node that actually has the schema they want.
  const hostSel = $('host-select');
  if (hostSel && !hostSel._wired) {
    hostSel.addEventListener('change', () => { loadSchemas(); refresh(); refreshAI(); });
    hostSel._wired = true;
  }
}

document.querySelectorAll('button[data-act]').forEach(btn => {
  btn.addEventListener('click', async () => {
    const act = btn.dataset.act;
    if (act === 'refresh') return refresh();
    if (act === 'auto') {
      autoOn = !autoOn;
      btn.textContent = `⏱ Auto-refresh: ${autoOn ? 'ON' : 'OFF'}`;
      return scheduleRefresh();
    }
    if (act === 'detect')   return detectAction(btn);
    if (act === 'install')  return installAction(btn);
    if (act === 'patroni')  return patroniAction(btn);
    if (act === 'haproxy')  return haproxyAction(btn);
    if (act === 'clone')    return cloneAction(btn);
    if (act === 'upgrade')  return upgradeAction(btn);
    if (act === 'reboot')   return rebootAction(btn);
    if (act === 'schemas')  return loadSchemas();
    if (act === 'tables')   return loadTables();
    if (act === 'exec')     return runSql();
    if (act === 'ha-failover')       return haFailoverAction(btn);
    if (act === 'ha-restart-lb1')    return haRestartAction(btn, 'haproxy1');
    if (act === 'ha-restart-lb2')    return haRestartAction(btn, 'haproxy2');
    if (act === 'ai-refresh')        return refreshAI().then(refresh);
    if (act === 'ai-log-analyze')    return refreshAILog();
    if (act === 'perf-report')       return runPerfReport(btn);
  });
});

async function detectAction(btn) {
  btn.disabled = true;
  try {
    const j = await api('/api/pg/detect');
    setDetect(j);
  } catch (e) { alert('error: ' + e); }
  finally { btn.disabled = false; }
}

async function installAction(btn) {
  if (!confirm('Install PostgreSQL 17 (PGDG) on ' + currentHost() + '? Requires sudo over SSH.')) return;
  btn.disabled = true;
  setStatus('loading', 'installing…');
  try {
    const j = await post('/api/pg/install');
    alert('install finished. exit_code=' + j.exit_code + '\nstdout: ' + (j.stdout || '').slice(-400) + '\nstderr: ' + (j.stderr || '').slice(-400));
  } catch (e) { alert('error: ' + e); }
  finally { btn.disabled = false; refresh(); }
}

async function patroniAction(btn) {
  const etcd = prompt('etcd3 hosts (host:port,host:port)', '127.0.0.1:2379,127.0.0.1:2379,127.0.0.1:2379');
  if (!etcd) return;
  btn.disabled = true;
  try {
    const j = await post('/api/pg/patroni/setup?etcd_hosts=' + encodeURIComponent(etcd));
    alert('patroni configured. exit=' + j.exit_code);
  } catch (e) { alert('error: ' + e); }
  finally { btn.disabled = false; }
}

async function haproxyAction(btn) {
  if (!confirm('Configure HAProxy on ' + currentHost() + ' as load balancer for all Patroni nodes?')) return;
  btn.disabled = true;
  try {
    const j = await post('/api/pg/haproxy/setup');
    alert('haproxy configured. exit=' + j.exit_code);
  } catch (e) { alert('error: ' + e); }
  finally { btn.disabled = false; }
}

async function cloneAction(btn) {
  const src = prompt('Source database name', 'postgres');
  if (!src) return;
  const dst = prompt('Target database name (will be created)', src + '_clone');
  if (!dst) return;
  btn.disabled = true;
  setStatus('loading', 'cloning…');
  try {
    const j = await post('/api/pg/clone?source_db=' + encodeURIComponent(src) + '&target_db=' + encodeURIComponent(dst));
    alert('clone finished. exit=' + j.exit_code + '\nstdout tail: ' + (j.stdout || '').slice(-400));
  } catch (e) { alert('error: ' + e); }
  finally { btn.disabled = false; refresh(); }
}

async function upgradeAction(btn) {
  const ver = prompt('Target PostgreSQL major version', '17');
  if (!ver) return;
  if (!confirm('Run pg_upgrade to PG ' + ver + ' on ' + currentHost() + '? This is destructive if the new data dir is not empty.')) return;
  btn.disabled = true;
  setStatus('loading', 'upgrading… (this can take many minutes)');
  try {
    const j = await post('/api/pg/upgrade?target_version=' + encodeURIComponent(ver));
    alert('upgrade finished. exit=' + j.exit_code + '\nstdout tail: ' + (j.stdout || '').slice(-600));
  } catch (e) { alert('error: ' + e); }
  finally { btn.disabled = false; refresh(); }
}

async function rebootAction(btn) {
  if (!confirm('REBOOT ' + currentHost() + '? The SSH connection will drop.')) return;
  btn.disabled = true;
  try {
    const j = await post('/api/pg/reboot');
    alert('reboot issued. exit=' + j.exit_code + '\n' + (j.stderr || '').slice(-300));
  } catch (e) { alert('error: ' + e); }
  finally { btn.disabled = false; }
}

async function loadSchemas() {
  const j = await api('/api/pg/schemas?dbname=' + encodeURIComponent($('pg-db-input').value || 'testdb'));
  setSchemas(j);
  $('pg-db-label').textContent = $('pg-db-input').value || 'testdb';
  if (j.schemas && j.schemas.length) {
    const sel = $('pg-schema-select');
    sel.value = j.schemas.includes('public') ? 'public' : j.schemas[0];
  }
  await loadTables();
}

async function loadTables() {
  const schema = $('pg-schema-select').value || 'public';
  const dbname = $('pg-db-input').value || 'testdb';
  $('pg-tables').innerHTML = '<em style="color:#94a3b8">loading…</em>';
  try {
    const j = await api('/api/pg/tables?schema=' + encodeURIComponent(schema) + '&dbname=' + encodeURIComponent(dbname));
    setTables(j);
  } catch (e) {
    $('pg-tables').innerHTML = `<div class="err" style="color:#fca5a5">tables load failed: ${esc(String(e))}</div>`;
  }
}

// ---------- HAProxy / Keepalived / cluster entry-point ----------

function setClusterOverview(j) {
  // ---- Floating VIP pill ----
  $('pg-ha-vip').innerHTML =
    `<code style="font-size:1.05rem">${esc(j.vip)}</code>`;

  // ---- VIP owner + keepalived state/priority/role table ----
  const owners = j.vip_owners || [];
  const owner  = owners.find(o => o.is_vip_owner);
  const other  = owners.find(o => !o.is_vip_owner);
  const ownerEl = $('pg-ha-vip-owner');
  if (owner) {
    ownerEl.innerHTML =
      `<span class="badge-state active">${esc(owner.node)} (${esc(owner.host)})</span>`;
  } else {
    ownerEl.innerHTML = `<span class="badge-state idle">no VIP owner</span>`;
  }
  function parseRaw(o) {
    if (!o || !o.raw) return { state: '—', prio: '—', vrid: '—' };
    const get = (k) => (o.raw.match(new RegExp('^' + k + '\\s*(\\S+)', 'm')) || [])[1] || '—';
    return { state: get('state'), prio: get('priority'), vrid: get('virtual_router_id') };
  }
  const a = parseRaw(owner), b = parseRaw(other);

  // Build an attractive keepalived state table (was a one-liner of text)
  $('pg-ha-vip-detail').innerHTML = `
    <table class="ha-vip-table">
      <thead>
        <tr>
          <th>Node</th><th>State</th><th>Priority</th><th>VRID</th><th>Role</th>
        </tr>
      </thead>
      <tbody>
        <tr class="${owner ? 'row-leader' : ''}">
          <td><strong>${esc(owner ? owner.node : '?')}</strong> <span class="hint">${esc(owner ? owner.host : '')}</span></td>
          <td><span class="badge-state ${a.state==='MASTER'?'active':'idle'}">${esc(a.state)}</span></td>
          <td><strong>${esc(a.prio)}</strong></td>
          <td>${esc(a.vrid)}</td>
          <td>${owner ? '<span class="badge-state active">VIP owner</span>' : '<span class="badge-state idle">standby</span>'}</td>
        </tr>
        <tr class="${other ? 'row-leader' : ''}">
          <td><strong>${esc(other ? other.node : '?')}</strong> <span class="hint">${esc(other ? other.host : '')}</span></td>
          <td><span class="badge-state ${b.state==='MASTER'?'active':'idle'}">${esc(b.state)}</span></td>
          <td><strong>${esc(b.prio)}</strong></td>
          <td>${esc(b.vrid)}</td>
          <td>${other ? '<span class="badge-state active">VIP owner</span>' : '<span class="badge-state idle">standby</span>'}</td>
        </tr>
      </tbody>
    </table>`;

  // ---- Port reachability as a small table per node ----
  const ports = j.ports || [];
  const byNode = {};
  for (const p of ports) (byNode[p.node] = byNode[p.node] || []).push(p);
  $('pg-ha-ports').innerHTML = owners.map(o => {
    const ps = byNode[o.node] || [];
    const cells = ps.sort((x, y) => x.port - y.port).map(p =>
      `<span class="badge-state ${p.state==='UP'?'active':'idle'}" title="${p.node}:${p.port}">${p.port} ${esc(p.state)}</span>`
    ).join(' ');
    return `<div style="margin-bottom:0.4rem"><strong>${esc(o.node)}</strong>: ${cells || '<em>n/a</em>'}</div>`;
  }).join('') || '<em>no port data</em>';

  // ---- HAProxy access log per node as separate code blocks ----
  const logs = j.logs || [];
  $('pg-ha-log').innerHTML = logs.length
    ? logs.map(l =>
        `<div class="ha-log-block">
           <div class="ha-log-head">📄 ${esc(l.node)} <span class="hint">last ${l.lines.length} lines</span></div>
           <pre class="ha-log-body">${esc(l.lines.join('\n'))}</pre>
         </div>`
      ).join('')
    : '<em>no logs</em>';
}

function fmtBytes(n) { if (n == null) return '—'; if (n < 1024) return n + ' B'; if (n < 1024*1024) return (n/1024).toFixed(1) + ' KB'; if (n < 1024*1024*1024) return (n/1024/1024).toFixed(1) + ' MB'; return (n/1024/1024/1024).toFixed(2) + ' GB'; }

function setBackends(backends) {
  if (!backends || !backends.length) {
    $('pg-ha-backends').innerHTML = '<em>no backends</em>';
    return;
  }
  let html = '';
  for (const b of backends) {
    const portLbl = b.port ? `:${b.port}` : '';
    // Summary table at the top of each backend (was a long inline text line)
    html += `<div class="ha-backend">
      <div class="ha-backend-head">
        <h4>${esc(b.name)} ${portLbl ? `<code>${portLbl}</code>` : ''}</h4>
        <table class="ha-backend-meta">
          <thead><tr><th>BACK</th><th>FRONT</th><th>cur</th><th>smax</th><th>stot</th></tr></thead>
          <tbody><tr>
            <td><span class="badge-state ${b.back_status==='UP'?'active':(b.back_status==='DOWN'?'idle':'')}">${esc(b.back_status||'—')}</span></td>
            <td><span class="badge-state ${b.front_status==='OPEN'?'active':'idle'}">${esc(b.front_status||'—')}</span></td>
            <td>${esc(b.back_scur ?? '—')}</td>
            <td>${esc(b.back_smax ?? '—')}</td>
            <td>${esc(b.back_stot ?? '—')}</td>
          </tr></tbody>
        </table>
      </div>`;
    if (b.servers && b.servers.length) {
      html += `
        <table class="ha-servers">
          <thead><tr>
            <th>Server</th><th>Addr</th><th>Status</th><th>Check</th>
            <th>Weight</th><th>Cur</th><th>Max</th><th>Total</th>
            <th>Downtime</th>
          </tr></thead>
          <tbody>${b.servers.map(s => `
            <tr class="${s.status==='UP'?'srv-up':(s.status==='DOWN'?'srv-down':'')}">
              <td><strong>${esc(s.name)}</strong></td>
              <td>${esc(s.addr || '—')}</td>
              <td><span class="badge-state ${s.status==='UP'?'active':(s.status==='DOWN'?'idle':'')}">${esc(s.status||'—')}</span></td>
              <td>${esc(s.check || '—')}</td>
              <td>${esc(s.weight ?? '—')}</td>
              <td>${esc(s.scur ?? '—')}</td>
              <td>${esc(s.smax ?? '—')}</td>
              <td>${esc(s.stot ?? '—')}</td>
              <td>${s.downtime ? Math.floor(s.downtime)+'s' : '—'}</td>
            </tr>`).join('')}</tbody>
        </table>`;
    }
    html += '</div>';
  }
  $('pg-ha-backends').innerHTML = html;
}

function setHAClusterFromReplication(rep) {
  // rep may have j.patroni populated from the existing /api/pg/replication call.
  const el = $('pg-ha-cluster');
  if (!rep || !rep.patroni || rep.patroni.error) {
    el.innerHTML = `<em>Patroni not reachable from ${esc(currentHost())}: ${esc((rep && rep.patroni && rep.patroni.error) || 'no data')}</em>`;
    return;
  }
  const members = (rep.patroni.members || []).slice().sort((a, b) => {
    const rank = (m) => (m.role === 'master' || m.role === 'leader') ? 0 : 1;
    return rank(a) - rank(b) || (a.name||'').localeCompare(b.name||'');
  });
  el.innerHTML = `
    <div style="margin-bottom:0.4rem">
      <strong>${esc(rep.patroni.scope || '—')}</strong> — ${esc(rep.patroni.status || '—')}
    </div>
    <table>
      <thead><tr>
        <th>Name</th><th>Role</th><th>State</th><th>Host</th>
        <th>TL</th><th>Lag (MB)</th><th>Last seen</th>
      </tr></thead>
      <tbody>${members.map(m => `
        <tr class="${(m.role==='master'||m.role==='leader')?'leader-row':''}">
          <td><strong>${esc(m.name)}</strong></td>
          <td><span class="badge-state ${(m.role==='master'||m.role==='leader')?'active':'idle'}">${esc(m.role)}</span></td>
          <td>${esc(m.state)}</td>
          <td>${esc(m.host || '—')}</td>
          <td>${m.timeline_id ?? '—'}</td>
          <td>${m.lag == null ? '—' : (typeof m.lag === 'number' ? (m.lag/1048576).toFixed(2) : esc(m.lag))}</td>
          <td>${esc(m.last_updated || '—')}</td>
        </tr>`).join('')}</tbody>
    </table>`;
}

async function refreshHA() {
  try {
    const [ov, bs] = await Promise.all([
      fetch('/api/pg/cluster/overview').then(r => r.json()),
      fetch('/api/pg/cluster/backends').then(r => r.json()),
    ]);
    setClusterOverview(ov);
    setBackends(bs.backends);
  } catch (e) {
    console.error('haproxy refresh failed', e);
  }
}

async function haFailoverAction(btn) {
  if (!confirm('Trigger Patroni manual failover → pgnode2? This will promote pgnode2 and cause a brief write interruption.')) return;
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '⏳ failing over…';
  try {
    const r = await fetch('/api/pg/cluster/failover?target=pgnode2&ssh_node=haproxy1', { method: 'POST' });
    const j = await r.json();
    if (!r.ok) throw new Error(j.detail || JSON.stringify(j));
    alert('failover command done. tail:\n' + (j.stdout || '').slice(-400) + '\n' + (j.stderr || '').slice(-400));
    setTimeout(refresh, 1500);
    setTimeout(refreshHA, 2500);
  } catch (e) {
    alert('failover error: ' + e);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

async function haRestartAction(btn, node) {
  if (!confirm(`Restart haproxy on ${node}? If this is the VIP owner, the VIP will move to the other node.`)) return;
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '⏳ restarting…';
  try {
    const r = await fetch('/api/pg/cluster/restart_haproxy?node=' + encodeURIComponent(node), { method: 'POST' });
    const j = await r.json();
    if (!r.ok) throw new Error(j.detail || JSON.stringify(j));
    alert('haproxy restart done on ' + node);
    setTimeout(refreshHA, 2500);
  } catch (e) {
    alert('restart error: ' + e);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

// =====================================================================
// AI Performance & Analytics
// =====================================================================

function aiRecCard(r) {
  const sev = (r.severity || 'info').toLowerCase();
  const badgeColor = {
    critical: '#b91c1c', high: '#c2410c', warn: '#a16207', info: '#1e40af'
  }[sev] || '#1e40af';
  const sevIcon = {critical:'🔴', high:'🟠', warn:'🟡', info:'🔵'}[sev] || '🔵';
  return `
    <tr class="ai-rec-row ${sev}">
      <td><span class="ai-rec-sev" style="background:${badgeColor};color:#fff">${sevIcon} ${esc(sev.toUpperCase())}</span></td>
      <td>${esc(r.category || '')}</td>
      <td><strong>${esc(r.title || '')}</strong><div class="hint" style="margin-top:0.15rem;white-space:pre-wrap">${esc(r.detail || '')}</div></td>
      <td><code class="ai-rec-fix">💡 ${esc(r.suggested_action || '')}</code></td>
    </tr>`;
}

function setAIRecs(ai) {
  const recs = ai.recommendations || [];
  document.getElementById('pg-ai-summary').textContent =
    `${recs.length} recommendation${recs.length===1?'':'s'} • leader=${esc(ai.leader||'?')} • db=${esc(ai.dbname||'?')}`;
  const el = document.getElementById('pg-ai-recommendations');
  if (recs.length === 0) {
    el.innerHTML = '<div class="ai-rec-ok">✅ Cluster looks healthy — no recommendations.</div>';
    return;
  }
  el.innerHTML = `
    <table class="ai-rec-table">
      <thead>
        <tr>
          <th>Severity</th><th>Category</th><th>Finding &amp; Detail</th><th>Suggested Action</th>
        </tr>
      </thead>
      <tbody>${recs.map(aiRecCard).join('')}</tbody>
    </table>`;
}

function setBigTables(rows) {
  const el = document.getElementById('pg-ai-big-tables');
  if (!rows || rows.length === 0) {
    el.innerHTML = '<em>No user tables found.</em>';
    return;
  }
  el.innerHTML = `
    <table class="grid-table">
      <thead><tr>
        <th>Schema</th><th>Table</th><th>Total</th>
        <th>Seq scans</th><th>Idx scans</th><th>Live</th><th>Dead</th>
      </tr></thead>
      <tbody>${rows.slice(0, 25).map(r => `
        <tr>
          <td>${esc(r.schemaname||'')}</td>
          <td>${esc(r.table_name||'')}</td>
          <td>${esc(r.total_pretty||fmtBytes(r.total_bytes))}</td>
          <td>${r.seq_scan ?? 0}</td>
          <td>${r.idx_scan ?? 0}</td>
          <td>${r.n_live_tup ?? '—'}</td>
          <td style="color:#b91c1c">${r.n_dead_tup ?? '—'}</td>
        </tr>`).join('')}</tbody>
    </table>`;
}

function fmtBytes(n) {
  if (n == null) return '—';
  if (typeof n === 'string') return n;
  n = Number(n);
  if (n > 1e9) return (n/1e9).toFixed(2) + ' GB';
  if (n > 1e6) return (n/1e6).toFixed(2) + ' MB';
  if (n > 1e3) return (n/1e3).toFixed(2) + ' KB';
  return n + ' B';
}

function setStaleTables(rows) {
  const el = document.getElementById('pg-ai-stale-tables');
  if (!rows || rows.length === 0) {
    el.innerHTML = '<em>All user tables have been vacuumed/analyzed within the last 30 days.</em>';
    return;
  }
  el.innerHTML = `
    <table class="grid-table">
      <thead><tr>
        <th>Schema</th><th>Table</th><th>Size</th>
        <th>Last vacuum</th><th>Last autovacuum</th>
        <th>Last analyze</th><th>Last autoanalyze</th>
        <th>Dead</th>
      </tr></thead>
      <tbody>${rows.slice(0, 25).map(r => `
        <tr>
          <td>${esc(r.schemaname||'')}</td>
          <td>${esc(r.table_name||'')}</td>
          <td>${esc(r.total_pretty||fmtBytes(r.total_bytes))}</td>
          <td>${esc(r.last_vacuum||'<em>never</em>')}</td>
          <td>${esc(r.last_autovacuum||'<em>never</em>')}</td>
          <td>${esc(r.last_analyze||'<em>never</em>')}</td>
          <td>${esc(r.last_autoanalyze||'<em>never</em>')}</td>
          <td style="color:#b91c1c">${r.n_dead_tup ?? '—'}</td>
        </tr>`).join('')}</tbody>
    </table>`;
}

function setIndexUsage(rows) {
  const el = document.getElementById('pg-ai-indexes');
  if (!rows || rows.length === 0) {
    el.innerHTML = '<em>No user indexes found.</em>';
    return;
  }
  el.innerHTML = `
    <table class="grid-table">
      <thead><tr>
        <th>Table</th><th>Index</th><th>Type</th>
        <th>Scans</th><th>Size</th>
        <th>Live</th><th>Dead</th>
      </tr></thead>
      <tbody>${rows.slice(0, 30).map(r => {
        const scan = r.idx_scan || 0;
        const color = scan === 0 ? '#b91c1c' : scan < 100 ? '#a16207' : 'inherit';
        return `<tr>
          <td>${esc(r.table_name||'')}</td>
          <td>${esc(r.index_name||'')}${r.indisprimary?' <em>(PK)</em>':''}${r.indisunique?' <em>(UNIQUE)</em>':''}</td>
          <td>${esc(r.index_type||'')}</td>
          <td style="color:${color};font-weight:600">${scan}</td>
          <td>${esc(r.index_pretty||fmtBytes(r.index_bytes))}</td>
          <td>${r.n_live_tup ?? '—'}</td>
          <td>${r.n_dead_tup ?? '—'}</td>
        </tr>`;
      }).join('')}</tbody>
    </table>`;
}

function setLongQueries(rows) {
  const el = document.getElementById('pg-ai-long');
  if (!rows || rows.length === 0) {
    el.innerHTML = '<div class="ai-rec-ok">✅ No long-running queries (over 5 min).</div>';
    return;
  }
  el.innerHTML = `
    <table class="grid-table">
      <thead><tr>
        <th>PID</th><th>DB</th><th>User</th><th>App</th><th>Client</th>
        <th>State</th><th>Wait</th><th>Duration</th><th>Query</th>
      </tr></thead>
      <tbody>${rows.map(q => `
        <tr>
          <td><strong>${q.pid}</strong></td>
          <td>${esc(q.datname||'')}</td>
          <td>${esc(q.usename||'')}</td>
          <td>${esc(q.application_name||'')}</td>
          <td><code>${esc(q.client_addr||'')}</code></td>
          <td>${esc(q.state||'')}</td>
          <td>${q.wait_event_type && q.wait_event_type !== 'NONE'
                ? `<code>${esc(q.wait_event_type)}/${esc(q.wait_event)}</code>` : '—'}</td>
          <td class="long-dur">⏱ ${formatDuration(q.duration_s)}</td>
          <td><pre class="ai-query">${esc((q.query||'').slice(0,300))}${(q.query||'').length>300?'…':''}</pre></td>
        </tr>`).join('')}</tbody>
    </table>`;
}

function formatDuration(s) {
  s = Number(s) || 0;
  if (s < 60) return s.toFixed(0) + ' s';
  if (s < 3600) return (s/60).toFixed(1) + ' min';
  return (s/3600).toFixed(1) + ' h';
}

function setBlocking(rows) {
  const el = document.getElementById('pg-ai-blocking');
  if (!rows || rows.length === 0) {
    el.innerHTML = '<div class="ai-rec-ok">✅ No blocked sessions.</div>';
    return;
  }
  el.innerHTML = `
    <table class="grid-table ai-blocking-table">
      <thead><tr>
        <th>🚫 Blocked PID</th><th>Blocked for</th><th>👤 User</th>
        <th>🟥 Blocking PID</th><th>👤 User</th>
        <th>Blocked query</th><th>Blocking query</th>
      </tr></thead>
      <tbody>${rows.map(b => `
        <tr>
          <td><strong>${b.blocked_pid}</strong></td>
          <td class="long-dur">⏱ ${formatDuration(b.blocked_duration_s)}</td>
          <td>${esc(b.blocked_user||'')}</td>
          <td><strong>${b.blocking_pid}</strong></td>
          <td>${esc(b.blocking_user||'unknown')}</td>
          <td><pre class="ai-query">${esc((b.blocked_query||'').slice(0,200))}${(b.blocked_query||'').length>200?'…':''}</pre></td>
          <td><pre class="ai-query">${esc((b.blocking_query||'').slice(0,200))}${(b.blocking_query||'').length>200?'…':''}</pre></td>
        </tr>`).join('')}</tbody>
    </table>`;
}

function setReplicaStatus(j) {
  const el = document.getElementById('pg-ai-replicas');
  const inRec = j.in_recovery;
  const rows  = j.replicas || [];
  const header = `<div class="hint" style="margin-bottom:0.4rem">
    Source node ${esc(j.host||'')} — ${inRec === false ? '🟢 <strong>LEADER</strong>' : inRec === true ? '🟡 Replica' : 'unknown'}</div>`;
  if (rows.length === 0) {
    el.innerHTML = header + '<em>No replicas connected (or source is itself a replica).</em>';
    return;
  }
  el.innerHTML = header + `
    <table class="grid-table">
      <thead><tr>
        <th>Replica</th><th>State</th><th>Sync</th>
        <th>Replay LSN</th><th>Replay lag</th><th>Flush lag</th><th>Write lag</th>
      </tr></thead>
      <tbody>${rows.map(r => {
        const lag_s = parsePgLagSeconds(r.replay_lag);
        const color = lag_s == null ? 'inherit' :
                      lag_s >= 5 ? '#b91c1c' :
                      lag_s >= 1 ? '#a16207' : '#16a34a';
        return `<tr>
          <td>${esc(r.client_addr||'')}</td>
          <td>${esc(r.state||'')}</td>
          <td>${esc(r.sync_state||'')}${r.sync_priority?' p='+r.sync_priority:''}</td>
          <td><code>${esc((r.replay_lsn||'').slice(0,16))}</code></td>
          <td style="color:${color};font-weight:600">${esc(r.replay_lag||'—')}</td>
          <td>${esc(r.flush_lag||'—')}</td>
          <td>${esc(r.write_lag||'—')}</td>
        </tr>`;
      }).join('')}</tbody>
    </table>`;
}

function parsePgLagSeconds(s) {
  if (!s) return null;
  s = String(s).trim();
  if (!s) return null;
  if (s.includes(':')) {
    const parts = s.split(':');
    if (parts.length === 3) return Number(parts[0])*3600 + Number(parts[1])*60 + Number(parts[2]);
    if (parts.length === 2) return Number(parts[0])*60 + Number(parts[1]);
  }
  return Number(s);
}

async function runPerfReport(btn) {
  // Generate a stand-alone AI Performance Report for the chosen server /
  // db / schema combo and open it in a new tab.  Mirrors the behavior
  // of /pg-reports.html → AI tab.
  const host   = $('perf-host-select').value || currentHost();
  const dbname = $('perf-db-select').value || 'postgres';
  const schema = $('perf-schema-select').value || 'all';
  const body   = $('pg-perf-report');
  const sum    = $('pg-perf-summary');
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = '⏳ Generating…';
  sum.textContent = `server=${host} · db=${dbname} · schema=${schema}`;
  body.innerHTML = `<em>Connecting to <b>${esc(host)}</b> / <b>${esc(dbname)}</b>${schema === 'all' ? '' : ` / <b>${esc(schema)}</b>`}, gathering metrics and asking the local LLM to analyse. This can take 10–30 seconds…</em>
    <div class="spinner" style="margin-top:0.6rem"></div>`;
  try {
    const r = await fetch(`/api/pg/ai/report?host=${encodeURIComponent(host)}&dbname=${encodeURIComponent(dbname)}&schema=${encodeURIComponent(schema)}`);
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || 'report failed');
    body.innerHTML = `
      <div class="report-meta" style="margin-bottom:0.6rem">
        <span class="pill ok">${esc(j.mode || 'PRIMARY')}</span>
        <span class="pill">host: <b>${esc(j.leader || j.host)}</b></span>
        <span class="pill">db: <b>${esc(j.dbname)}</b></span>
        <span class="pill">schema: <b>${esc(j.schema || schema)}</b></span>
        <a class="pill" style="background:var(--primary);color:#fff;font-weight:600" href="${esc(j.url)}" target="_blank" rel="noopener">Open full report →</a>
      </div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:0.4rem;font-size:0.85rem">
        <div>Tables: <b>${esc(j.kpis?.tables ?? '—')}</b></div>
        <div>Stale: <b>${esc(j.kpis?.stale_tables ?? '—')}</b></div>
        <div>Indexes: <b>${esc(j.kpis?.indexes ?? '—')}</b></div>
        <div>Long qrys: <b>${esc(j.kpis?.long_queries ?? '—')}</b></div>
        <div>Blocking: <b>${esc(j.kpis?.blocking ?? '—')}</b></div>
        <div>Replicas: <b>${esc(j.kpis?.replicas ?? '—')}</b></div>
      </div>
      <p style="margin-top:0.4rem;color:var(--muted);font-size:0.75rem">Saved to <code>${esc(j.path)}</code> · generated ${esc(j.generated_at || '')}</p>`;
    sum.textContent = '✅ ready · ' + (j.path || j.url);
  } catch (e) {
    body.innerHTML = `<pre style="color:#f87171">${esc(String(e))}</pre>`;
    sum.textContent = '❌ ' + String(e);
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

async function refreshAI() {
  try {
    const [perf] = await Promise.all([
      fetch('/api/pg/ai/perf').then(r => r.json()),
    ]);
    if (perf.error) {
      document.getElementById('pg-ai-recommendations').innerHTML =
        '<div style="color:#b91c1c">❌ ' + esc(perf.error) + '</div>';
      return;
    }
    setAIRecs(perf);
    setBigTables(perf.tables);
    setStaleTables(perf.stale);
    setIndexUsage(perf.indexes);
    setLongQueries(perf.long);
    setBlocking(perf.blocking);
    setReplicaStatus({host: perf.host, in_recovery: false, replicas: perf.replicas});
  } catch (e) {
    console.error('AI refresh failed', e);
  }
}

// --- AI Log Analysis ------------------------------------------------------
// Fetches the recent PostgreSQL log on the current host, summarises it,
// and asks Ollama for a single crit/warn/ok report.  Reuses the same
// colour-coded card design as the pg_collector AI Analyze output.

async function refreshAILog() {
  const btn = document.getElementById('pg-ai-log-btn');
  const body = document.getElementById('pg-ai-log-body');
  const sum  = document.getElementById('pg-ai-log-summary');
  if (!btn || !body) return;
  if (!host) { sum.textContent = 'pick a host first'; return; }
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '⏳ Analyzing…';
  sum.textContent = 'fetching + summarising log…';
  body.innerHTML =
    '<div class="pgai-log-empty"><span class="pgai-log-spin"></span> ' +
    'Tailing the PostgreSQL log on <code>' + esc(host) + '</code> and ' +
    'asking Ollama for a risk report. This usually takes 20–60 s.</div>';
  try {
    const url = '/api/pg/ai/log?host=' + encodeURIComponent(host) +
                '&lines=5000';
    const j = await fetch(url).then(r => r.json());
    body.innerHTML = renderAILogReport(j);
    if (j.ok) {
      const f = (j.findings || []).reduce((a, x) => {
        a[x.level || 'ok'] = (a[x.level || 'ok'] || 0) + 1; return a;
      }, {});
      sum.textContent =
        `${f.crit || 0} crit · ${f.warn || 0} warn · ${f.ok || 0} ok · ` +
        `model ${esc(j.model || '?')} · ${j.elapsed_s || 0}s · ` +
        `log ${esc(j.log_file || '?')}`;
    } else {
      sum.textContent = 'failed: ' + (j.error || 'unknown');
    }
  } catch (e) {
    body.innerHTML = '<div class="pgai-log-empty" style="color:#b91c1c">❌ ' +
                     esc(String(e)) + '</div>';
    sum.textContent = 'failed';
  } finally {
    btn.disabled = false;
    btn.innerHTML = orig;
  }
}

function renderAILogReport(j) {
  if (!j.ok) {
    return '<div class="pgai-log-empty" style="color:#b91c1c">❌ ' +
           esc(j.error || 'unknown error') + '</div>';
  }
  const summary = j.summary || {};
  const findings    = Array.isArray(j.findings)    ? j.findings    : [];
  const suggestions = Array.isArray(j.suggestions) ? j.suggestions : [];

  const html = [];
  html.push(
    '<div class="pgai-log-meta">' +
      '<span class="pill">log: <b>' + esc(j.log_file || '?') + '</b></span>' +
      '<span class="pill">lines: <b>' + esc(String(j.lines_requested || 0)) + '</b></span>' +
      '<span class="pill">🔴 fatal: <b>' + (summary.fatal_count || 0) + '</b></span>' +
      '<span class="pill">❗ error: <b>' + (summary.error_count || 0) + '</b></span>' +
      '<span class="pill">⚠️ warn: <b>' + (summary.warning_count || 0) + '</b></span>' +
      '<span class="pill">🐢 slow: <b>' + (summary.slow_query_count || 0) + '</b></span>' +
      '<span class="pill">autovac: <b>' + (summary.autovacuum_count || 0) + '</b></span>' +
      '<span class="pill">checkpoints: <b>' + (summary.checkpoint_count || 0) + '</b></span>' +
      '<span class="pill">conn-auth: <b>' + (summary.connection_authorized_count || 0) + '</b></span>' +
      '<span class="pill">model: ' + esc(j.model || '?') + '</span>' +
      '<span class="pill">' + (j.elapsed_s || 0) + 's</span>' +
    '</div>'
  );

  if (j.summary_text) {
    html.push('<div class="pgai-log-lede">' + esc(j.summary_text) + '</div>');
  }

  if (findings.length) {
    const order = { crit: 0, warn: 1, ok: 2 };
    findings.sort((a, b) => (order[a.level] ?? 9) - (order[b.level] ?? 9));
    for (const f of findings) {
      const lvl = f.level || 'ok';
      const icon = lvl === 'crit' ? '🔴' : lvl === 'warn' ? '🟠' : '🟢';
      html.push(
        '<div class="pgai-log-card">' +
          '<div><span class="lvl ' + esc(lvl) + '">' + icon + ' ' + esc(lvl) + '</span>' +
          '<span class="title">' + esc(f.title || '(untitled)') + '</span>' +
          (f.category ? ' <span class="pill" style="font-size:0.7rem;margin-left:0.4rem">' +
                        esc(f.category) + '</span>' : '') +
          '</div>' +
          (f.detail ? '<div class="detail">' + esc(f.detail) + '</div>' : '') +
        '</div>'
      );
    }
  } else {
    html.push('<div class="pgai-log-empty">No findings returned by the model.</div>');
  }

  if (suggestions.length) {
    html.push('<div style="font-weight:600;margin:0.8rem 0 0.2rem 0">🛠️ Suggested fixes</div>');
    for (const s of suggestions) {
      html.push(
        '<div class="pgai-log-card">' +
          '<div><span class="lvl ok">fix</span>' +
          '<span class="title">' + esc(s.title || s.command || '(action)') + '</span></div>' +
          (s.detail  ? '<div class="detail">' + esc(s.detail) + '</div>' : '') +
          (s.command ? '<pre>' + esc(s.command) + '</pre>' : '') +
        '</div>'
      );
    }
  }

  // Always show the top-bucket rollup so the user can sanity-check
  // what the model saw.
  const rollup = [];
  if ((summary.top_fatals || []).length) {
    rollup.push('<div style="font-weight:600;margin:0.7rem 0 0.2rem 0">Top FATALs in log window</div>');
    rollup.push('<ul style="margin:0 0 0.4rem 1.2rem;font-size:0.84rem">');
    for (const e of summary.top_fatals) {
      rollup.push('<li><b>' + (e.count || 0) + '×</b> ' + esc(e.message) + '</li>');
    }
    rollup.push('</ul>');
  }
  if ((summary.top_errors || []).length) {
    rollup.push('<div style="font-weight:600;margin:0.7rem 0 0.2rem 0">Top ERRORs in log window</div>');
    rollup.push('<ul style="margin:0 0 0.4rem 1.2rem;font-size:0.84rem">');
    for (const e of summary.top_errors) {
      rollup.push('<li><b>' + (e.count || 0) + '×</b> ' + esc(e.message) + '</li>');
    }
    rollup.push('</ul>');
  }
  if ((summary.top_slow_queries || []).length) {
    rollup.push('<div style="font-weight:600;margin:0.7rem 0 0.2rem 0">Top slow queries</div>');
    rollup.push('<ul style="margin:0 0 0.4rem 1.2rem;font-size:0.84rem">');
    for (const q of summary.top_slow_queries) {
      rollup.push('<li><b>' + (q.duration_ms || 0) + ' ms</b> &nbsp; <code>' +
                  esc(q.statement || '') + '</code></li>');
    }
    rollup.push('</ul>');
  }
  if (rollup.length) {
    html.push('<details open style="margin-top:0.6rem">' +
              '<summary style="cursor:pointer;font-weight:600">Log window rollup</summary>' +
              rollup.join('') + '</details>');
  }

  return html.join('\n');
}

initCharts();
loadHosts().then(loadSchemas).then(refresh).then(refreshAI).then(() => {
  scheduleRefresh();
  bindAutoReload();
});

(function () {
  const btn = document.getElementById('scroll-top-btn');
  if (!btn) return;
  btn.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
  window.addEventListener('scroll', () => {
    if (window.scrollY > 300) btn.classList.add('visible');
    else btn.classList.remove('visible');
  });
})();

/* ===================================================================
 *  AI Chatbot widget
 * =================================================================== */
(function () {
  const HISTORY_KEY = 'pg-chat-history-v1';
  const log        = document.getElementById('chat-log');
  const form       = document.getElementById('chat-form');
  const input      = document.getElementById('chat-input');
  const sendBtn    = document.getElementById('chat-send');
  const clearBtn   = document.getElementById('chat-clear');
  const closeBtn   = document.getElementById('chat-close');
  const bubble     = document.getElementById('chat-bubble');
  const panel      = document.getElementById('chat-panel');
  const modelSel   = document.getElementById('chat-model');
  const statusEl   = document.getElementById('chat-status');
  const suggestEl  = document.getElementById('chat-suggest');
  if (!bubble || !panel) return;   // widget not on this page

  let history = [];  // [{role, content}] sent to the server each turn
  let busy = false;

  /* ---------- persistence ---------- */
  function saveHistory() {
    try { sessionStorage.setItem(HISTORY_KEY, JSON.stringify(history)); } catch (_) {}
  }
  function loadHistory() {
    try {
      const raw = sessionStorage.getItem(HISTORY_KEY);
      if (raw) history = JSON.parse(raw) || [];
    } catch (_) { history = []; }
  }

  /* ---------- helpers ---------- */
  function setStatus(text, kind) {
    statusEl.textContent = text;
    statusEl.className = 'chat-status' + (kind ? ' ' + kind : '');
  }

  function scrollToBottom() {
    log.scrollTop = log.scrollHeight;
  }

  function escapeHTML(s) {
    return (s == null ? '' : String(s))
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function mdLite(s) {
    // very small subset: **bold**, `code`, fenced ```...```, newlines
    let h = escapeHTML(s);
    h = h.replace(/```([\s\S]*?)```/g, (_, code) => '<pre>' + code + '</pre>');
    h = h.replace(/`([^`\n]+)`/g, (_, code) => '<code>' + code + '</code>');
    h = h.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    h = h.replace(/\n/g, '<br>');
    return h;
  }

  function addMessage(role, text) {
    const wrap = document.createElement('div');
    wrap.className = 'chat-msg ' + role;
    const bubbleEl = document.createElement('div');
    bubbleEl.className = 'chat-bubble ' + (role === 'user' ? 'user-bubble' :
                                            role === 'tool' ? 'tool-bubble' :
                                            'bot-bubble');
    if (role === 'tool') {
      bubbleEl.innerHTML = '<summary>🛠 ' + escapeHTML(text.title) + '</summary>' +
                           '<pre style="margin:6px 0 0;white-space:pre-wrap;">' +
                           escapeHTML(text.body) + '</pre>';
    } else {
      bubbleEl.innerHTML = mdLite(text);
    }
    wrap.appendChild(bubbleEl);
    log.appendChild(wrap);
    scrollToBottom();
    return bubbleEl;
  }

  function addThinking() {
    const wrap = document.createElement('div');
    wrap.className = 'chat-msg bot';
    wrap.id    = 'chat-thinking';
    wrap.innerHTML =
      '<div class="chat-bubble bot-bubble thinking-bubble">' +
      '<span class="thinking-dot"></span>' +
      '<span class="thinking-dot"></span>' +
      '<span class="thinking-dot"></span>' +
      '</div>';
    log.appendChild(wrap);
    scrollToBottom();
  }
  function removeThinking() {
    const t = document.getElementById('chat-thinking');
    if (t) t.remove();
  }

  /* ---------- model picker ---------- */
  async function loadModels() {
    try {
      const r = await fetch('/api/chat/models');
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const data = await r.json();
      modelSel.innerHTML = '';
      (data.models || []).forEach(m => {
        const opt = document.createElement('option');
        opt.value = m;
        opt.textContent = m;
        if (m === data.default) opt.selected = true;
        modelSel.appendChild(opt);
      });
    } catch (e) {
      modelSel.innerHTML = '<option>gemma4:31b</option>';
    }
  }

  /* ---------- send ---------- */
  async function sendMessage(text) {
    text = (text || '').trim();
    if (!text || busy) return;

    busy = true;
    sendBtn.disabled = true;
    input.value = '';
    addMessage('user', text);
    history.push({ role: 'user', content: text });
    saveHistory();

    setStatus('Thinking…', 'thinking');
    addThinking();

    try {
      const r = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          message: text,
          model:   modelSel.value || undefined,
          history: history.slice(0, -1),  // server will re-add the user turn
        }),
      });
      if (!r.ok) {
        const body = await r.text();
        throw new Error('HTTP ' + r.status + ' — ' + body.slice(0, 200));
      }
      const data = await r.json();
      removeThinking();

      // Show tool calls as collapsible debug bubbles
      (data.tool_calls || []).forEach((tc, i) => {
        const result = (data.tool_results || [])[i] || {};
        const args   = JSON.stringify(tc.arguments || {}, null, 2);
        const res    = typeof result.result === 'string'
          ? result.result
          : JSON.stringify(result.result || '', null, 2);
        const head   = '🛠 ' + tc.name + '(' + args.replace(/\s+/g, ' ').slice(0, 80) + ')';
        addMessage('tool', { title: head, body: 'args: ' + args + '\n\nresult:\n' + res });
      });

      // Final assistant reply
      const reply = data.reply || '(no reply)';
      addMessage('bot', reply);
      history.push({ role: 'assistant', content: reply });
      saveHistory();

      const n = (data.tool_calls || []).length;
      const steps = data.steps || 0;
      setStatus(n
        ? 'Replied after ' + steps + ' step' + (steps === 1 ? '' : 's') + ' · ' + n + ' tool call' + (n === 1 ? '' : 's')
        : 'Replied', 'ok');
    } catch (e) {
      removeThinking();
      addMessage('bot', '⚠️ ' + e.message);
      setStatus('Error: ' + e.message, 'error');
    } finally {
      busy = false;
      sendBtn.disabled = false;
      input.focus();
    }
  }

  /* ---------- event wiring ---------- */
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    sendMessage(input.value);
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      sendMessage(input.value);
    }
  });
  clearBtn.addEventListener('click', () => {
    if (busy) return;
    history = [];
    saveHistory();
    log.innerHTML = '';
    addMessage('bot',
      'History cleared. Ask me anything about the PostgreSQL cluster, Patroni, ' +
      'HAProxy, pgnodes, or Redis.');
    setStatus('Cleared', 'ok');
  });
  closeBtn.addEventListener('click', () => setOpen(false));
  bubble.addEventListener('click', () => setOpen(panel.getAttribute('aria-hidden') === 'true'));

  suggestEl.addEventListener('click', (e) => {
    const chip = e.target.closest('.chat-chip');
    if (!chip) return;
    sendMessage(chip.dataset.q);
  });

  function setOpen(open) {
    panel.setAttribute('aria-hidden', open ? 'false' : 'true');
    bubble.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) {
      loadModels();
      loadHistory();
      // Re-render history (if it was cleared by tab nav within the session)
      log.innerHTML = '';
      if (history.length === 0) {
        addMessage('bot',
          'Hi! Ask me about the PostgreSQL cluster, Patroni, HAProxy, the pgnodes, ' +
          'Redis, or anything in this dashboard. I\'ll run the right tools and answer.');
      } else {
        history.forEach(m => addMessage(m.role === 'user' ? 'user' : 'bot', m.content));
      }
      input.focus();
    }
  }

  // Allow other dashboard code to prefill a question
  window.PgChat = { send: sendMessage, open: () => setOpen(true) };
})();
