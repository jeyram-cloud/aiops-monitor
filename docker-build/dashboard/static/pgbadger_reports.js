// pgBadger Reports - Frontend
const $ = (id) => document.getElementById(id);

let autoOn = false;
let timer = null;
let currentServer = '';

function esc(s) {
  return (s == null ? '' : String(s)).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function fmtBytes(n) {
  if (n == null) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1024*1024) return (n/1024).toFixed(1) + ' KB';
  if (n < 1024*1024*1024) return (n/1024/1024).toFixed(1) + ' MB';
  return (n/1024/1024/1024).toFixed(2) + ' GB';
}

function fmtNum(n) {
  if (n == null) return '—';
  const v = Number(n);
  return Number.isNaN(v) ? esc(n) : v.toLocaleString();
}

function fmtDuration(ms) {
  if (ms == null) return '—';
  const s = Number(ms) / 1000;
  if (s < 60) return s.toFixed(2) + 's';
  if (s < 3600) return (s/60).toFixed(1) + 'm';
  return (s/3600).toFixed(1) + 'h';
}

function setStatus(kind, text) {
  const s = $('status');
  s.className = 'status ' + kind;
  s.textContent = text;
}

function showLoading(show) {
  $('loading').classList.toggle('active', show);
}

async function loadServers() {
  try {
    const r = await fetch('/api/pg/hosts');
    const hosts = await r.json();
    const sel = $('server-select');
    const quickSel = $('quick-server-select');
    
    sel.innerHTML = hosts.map(h => 
      `<option value="${esc(h.host)}">${esc(h.name)} (${esc(h.host)})</option>`
    ).join('');
    
    quickSel.innerHTML = '<option value="">Select a server…</option>' + 
      hosts.map(h => `<option value="${esc(h.host)}">${esc(h.name)} (${esc(h.host)})</option>`).join('');
    
    if (hosts.length) {
      currentServer = hosts[0].host;
      $('server-name').textContent = `${hosts[0].name} (${hosts[0].host})`;
    }
    
    sel.addEventListener('change', () => {
      currentServer = sel.value;
      const selected = hosts.find(h => h.host === sel.value);
      if (selected) {
        $('server-name').textContent = `${selected.name} (${selected.host})`;
      }
    });
    
    quickSel.addEventListener('change', () => {
      if (quickSel.value) {
        sel.value = quickSel.value;
        currentServer = quickSel.value;
        const selected = hosts.find(h => h.host === quickSel.value);
        if (selected) {
          $('server-name').textContent = `${selected.name} (${selected.host})`;
        }
        generateReports();
      }
    });
  } catch (e) {
    console.error('Failed to load servers:', e);
  }
}

