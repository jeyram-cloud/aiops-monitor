// Redis Cluster Monitor — Chart.js + auto-refresh
const $ = (id) => document.getElementById(id);

let autoOn = true;
let timer = null;
const HISTORY_LEN = 60;
const memHistory  = {};   // {nodeName: [values]}
const opsHistory  = {};   // {nodeName: [values]}
const busHistory  = [];   // [{ts, sent, recv, ping, pong}]
const memTrendHist = [];  // [{ts, totalBytes}]
const labelHist   = [];   // timestamps for line chart
const replagHist  = {};   // {nodeName: [lag]}

const COLORS = ['#2dd4bf','#60a5fa','#a78bfa','#f472b6','#fb923c','#facc15'];
const fmtMB   = (b) => b == null ? null : +(b / 1024 / 1024).toFixed(2);
const fmtKBPS = (b) => b == null ? null : +b.toFixed(2);
const fmtNum  = (n) => n == null ? '—' : n.toLocaleString();
const fmtSec  = (s) => s == null ? '—' : `${Math.floor(s/86400)}d ${Math.floor((s%86400)/3600)}h ${Math.floor((s%3600)/60)}m`;

// ---- chart instances ----
let slotsPie, memBar, opsLine, clientsDough, memTrend;
let replagBar, reploffLine, syncDough, netioLine;
let busLine, busBar, busDough;
let cpuBar, fragBar;
let sentinelBar;
let availabilityChart;

function baseOpts(extra = {}) {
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
  slotsPie = new Chart($('slots-pie'), {
    type: 'doughnut',
    data: { labels: [], datasets: [{ data: [] }] },
    options: { responsive: true, maintainAspectRatio: false, animation: { duration: 400 },
               plugins: { legend: { position: 'bottom', labels: { color: '#e6e8ec' } } } },
  });
  memBar = new Chart($('mem-bar'), {
    type: 'bar',
    data: { labels: [], datasets: [
      { label: 'Used MB',  data: [], backgroundColor: '#2dd4bf' },
      { label: 'Peak MB',  data: [], backgroundColor: '#f59e0b' },
    ]},
    options: baseOpts(),
  });
  opsLine = new Chart($('ops-line'), {
    type: 'line', data: { labels: [], datasets: [] },
    options: baseOpts(),
  });
  clientsDough = new Chart($('clients-dough'), {
    type: 'doughnut',
    data: { labels: [], datasets: [{ data: [] }] },
    options: { responsive: true, maintainAspectRatio: false, animation: { duration: 400 },
               plugins: { legend: { position: 'bottom', labels: { color: '#e6e8ec' } } } },
  });
  memTrend = new Chart($('mem-trend'), {
    type: 'line', data: { labels: [], datasets: [] },
    options: baseOpts(),
  });

  // --- master/replica ---
  replagBar = new Chart($('replag-bar'), {
    type: 'bar',
    data: { labels: [], datasets: [{ label: 'Lag (s)', data: [], backgroundColor: '#fb923c' }] },
    options: baseOpts(),
  });
  reploffLine = new Chart($('reploff-line'), {
    type: 'line', data: { labels: [], datasets: [] },
    options: baseOpts(),
  });
  syncDough = new Chart($('sync-dough'), {
    type: 'doughnut',
    data: { labels: ['In Sync', 'Syncing', 'Unknown'], datasets: [{ data: [0,0,0] }] },
    options: { responsive: true, maintainAspectRatio: false, animation: { duration: 400 },
               plugins: { legend: { position: 'bottom', labels: { color: '#e6e8ec' } } } },
  });
  netioLine = new Chart($('netio-line'), {
    type: 'line', data: { labels: [], datasets: [] },
    options: baseOpts(),
  });

  // --- cluster bus ---
  busLine = new Chart($('bus-line'), {
    type: 'line', data: { labels: [], datasets: [
      { label: 'Sent',     data: [], borderColor: '#2dd4bf', backgroundColor: '#2dd4bf', tension: 0.3 },
      { label: 'Received', data: [], borderColor: '#60a5fa', backgroundColor: '#60a5fa', tension: 0.3 },
    ]},
    options: baseOpts(),
  });
  busBar = new Chart($('bus-bar'), {
    type: 'bar',
    data: { labels: [], datasets: [
      { label: 'Ping Sent',  data: [], backgroundColor: '#2dd4bf' },
      { label: 'Pong Sent',  data: [], backgroundColor: '#60a5fa' },
      { label: 'Ping Recv',  data: [], backgroundColor: '#a78bfa' },
      { label: 'Pong Recv',  data: [], backgroundColor: '#f472b6' },
    ]},
    options: baseOpts(),
  });
  busDough = new Chart($('bus-dough'), {
    type: 'doughnut',
    data: { labels: ['Migrating', 'Importing', 'Fail'], datasets: [{ data: [0,0,0] }] },
    options: { responsive: true, maintainAspectRatio: false, animation: { duration: 400 },
               plugins: { legend: { position: 'bottom', labels: { color: '#e6e8ec' } } } },
  });

  // --- server ---
  cpuBar = new Chart($('cpu-bar'), {
    type: 'bar',
    data: { labels: [], datasets: [
      { label: 'used_cpu_sys',  data: [], backgroundColor: '#60a5fa' },
      { label: 'used_cpu_user', data: [], backgroundColor: '#a78bfa' },
    ]},
    options: baseOpts(),
  });
  fragBar = new Chart($('frag-bar'), {
    type: 'bar',
    data: { labels: [], datasets: [{ label: 'Fragmentation Ratio', data: [], backgroundColor: '#facc15' }] },
    options: baseOpts(),
  });

  // --- sentinel ---
  sentinelBar = new Chart($('sentinel-bar'), {
    type: 'bar',
    data: { labels: ['Quorum', 'Sentinels', 'Down-after (s)', 'Failover-timeout (s)'],
            datasets: [{ label: 'value', data: [0, 0, 0, 0], backgroundColor: ['#2dd4bf','#60a5fa','#fb923c','#f472b6'] }] },
    options: { ...baseOpts(), scales: { x: { ticks: { color: '#8b95a3' }, grid: { color: '#232a36' } },
                                          y: { ticks: { color: '#8b95a3' }, grid: { color: '#232a36' }, beginAtZero: true } } },
  });
}

function setStatus(text, cls) { $('status').textContent = text; $('status').className = 'status ' + cls; }

async function fetchJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

function setHealth(ci) {
  const el = $('health-card');
  if (!ci.ok) {
    el.innerHTML = `<strong style="color:#f87171">DOWN</strong><br/>${ci.error || ''}`;
    return;
  }
  const state = ci.cluster_state || '?';
  const color = state === 'ok' ? '#4ade80' : '#f59e0b';
  el.innerHTML = `
    <div>State: <strong style="color:${color}">${String(state).toUpperCase()}</strong></div>
    <div>Slots: <strong>${ci.cluster_slots_assigned || 0}/16384</strong></div>
    <div>Nodes: <strong>${ci.cluster_known_nodes || 0}</strong></div>
    <div>Epoch: <strong>${ci.cluster_current_epoch || 0}</strong></div>
  `;
}

function setTotals(t) {
  $('totals-card').innerHTML = `
    <div>Keys: <strong>${fmtNum(t.dbsize)}</strong></div>
    <div>Memory: <strong>${t.memory_mb} MB</strong></div>
    <div>Ops/s: <strong>${fmtNum(t.ops)}</strong></div>
    <div>Clients: <strong>${fmtNum(t.clients)}</strong></div>
  `;
}

function setClusterInfo(ci, topology) {
  const el = $('cluster-info');
  if (!ci.ok) { el.innerHTML = `<span style="color:#f87171">Cluster DOWN: ${ci.error}</span>`; return; }
  el.innerHTML = `
    <table>
      <tr><th>Cluster</th><td>${topology.length} nodes (${ci.masters_count||0} masters / ${ci.slaves_count||0} slaves)</td></tr>
      <tr><th>State</th><td><span class="badge badge-ok">${String(ci.cluster_state||'').toUpperCase()}</span></td></tr>
      <tr><th>Slots assigned</th><td>${ci.cluster_slots_assigned} / 16384</td></tr>
      <tr><th>Slots OK</th><td>${ci.cluster_slots_ok} · pfail ${ci.cluster_slots_pfail} · fail ${ci.cluster_slots_fail}</td></tr>
      <tr><th>Epoch</th><td>${ci.cluster_current_epoch}</td></tr>
    </table>
  `;
}