async function api(path) {
  const sep = path.includes('?') ? '&' : '?';
  const url = path + sep + 'host=' + encodeURIComponent(currentServer);
  const r = await fetch(url);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

async function generateReports() {
  showLoading(true);
  setStatus('loading', 'generating reports…');
  
  try {
    const [overview, slowest, frequent, io, connections, locks, tables, indexes, maintenance, replication] = await Promise.all([
      api('/api/pgbadger/overview'),
      api('/api/pgbadger/slowest_queries'),
      api('/api/pgbadger/frequent_queries'),
      api('/api/pgbadger/io_queries'),
      api('/api/pgbadger/connections'),
      api('/api/pgbadger/locks'),
      api('/api/pgbadger/tables'),
      api('/api/pgbadger/indexes'),
      api('/api/pgbadger/maintenance'),
      api('/api/pgbadger/replication'),
    ]);
    
    renderOverview(overview);
    renderQueries(slowest, frequent, io);
    renderConnections(connections);
    renderLocks(locks);
    renderTables(tables);
    renderIndexes(indexes);
    renderMaintenance(maintenance);
    renderReplication(replication);
    
    $('last-updated').textContent = new Date().toLocaleTimeString();
    setStatus('ok', 'ok');
  } catch (e) {
    setStatus('error', 'error');
    console.error('Report generation failed:', e);
    alert('Failed to generate reports: ' + e.message);
  } finally {
    showLoading(false);
  }
}

function renderOverview(data) {
  if (!data || data.error) {
    $('overview-stats').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    return;
  }
  
  $('overview-stats').innerHTML = `
    <div class="kv">
      <div class="row"><strong>PostgreSQL Version:</strong> ${esc(data.version || '—')}</div>
      <div class="row"><strong>Start Time:</strong> ${esc(data.start_time || '—')}</div>
      <div class="row"><strong>Total Connections:</strong> ${fmtNum(data.total_connections)}</div>
      <div class="row"><strong>Total Databases:</strong> ${data.databases?.length || 0}</div>
    </div>
  `;
  
  const grid = $('overview-grid');
  grid.innerHTML = `
    <div class="stat-card">
      <div class="label">Total Connections</div>
      <div class="value">${fmtNum(data.total_connections)}</div>
    </div>
    <div class="stat-card">
      <div class="label">Databases</div>
      <div class="value">${data.databases?.length || 0}</div>
    </div>
    <div class="stat-card">
      <div class="label">Total Size</div>
      <div class="value">${data.database_sizes?.reduce((sum, db) => sum + (db.size_bytes || 0), 0) ? fmtBytes(data.database_sizes.reduce((sum, db) => sum + (db.size_bytes || 0), 0)) : '—'}</div>
    </div>
    <div class="stat-card">
      <div class="label">Errors</div>
      <div class="value">${fmtNum(data.errors || 0)}</div>
    </div>
  `;
}

function renderQueries(slowest, frequent, io) {
  renderQueryTable('queries-slowest', slowest);
  renderQueryTable('queries-frequent', frequent);
  renderQueryTable('queries-io', io);
}

function renderQueryTable(containerId, data) {
  const container = $(containerId);
  if (!data || !data.queries || data.queries.length === 0) {
    container.innerHTML = `<em>${esc(data?.error || 'no data')}</em>`;
    return;
  }
  
  let html = '<table class="query-table"><thead><tr>';
  if (data.type === 'current') {
    html += '<th>PID</th><th>User</th><th>Database</th><th>Duration</th><th>State</th><th>Query</th>';
  } else {
    html += '<th>Calls</th><th>Total Time</th><th>Mean Time</th><th>Query</th>';
  }
  html += '</tr></thead><tbody>';
  
  data.queries.forEach(q => {
    html += '<tr>';
    if (data.type === 'current') {
      html += `<td>${q.pid}</td><td>${esc(q.user)}</td><td>${esc(q.database)}</td><td>${esc(q.duration)}</td><td>${esc(q.state)}</td>`;
    } else {
      html += `<td>${fmtNum(q.calls)}</td><td>${fmtDuration(q.total_exec_time)}</td><td>${fmtDuration(q.mean_exec_time)}</td>`;
    }
    html += `<td><div class="query-text">${esc(q.query)}</div></td></tr>`;
  });
  
  html += '</tbody></table>';
  container.innerHTML = html;
}

function renderConnections(data) {
  if (!data || data.error) {
    $('conn-grid').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    return;
  }
  
  $('conn-grid').innerHTML = `
    <div class="stat-card">
      <div class="label">Total Connections</div>
      <div class="value">${fmtNum(data.total_connections)}</div>
    </div>
  `;
  
  $('conn-by-db').innerHTML = renderSimpleList(data.by_database, 'database', 'connections');
  $('conn-by-user').innerHTML = renderSimpleList(data.by_user, 'user', 'connections');
  $('conn-longest').innerHTML = renderQueryTableContent(data.longest_running, 'current');
}

function renderLocks(data) {
  if (!data || data.error) {
    $('locks-current').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('locks-blocking').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    return;
  }
  
  $('locks-current').innerHTML = renderLockTable(data.current_locks);
  $('locks-blocking').innerHTML = renderBlockingTable(data.blocking_sessions);
}

function renderLockTable(locks) {
  if (!locks || locks.length === 0) return '<em>No active locks</em>';
  
  let html = '<table class="query-table"><thead><tr><th>Table</th><th>Mode</th><th>Granted</th><th>User</th><th>Query</th></tr></thead><tbody>';
  locks.forEach(l => {
    html += `<tr><td>${esc(l.table_name)}</td><td>${esc(l.mode)}</td><td><span class="badge ${l.granted ? 'badge-success' : 'badge-danger'}">${l.granted ? 'Yes' : 'No'}</span></td><td>${esc(l.usename)}</td><td><div class="query-text">${esc(l.query)}</div></td></tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderBlockingTable(blocking) {
  if (!blocking || blocking.length === 0) return '<em>No blocking sessions</em>';
  
  let html = '<table class="query-table"><thead><tr><th>Blocked PID</th><th>Blocking PID</th><th>Duration</th><th>Blocked Query</th><th>Blocking Query</th></tr></thead><tbody>';
  blocking.forEach(b => {
    html += `<tr><td>${b.blocked_pid}</td><td>${b.blocking_pid}</td><td>${esc(b.blocked_duration)}</td><td><div class="query-text">${esc(b.blocked_query)}</div></td><td><div class="query-text">${esc(b.blocking_query)}</div></td></tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderTables(data) {
  if (!data || data.error) {
    $('tables-size').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('tables-scans').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('tables-vacuum').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('tables-temp').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    return;
  }
  
  $('tables-size').innerHTML = renderTableList(data.by_size, 'size');
  $('tables-scans').innerHTML = renderTableList(data.by_scans, 'scans');
  $('tables-vacuum').innerHTML = renderTableList(data.needs_vacuum, 'vacuum');
  $('tables-temp').innerHTML = renderTableList(data.temp_files_usage, 'temp');
}

function renderTableList(tables, type) {
  if (!tables || tables.length === 0) return '<em>No data</em>';
  
  let html = '<table class="query-table"><thead><tr>';
  if (type === 'size') {
    html += '<th>Table</th><th>Size</th><th>Rows</th><th>Dead</th>';
  } else if (type === 'scans') {
    html += '<th>Table</th><th>Seq Scan</th><th>Idx Scan</th><th>Rows Read</th>';
  } else if (type === 'vacuum') {
    html += '<th>Table</th><th>Live</th><th>Dead</th><th>Dead %</th><th>Last Vacuum</th>';
  } else if (type === 'temp') {
    html += '<th>Table</th><th>Temp Files</th><th>Temp Size</th>';
  }
  html += '</tr></thead><tbody>';
  
  tables.forEach(t => {
    html += '<tr>';
    if (type === 'size') {
      html += `<td>${esc(t.schemaname)}.${esc(t.table_name)}</td><td>${esc(t.total_size)}</td><td>${fmtNum(t.n_live_tup)}</td><td>${fmtNum(t.n_dead_tup)}</td>`;
    } else if (type === 'scans') {
      html += `<td>${esc(t.schemaname)}.${esc(t.table_name)}</td><td>${fmtNum(t.seq_scan)}</td><td>${fmtNum(t.idx_scan)}</td><td>${fmtNum(t.seq_tup_read)}</td>`;
    } else if (type === 'vacuum') {
      html += `<td>${esc(t.schemaname)}.${esc(t.table_name)}</td><td>${fmtNum(t.n_live_tup)}</td><td>${fmtNum(t.n_dead_tup)}</td><td>${t.dead_ratio_pct}%</td><td>${esc(t.last_autovacuum || '—')}</td>`;
    } else if (type === 'temp') {
      html += `<td>${esc(t.schemaname)}.${esc(t.table_name)}</td><td>${fmtNum(t.temp_files)}</td><td>${esc(t.temp_size)}</td>`;
    }
    html += '</tr>';
  });
  
  html += '</tbody></table>';
  return html;
}

function renderIndexes(data) {
  if (!data || data.error) {
    $('indexes-usage').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('indexes-unused').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('indexes-missing').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    return;
  }
  
  $('indexes-usage').innerHTML = renderIndexTable(data.index_usage);
  $('indexes-unused').innerHTML = renderUnusedIndexTable(data.unused_indexes);
  $('indexes-missing').innerHTML = renderMissingIndexTable(data.potential_missing);
}

function renderIndexTable(indexes) {
  if (!indexes || indexes.length === 0) return '<em>No data</em>';
  
  let html = '<table class="query-table"><thead><tr><th>Table</th><th>Index</th><th>Scans</th><th>Rows Read</th><th>Size</th></tr></thead><tbody>';
  indexes.forEach(i => {
    html += `<tr><td>${esc(i.table_name)}</td><td>${esc(i.index_name)}</td><td>${fmtNum(i.idx_scan)}</td><td>${fmtNum(i.idx_tup_read)}</td><td>${esc(i.index_size)}</td></tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderUnusedIndexTable(indexes) {
  if (!indexes || indexes.length === 0) return '<em>No unused indexes</em>';
  
  let html = '<table class="query-table"><thead><tr><th>Table</th><th>Index</th><th>Size</th></tr></thead><tbody>';
  indexes.forEach(i => {
    html += `<tr><td>${esc(i.table_name)}</td><td>${esc(i.index_name)}</td><td>${esc(i.index_size)}</td></tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderMissingIndexTable(tables) {
  if (!tables || tables.length === 0) return '<em>No missing indexes detected</em>';
  
  let html = '<table class="query-table"><thead><tr><th>Table</th><th>Seq Scans</th><th>Rows Read</th><th>Total Rows</th></tr></thead><tbody>';
  tables.forEach(t => {
    html += `<tr><td>${esc(t.schemaname)}.${esc(t.table_name)}</td><td>${fmtNum(t.seq_scan)}</td><td>${fmtNum(t.seq_tup_read)}</td><td>${fmtNum(t.n_live_tup)}</td></tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderMaintenance(data) {
  if (!data || data.error) {
    $('maint-vacuum').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('maint-bgwriter').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('maint-wal').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    return;
  }
  
  $('maint-vacuum').innerHTML = renderVacuumTable(data.vacuum_analyze);
  $('maint-bgwriter').innerHTML = renderBgwriter(data.bgwriter);
  $('maint-wal').innerHTML = renderWal(data.wal);
}

function renderVacuumTable(stats) {
  if (!stats || stats.length === 0) return '<em>No data</em>';
  
  let html = '<table class="query-table"><thead><tr><th>Table</th><th>Last Autovacuum</th><th>Last Analyze</th><th>Vacuum Count</th></tr></thead><tbody>';
  stats.forEach(s => {
    html += `<tr><td>${esc(s.schemaname)}.${esc(s.table_name)}</td><td>${esc(s.last_autovacuum || '—')}</td><td>${esc(s.last_autoanalyze || '—')}</td><td>${fmtNum(s.autovacuum_count)}</td></tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderBgwriter(stats) {
  if (!stats) return '<em>No data</em>';
  
  return `
    <div class="kv">
      <div class="row">Timed Checkpoints: ${fmtNum(stats.checkpoints_timed)}</div>
      <div class="row">Requested Checkpoints: ${fmtNum(stats.checkpoints_req)}</div>
      <div class="row">Checkpoint Write Time: ${fmtNum(stats.checkpoint_write_time)} ms</div>
      <div class="row">Buffers Checkpoint: ${fmtNum(stats.buffers_checkpoint)}</div>
      <div class="row">Buffers Clean: ${fmtNum(stats.buffers_clean)}</div>
      <div class="row">Buffers Backend: ${fmtNum(stats.buffers_backend)}</div>
    </div>
  `;
}

function renderWal(stats) {
  if (!stats) return '<em>No data</em>';
  
  return `
    <div class="kv">
      <div class="row">WAL Records: ${fmtNum(stats.wal_records)}</div>
      <div class="row">WAL Full Page Images: ${fmtNum(stats.wal_fpi)}</div>
      <div class="row">WAL Bytes: ${fmtBytes(stats.wal_bytes)}</div>
      <div class="row">WAL Buffers Full: ${fmtNum(stats.wal_buffers_full)}</div>
      <div class="row">Stats Reset: ${esc(stats.stats_reset || '—')}</div>
    </div>
  `;
}

function renderReplication(data) {
  if (!data || data.error) {
    $('repl-status').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('repl-slots').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    $('repl-receiver').innerHTML = `<em>Error: ${esc(data?.error || 'no data')}</em>`;
    return;
  }
  
  $('repl-status').innerHTML = renderReplicationTable(data.replication);
  $('repl-slots').innerHTML = renderSlotsTable(data.replication_slots);
  $('repl-receiver').innerHTML = renderReceiver(data.wal_receiver);
}

function renderReplicationTable(replication) {
  if (!replication || replication.length === 0) return '<em>No replication active</em>';
  
  let html = '<table class="query-table"><thead><tr><th>Client</th><th>State</th><th>Write Lag</th><th>Flush Lag</th><th>Replay Lag</th></tr></thead><tbody>';
  replication.forEach(r => {
    html += `<tr><td>${esc(r.client_addr)}</td><td><span class="badge ${r.state === 'streaming' ? 'badge-success' : 'badge-warning'}">${esc(r.state)}</span></td><td>${esc(r.write_lag || '—')}</td><td>${esc(r.flush_lag || '—')}</td><td>${esc(r.replay_lag || '—')}</td></tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderSlotsTable(slots) {
  if (!slots || slots.length === 0) return '<em>No replication slots</em>';
  
  let html = '<table class="query-table"><thead><tr><th>Slot Name</th><th>Type</th><th>Active</th><th>Database</th><th>WAL Status</th></tr></thead><tbody>';
  slots.forEach(s => {
    html += `<tr><td>${esc(s.slot_name)}</td><td>${esc(s.slot_type)}</td><td><span class="badge ${s.active ? 'badge-success' : 'badge-danger'}">${s.active ? 'Yes' : 'No'}</span></td><td>${esc(s.database || '—')}</td><td>${esc(s.wal_status || '—')}</td></tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderReceiver(receiver) {
  if (!receiver) return '<em>Not a standby server</em>';
  
  return `
    <div class="kv">
      <div class="row">Status: <span class="badge ${receiver.status === 'streaming' ? 'badge-success' : 'badge-warning'}">${esc(receiver.status)}</span></div>
      <div class="row">Last Receive Time: ${esc(receiver.last_receive_time || '—')}</div>
      <div class="row">Last Send Time: ${esc(receiver.last_send_time || '—')}</div>
    </div>
  `;
}

function renderSimpleList(data, labelKey, valueKey) {
  if (!data || data.length === 0) return '<em>No data</em>';
  
  let html = '<table class="query-table"><thead><tr><th>' + esc(labelKey) + '</th><th>' + esc(valueKey) + '</th></tr></thead><tbody>';
  data.forEach(item => {
    html += `<tr><td>${esc(item[labelKey])}</td><td>${fmtNum(item[valueKey])}</td></tr>`;
  });
  html += '</tbody></table>';
  return html;
}

function renderQueryTableContent(data, type) {
  if (!data || data.length === 0) return '<em>No data</em>';
  
  let html = '<table class="query-table"><thead><tr>';
  if (type === 'current') {
    html += '<th>PID</th><th>User</th><th>Database</th><th>Duration</th><th>Query</th>';
  }
  html += '</tr></thead><tbody>';
  
  data.forEach(q => {
    html += '<tr>';
    if (type === 'current') {
      html += `<td>${q.pid}</td><td>${esc(q.usename)}</td><td>${esc(q.datname)}</td><td>${esc(q.duration)}</td>`;
    }
    html += `<td><div class="query-text">${esc(q.query)}</div></td></tr>`;
  });
  
  html += '</tbody></table>';
  return html;
}

// Navigation
document.querySelectorAll('.report-nav button').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.report-nav button').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    
    document.querySelectorAll('.report-section').forEach(s => s.classList.remove('active'));
    $('report-' + btn.dataset.report).classList.add('active');
  });
});

// Actions
document.querySelectorAll('[data-act]').forEach(btn => {
  btn.addEventListener('click', async () => {
    const act = btn.dataset.act;
    if (act === 'generate') {
      return generateReports();
    }
    if (act === 'auto') {
      autoOn = !autoOn;
      btn.textContent = `⏱ Auto-refresh: ${autoOn ? 'ON' : 'OFF'}`;
      if (autoOn) {
        timer = setInterval(generateReports, 60000);
        generateReports();
      } else {
        clearInterval(timer);
      }
    }
  });
});

// Initialize
loadServers();

// Scroll to top
(function () {
  const btn = document.getElementById('scroll-top-btn');
  if (!btn) return;
  btn.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
  window.addEventListener('scroll', () => {
    if (window.scrollY > 300) btn.classList.add('visible');
    else btn.classList.remove('visible');
  });
})();