function setSlotsPie(masters, topology) {
  const byIdPort = Object.fromEntries(topology.map(t => [`${t.host}:${t.port}`, t.name]));
  const labels = masters.map(m => byIdPort[`${m.host}:${m.port}`] || m.name || `${m.host}:${m.port}`);
  slotsPie.data.labels = labels;
  slotsPie.data.datasets[0].data = masters.map(m => m.slots);
  slotsPie.data.datasets[0].backgroundColor = COLORS;
  slotsPie.update();
}

function setMemBar(nodes) {
  memBar.data.labels = nodes.map(n => n.name);
  memBar.data.datasets[0].data = nodes.map(n => fmtMB(n.used_memory_bytes));
  memBar.data.datasets[1].data = nodes.map(n => fmtMB(n.used_memory_peak_bytes));
  memBar.update();
}

function setOpsLine(nodes) {
  opsLine.data.labels = nodes.map(n => n.name);
  if (opsLine.data.datasets.length === 0) {
    opsLine.data.datasets = nodes.map((n, i) => ({
      label: n.name, data: [n.commands_per_sec || n.instantaneous_ops_per_sec || 0],
      borderColor: COLORS[i % COLORS.length], backgroundColor: COLORS[i % COLORS.length], tension: 0.3,
    }));
  } else {
    opsLine.data.datasets.forEach((ds, i) => {
      ds.data.push(nodes[i].commands_per_sec || nodes[i].instantaneous_ops_per_sec || 0);
      if (ds.data.length > HISTORY_LEN) ds.data.shift();
    });
  }
  opsLine.update();
}

function setClientsDough(nodes) {
  clientsDough.data.labels = nodes.map(n => n.name);
  clientsDough.data.datasets[0].data = nodes.map(n => n.connected_clients || 0);
  clientsDough.data.datasets[0].backgroundColor = COLORS;
  clientsDough.update();
}

function setMemTrend(nodes, tsLabel) {
  labelHist.push(tsLabel);
  if (labelHist.length > HISTORY_LEN) labelHist.shift();
  if (memTrend.data.datasets.length === 0) {
    memTrend.data.labels = [...labelHist];
    memTrend.data.datasets = nodes.map((n, i) => {
      if (!memHistory[n.name]) memHistory[n.name] = [];
      memHistory[n.name].push(fmtMB(n.used_memory_bytes));
      return {
        label: n.name, data: [...memHistory[n.name]],
        borderColor: COLORS[i % COLORS.length], backgroundColor: COLORS[i % COLORS.length], tension: 0.3,
      };
    });
  } else {
    memTrend.data.labels = [...labelHist];
    memTrend.data.datasets.forEach((ds, i) => {
      memHistory[nodes[i].name].push(fmtMB(nodes[i].used_memory_bytes));
      if (memHistory[nodes[i].name].length > HISTORY_LEN) memHistory[nodes[i].name].shift();
      ds.data = [...memHistory[nodes[i].name]];
    });
  }
  memTrend.update();
}

// --- master/replica renderers ---
function setReplagBar(mr) {
  const reps = mr.nodes.filter(n => n.role !== 'master');
  replagBar.data.labels = reps.map(n => n.name);
  replagBar.data.datasets[0].data = reps.map(n => n.replication_lag_seconds == null ? 0 : n.replication_lag_seconds);
  replagBar.data.datasets[0].backgroundColor = reps.map(n => n.replication_lag_seconds == null ? '#94a3b8' :
    (n.replication_lag_seconds > 30 ? '#f87171' : n.replication_lag_seconds > 5 ? '#fb923c' : '#4ade80'));
  replagBar.update();
}

function setReploffLine(mr) {
  if (reploffLine.data.datasets.length === 0) {
    reploffLine.data.labels = mr.nodes.map(n => n.name);
    reploffLine.data.datasets = mr.nodes.map((n, i) => ({
      label: n.name,
      data: [n.slave_repl_offset ?? n.master_repl_offset ?? 0],
      borderColor: COLORS[i % COLORS.length], backgroundColor: COLORS[i % COLORS.length], tension: 0.3,
    }));
  } else {
    reploffLine.data.datasets.forEach((ds, i) => {
      const n = mr.nodes[i];
      ds.data.push(n.slave_repl_offset ?? n.master_repl_offset ?? 0);
      if (ds.data.length > HISTORY_LEN) ds.data.shift();
    });
  }
  reploffLine.update();
}

function setSyncDough(mr) {
  let inSync = 0, syncing = 0, unknown = 0;
  for (const n of mr.nodes) {
    if (n.role === 'master') continue;  // sync applies to replicas
    if (n.master_sync_in_progress === 1 || n.sync_partial_err) syncing++;
    else if (n.master_link_status === 'up' && n.replication_lag_seconds != null) inSync++;
    else unknown++;
  }
  syncDough.data.datasets[0].data = [inSync, syncing, unknown];
  syncDough.update();
}

function setNetioLine(mr) {
  if (netioLine.data.datasets.length === 0) {
    netioLine.data.labels = mr.nodes.map(n => n.name);
    netioLine.data.datasets = [
      { label: 'In kbps',  data: mr.nodes.map(n => fmtKBPS(n.instantaneous_input_kbps) || 0),
        borderColor: '#2dd4bf', backgroundColor: '#2dd4bf', tension: 0.3 },
      { label: 'Out kbps', data: mr.nodes.map(n => fmtKBPS(n.instantaneous_output_kbps) || 0),
        borderColor: '#f472b6', backgroundColor: '#f472b6', tension: 0.3 },
    ];
  } else {
    netioLine.data.datasets[0].data.push(mr.nodes.reduce((s, n) => s + (fmtKBPS(n.instantaneous_input_kbps) || 0), 0));
    netioLine.data.datasets[1].data.push(mr.nodes.reduce((s, n) => s + (fmtKBPS(n.instantaneous_output_kbps) || 0), 0));
    if (netioLine.data.datasets[0].data.length > HISTORY_LEN) {
      netioLine.data.datasets[0].data.shift(); netioLine.data.datasets[1].data.shift();
    }
    netioLine.data.labels = netioLine.data.labels.slice(-HISTORY_LEN);
    // Re-label with timestamps
    netioLine.data.labels.push(new Date().toLocaleTimeString());
    if (netioLine.data.labels.length > HISTORY_LEN) netioLine.data.labels.shift();
  }
  netioLine.update();
}

function setMasterReplicaTable(mr) {
  const tbody = $('master-replica-tbody');
  tbody.innerHTML = '';
  for (const n of mr.nodes) {
    const role = n.role === 'master'
      ? '<span class="badge badge-master">master</span>'
      : '<span class="badge badge-slave">slave</span>';
    const link = n.master_link_status
      ? (n.master_link_status === 'up' ? '<span class="badge badge-ok">up</span>' : '<span class="badge badge-fail">down</span>')
      : '<span class="badge badge-na">n/a</span>';
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td><strong>${n.name}</strong></td>
      <td>${role}</td>
      <td>${n.replica_of || '—'}</td>
      <td>${link}</td>
      <td>${n.replication_lag_seconds == null ? '—' : n.replication_lag_seconds}</td>
      <td>${fmtNum(n.slave_repl_offset ?? n.master_repl_offset)}</td>
      <td>${n.repl_backlog_size || '—'}</td>
      <td>${n.connected_replicas || 0}</td>
      <td>${fmtNum(n.commands_per_sec)}</td>
      <td>${n.hit_rate_percent == null ? '—' : n.hit_rate_percent + '%'}</td>
      <td>${fmtNum(n.evicted_keys)}</td>
      <td>${fmtNum(n.expired_keys)}</td>
      <td>${n.used_memory_human || '—'}</td>
      <td>${(n.used_cpu_sys || 0).toFixed(2)} / ${(n.used_cpu_user || 0).toFixed(2)}</td>
    `;
    tbody.appendChild(tr);
  }
}

// --- cluster bus renderers ---
function setBusLine(bus) {
  const t = busHistory.length === 0 ? 0 : busHistory[busHistory.length-1].t;
  const tSent  = bus.totals?.messages_sent     || 0;
  const tRecv  = bus.totals?.messages_received || 0;
  busHistory.push({ t: t + 1, sent: tSent, recv: tRecv });
  if (busHistory.length > HISTORY_LEN) busHistory.shift();
  const labels = busHistory.map(x => `#${x.t}`);
  busLine.data.labels = labels;
  busLine.data.datasets[0].data = busHistory.map(x => x.sent);
  busLine.data.datasets[1].data = busHistory.map(x => x.recv);
  busLine.update();
}

function setBusBar(bus) {
  const pn = bus.per_node || [];
  busBar.data.labels = pn.map(n => n.name || `${n.host}:${n.port}`);
  busBar.data.datasets[0].data = pn.map(n => n.cluster_stats_messages_ping_sent || 0);
  busBar.data.datasets[1].data = pn.map(n => n.cluster_stats_messages_pong_sent || 0);
  busBar.data.datasets[2].data = pn.map(n => n.cluster_stats_messages_ping_received || 0);
  busBar.data.datasets[3].data = pn.map(n => n.cluster_stats_messages_pong_received || 0);
  busBar.update();
}

function setBusDough(bus) {
  const t = bus.totals || {};
  busDough.data.datasets[0].data = [t.migrating_slots || 0, t.importing_slots || 0, t.fail_nodes || 0];
  busDough.update();
}

function setAvailabilityTable(bus) {
  const el = $('availability-table');
  const arr = bus.node_availability || [];
  if (arr.length === 0) {
    el.innerHTML = '<span style="color:#94a3b8">no data</span>'; return;
  }
  el.innerHTML = `
    <table class="kv">
      <tr><th>Up</th><td><span class="badge badge-ok">${bus.nodes_up || 0}</span></td></tr>
      <tr><th>Down</th><td><span class="badge ${bus.nodes_down ? 'badge-fail' : 'badge-ok'}">${bus.nodes_down || 0}</span></td></tr>
      <tr><th>Fail events</th><td>${(bus.fail_events || []).length}</td></tr>
      <tr><th>Migrating</th><td>${(bus.totals || {}).migrating_slots || 0}</td></tr>
      <tr><th>Importing</th><td>${(bus.totals || {}).importing_slots || 0}</td></tr>
    </table>
    <table class="kv wide" style="margin-top:.5rem">
      <thead><tr><th>Node</th><th>Role</th><th>Link</th><th>Fail</th></tr></thead>
      <tbody>
        ${arr.map(n => `
          <tr${n.is_fail ? ' class="fail"' : ''}>
            <td>${n.id}${n.is_self ? ' (self)' : ''}</td>
            <td>${n.role === 'master' ? '<span class="badge badge-master">master</span>' : '<span class="badge badge-slave">replica</span>'}</td>
            <td>${n.link_state || '—'}</td>
            <td>${n.is_fail ? '<span class="badge badge-fail">FAIL</span>' : '<span class="badge badge-ok">ok</span>'}</td>
          </tr>
        `).join('')}
      </tbody>
    </table>
  `;
}

// --- server renderers ---
function setCpuBar(srv) {
  cpuBar.data.labels = srv.nodes.map(n => n.name);
  cpuBar.data.datasets[0].data = srv.nodes.map(n => +(n.used_cpu_sys || 0).toFixed(2));
  cpuBar.data.datasets[1].data = srv.nodes.map(n => +(n.used_cpu_user || 0).toFixed(2));
  cpuBar.update();
}

function setFragBar(srv) {
  fragBar.data.labels = srv.nodes.map(n => n.name);
  fragBar.data.datasets[0].data = srv.nodes.map(n => +(n.mem_fragmentation_ratio || 0).toFixed(2));
  fragBar.data.datasets[0].backgroundColor = srv.nodes.map(n => {
    const f = n.mem_fragmentation_ratio || 0;
    if (f === 0) return '#94a3b8';
    if (f > 1.5) return '#f87171';
    if (f > 1.0) return '#fb923c';
    return '#4ade80';
  });
  fragBar.update();
}

function setServerTable(srv) {
  const tbody = $('server-tbody');
  tbody.innerHTML = '';
  for (const n of srv.nodes) {
    let rdbLast = '—';
    if (n.rdb_last_save_time) {
      try { rdbLast = new Date(n.rdb_last_save_time * 1000).toLocaleTimeString(); } catch { rdbLast = String(n.rdb_last_save_time); }
    }
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td><strong>${n.name}</strong></td>
      <td>${n.version || '—'}</td>
      <td>${fmtSec(n.uptime_seconds)}</td>
      <td>${(n.used_cpu_sys || 0).toFixed(2)} / ${(n.used_cpu_user || 0).toFixed(2)}</td>
      <td>${n.used_memory_human || '—'}</td>
      <td>${fmtMB(n.used_memory_rss_bytes)} MB</td>
      <td>${(n.mem_fragmentation_ratio || 0).toFixed(2)}</td>
      <td>${n.maxmemory_percent_used || 0}%</td>
      <td>${rdbLast}</td>
      <td>${fmtNum(n.rdb_changes_since_last_save)}</td>
      <td>${n.aof_enabled ? 'on' : 'off'}</td>
      <td>${n.latest_fork_usec ? (n.latest_fork_usec/1000).toFixed(1) : '—'}</td>
      <td>${fmtNum(n.connected_clients)}</td>
      <td>${fmtNum(n.blocked_clients)}</td>
      <td>${fmtNum(n.total_connections_received)}</td>
      <td>${fmtNum(n.slowlog_length)}</td>
    `;
    tbody.appendChild(tr);
  }
}

// --- sentinel renderers ---
function setSentinelInfo(s) {
  const el = $('sentinel-info');
  if (!s.sentinel_running) {
    el.innerHTML = `<div class="badge badge-na">NOT RUNNING</div>
      <p style="color:#94a3b8; font-size:.8rem; margin-top:.5rem">${s.error || ''}</p>
      <p style="color:#94a3b8; font-size:.75rem">Start Sentinel on a master (e.g. <code>redis-sentinel :26379</code>) to enable monitoring.</p>`;
    return;
  }
  const m = (s.masters || [])[0] || {};
  el.innerHTML = `
    <table class="kv">
      <tr><th>Sentinel @</th><td>${s.sentinel_host}:${s.sentinel_port}</td></tr>
      <tr><th>Master</th><td>${m.name || '—'}</td></tr>
      <tr><th>Master Health</th><td>${s.master_health ? '<span class="badge badge-ok">OK</span>' : '<span class="badge badge-fail">DOWN</span>'}</td></tr>
      <tr><th>Sentinels</th><td>${s.sentinel_count || 0}</td></tr>
      <tr><th>Quorum</th><td>${s.quorum || '—'}</td></tr>
      <tr><th>Down-after</th><td>${s.down_after_milliseconds || '—'} ms</td></tr>
      <tr><th>Failover-timeout</th><td>${s.failover_timeout || '—'} ms</td></tr>
      <tr><th>Leader epoch</th><td>${s.leader_election_state || '—'}</td></tr>
    </table>
  `;
  sentinelBar.data.datasets[0].data = [
    +s.quorum || 0,
    +s.sentinel_count || 0,
    Math.round((+s.down_after_milliseconds || 0) / 1000),
    Math.round((+s.failover_timeout || 0) / 1000),
  ];
  sentinelBar.update();
}

function setSentinelReplicasTable(s) {
  const tbody = $('sentinel-replicas-tbody');
  tbody.innerHTML = '';
  for (const r of (s.replica_health || [])) {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${r.name || '—'}</td>
      <td>${r.ip}:${r.port}</td>
      <td>${r.status === 'ok' ? '<span class="badge badge-ok">ok</span>' : '<span class="badge badge-fail">' + (r.status || '—') + '</span>'}</td>
      <td>${r.lag || '—'}</td>
    `;
    tbody.appendChild(tr);
  }
  if ((s.replica_health || []).length === 0) {
    tbody.innerHTML = '<tr><td colspan="4" style="color:#94a3b8">no replicas reported</td></tr>';
  }
}

function setNodesTable(nodes) {
  const tbody = $('nodes-tbody');
  tbody.innerHTML = '';
  for (const n of nodes) {
    const roleBadge = n.role === 'master'
      ? '<span class="badge badge-master">master</span>'
      : '<span class="badge badge-slave">slave</span>';
    const statusBadge = n.ok
      ? '<span class="badge badge-ok">up</span>'
      : '<span class="badge badge-fail">down</span>';
    const tr = document.createElement('tr');
    if (!n.ok) tr.classList.add('fail');
    tr.innerHTML = `
      <td>${statusBadge} <strong>${n.name}</strong></td>
      <td>${roleBadge}</td>
      <td>${n.host}:${n.port}</td>
      <td>${fmtNum(n.dbsize)}</td>
      <td>${n.used_memory_human || '—'}</td>
      <td>${n.used_memory_peak_human || '—'}</td>
      <td>${fmtNum(n.connected_clients)}</td>
      <td>${fmtNum(n.instantaneous_ops_per_sec)}</td>
      <td>${n.hit_rate_percent == null ? '—' : n.hit_rate_percent + '%'}</td>
      <td>${fmtNum(n.total_commands_processed)}</td>
      <td>${n.ok ? '✓' : '✗ ' + (n.error||'')}</td>
      <td>${n.ping_ms == null ? '—' : n.ping_ms + ' ms'}</td>
    `;
    tbody.appendChild(tr);
  }
}

async function refresh() {
  setStatus('loading…', 'loading');
  try {
    const [cluster, stats, mr, srv, bus, sentinel] = await Promise.all([
      fetchJSON('/api/redis/cluster'),
      fetchJSON('/api/redis/nodes'),
      fetchJSON('/api/redis/master-replica'),
      fetchJSON('/api/redis/server'),
      fetchJSON('/api/redis/cluster-bus'),
      fetchJSON('/api/redis/sentinel'),
    ]);
    setHealth(cluster);
    setClusterInfo(cluster, cluster.topology || []);
    setNodesTable(stats.nodes);
    setTotals(stats.totals);

    const masters = (cluster.nodes || []).filter(n => n.role === 'master');
    setSlotsPie(masters, cluster.topology || []);
    setMemBar(stats.nodes);
    setOpsLine(stats.nodes);
    setClientsDough(stats.nodes);
    setMemTrend(stats.nodes, new Date().toLocaleTimeString());

    // master/replica
    setReplagBar(mr);
    setReploffLine(mr);
    setSyncDough(mr);
    setNetioLine(mr);
    setMasterReplicaTable(mr);

    // cluster bus
    setBusLine(bus);
    setBusBar(bus);
    setBusDough(bus);
    setAvailabilityTable(bus);

    // server
    setCpuBar(srv);
    setFragBar(srv);
    setServerTable(srv);

    // sentinel
    setSentinelInfo(sentinel);
    setSentinelReplicasTable(sentinel);

    $('last-updated').textContent = new Date().toLocaleTimeString();
    setStatus('ok', 'ok');
  } catch (e) {
    setStatus('error', 'error');
    console.error(e);
  }
}

function scheduleRefresh() {
  if (timer) clearInterval(timer);
  if (autoOn) timer = setInterval(refresh, 5000);
}

document.querySelectorAll('#sidebar button[data-act]').forEach(btn => {
  btn.addEventListener('click', () => {
    if (btn.dataset.act === 'refresh') refresh();
    if (btn.dataset.act === 'auto') {
      autoOn = !autoOn;
      btn.textContent = `⏱ Auto-refresh: ${autoOn ? 'ON' : 'OFF'}`;
      scheduleRefresh();
    }
    if (btn.dataset.act === 'flushall') {
      if (!confirm('FLUSHALL on the entire cluster? This deletes ALL keys.')) return;
      btn.disabled = true;
      fetch('/api/redis/flushall', { method: 'POST' })
        .then(r => r.json())
        .then(j => { alert(JSON.stringify(j, null, 2)); refresh(); })
        .catch(e => alert('error: ' + e))
        .finally(() => { btn.disabled = false; });
    }
  });
});

initCharts();
refresh();
scheduleRefresh();

(function () {
  const btn = document.getElementById('scroll-top-btn');
  if (!btn) return;
  btn.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
  window.addEventListener('scroll', () => {
    if (window.scrollY > 300) btn.classList.add('visible');
    else btn.classList.remove('visible');
  });
})();
