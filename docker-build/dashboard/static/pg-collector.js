// pg_collector report UI — runs AWS Labs pg_collector.sql statements on demand.
const $ = (id) => document.getElementById(id);

const state = {
  host: null,
  dbname: 'postgres',
  schema: '',
  sections: [],
  current: null,        // { id, label, n_statements, idx }
};

function esc(s) {
  return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}

async function api(path) {
  const r = await fetch(path);
  if (!r.ok) throw new Error(`${path} → HTTP ${r.status}`);
  return r.json();
}

async function loadHosts() {
  try {
    const j = await api('/api/pg/hosts');
    const sel = $('pgc-host');
    sel.innerHTML = '';
    const hosts = Array.isArray(j) ? j : (j.hosts || []);
    for (const h of hosts) {
      const o = document.createElement('option');
      const label = h.name || h.host;
      o.value = h.host; o.textContent = label + (h.host && h.host !== label ? ` — ${h.host}` : '');
      sel.appendChild(o);
    }
    state.host = (hosts[0] && hosts[0].host) || null;
    if (state.host) sel.value = state.host;
  } catch (e) { console.error(e); }
}

async function loadDatabases() {
  if (!state.host) return;
  const sel = $('pgc-db');
  try {
    const j = await api(`/api/pg/databases?host=${encodeURIComponent(state.host)}`);
    const dbs = (j.databases || []).map(d => d.datname).filter(Boolean);
    sel.innerHTML = '';
    if (!dbs.length) {
      const o = document.createElement('option');
      o.value = 'postgres'; o.textContent = 'postgres';
      sel.appendChild(o);
    } else {
      for (const name of dbs) {
        const o = document.createElement('option');
        o.value = name; o.textContent = name;
        sel.appendChild(o);
      }
    }
    state.dbname = sel.value || dbs[0] || 'postgres';
    sel.value = state.dbname;
  } catch (e) {
    console.error('loadDatabases:', e);
    sel.innerHTML = '<option>postgres</option>';
  }
  await loadSchemas();
}

async function loadSchemas() {
  if (!state.host) return;
  const sel = $('pgc-schema');
  sel.innerHTML = '<option value="">— all —</option>';
  try {
    const j = await api(
      `/api/pg/schemas?host=${encodeURIComponent(state.host)}` +
      `&dbname=${encodeURIComponent(state.dbname)}`
    );
    for (const name of (j.schemas || [])) {
      const o = document.createElement('option');
      o.value = name; o.textContent = name;
      sel.appendChild(o);
    }
  } catch (e) { console.error('loadSchemas:', e); }
  state.schema = sel.value || '';
}

async function loadSections() {
  const wrap = $('pgc-sections');
  wrap.innerHTML = '<div class="pgc-empty"><span class="spinner"></span> Loading…</div>';
  try {
    const j = await api('/api/pg/collector/sections');
    state.sections = j.sections || [];
    if (!state.sections.length) {
      wrap.innerHTML = '<div class="pgc-empty">No sections found.</div>'; return;
    }
    wrap.innerHTML = state.sections.map(s => `
      <a class="pgc-tab" data-id="${esc(s.id)}" data-label="${esc(s.label)}"
         data-n="${s.n_statements}">
        <span class="ic">🗂️</span>
        <span>${esc(s.label)}</span>
        <span class="badge">${s.n_statements}</span>
      </a>`).join('');
    wrap.querySelectorAll('.pgc-tab').forEach(el => {
      el.addEventListener('click', () => selectSection(el));
    });
  } catch (e) {
    wrap.innerHTML = `<div class="pgc-error">Failed to load sections: ${esc(String(e))}</div>`;
  }
}

function selectSection(el) {
  document.querySelectorAll('.pgc-tab').forEach(t => t.classList.toggle('active', t === el));
  state.current = {
    id: el.dataset.id, label: el.dataset.label,
    n_statements: parseInt(el.dataset.n, 10) || 1, idx: 0,
  };
  $('pgc-status').textContent = `${state.current.label} — ${state.current.n_statements} statement(s)`;
  runCurrent();
}

function buildPager() {
  if (!state.current || state.current.n_statements <= 1) return '';
  const buttons = [];
  for (let i = 0; i < state.current.n_statements; i++) {
    buttons.push(`<span class="pg ${i === state.current.idx ? 'active' : ''}" data-i="${i}">${i + 1}</span>`);
  }
  return `<div class="pgc-pager">${buttons.join('')}</div>`;
}

function renderResult(j) {
  const c = state.current;
  if (!j.ok) {
    return `<div class="pgc-error">❌ ${esc(j.error || 'unknown error')}</div>`;
  }
  const cols = j.columns || [];
  const rows = j.rows || [];
  let html = `<div class="pgc-title">
    <h1>${esc(j.label || c.label)}</h1>
    <span class="stmt">statement ${j.statement_index + 1} of ${j.n_statements}
    on <b>${esc(j.host)}</b> / <b>${esc(j.dbname)}</b></span>
  </div>${buildPager()}`;

  if (rows.length === 0) {
    if (j.command_tag) {
      html += `<div class="pgc-empty">Statement executed: <code>${esc(j.command_tag)}</code></div>`;
    } else {
      html += `<div class="pgc-empty">Query returned 0 rows.</div>`;
    }
    if (j.stderr) html += `<pre>${esc(j.stderr)}</pre>`;
    return html;
  }
  html += `<p class="muted">${j.row_count} row(s)${j.truncated ? ' (truncated)' : ''}</p>
    <table><thead><tr>${cols.map(c => `<th>${esc(c)}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(r => `<tr>${cols.map(c => `<td>${esc(r[c] ?? '')}</td>`).join('')}</tr>`).join('')}</tbody>
    </table>`;
  if (j.stderr) html += `<h3>stderr</h3><pre>${esc(j.stderr)}</pre>`;
  return html;
}

async function runCurrent() {
  if (!state.current || !state.host) return;
  const c = state.current;
  $('pgc-status').innerHTML = '<span class="spinner"></span> running…';
  $('pgc-result').innerHTML = '<div class="pgc-empty"><span class="spinner"></span> executing…</div>';
  try {
    let url =
      `/api/pg/collector/run?host=${encodeURIComponent(state.host)}` +
      `&section=${encodeURIComponent(c.id)}` +
      `&dbname=${encodeURIComponent($('pgc-db').value || 'postgres')}` +
      `&statement=${c.idx}`;
    if (state.schema) {
      url += `&schema=${encodeURIComponent(state.schema)}`;
    }
    const j = await api(url);
    $('pgc-result').innerHTML = renderResult(j);
    $('pgc-status').textContent = j.ok
      ? `done — ${j.row_count || 0} row(s)`
      : `failed: ${j.error || ''}`;
    // Wire pager
    $('pgc-result').querySelectorAll('.pgc-pager .pg').forEach(el => {
      el.addEventListener('click', () => {
        state.current.idx = parseInt(el.dataset.i, 10) || 0;
        runCurrent();
      });
    });
  } catch (e) {
    $('pgc-result').innerHTML = `<div class="pgc-error">❌ ${esc(String(e))}</div>`;
    $('pgc-status').textContent = 'failed';
  }
}

$('pgc-run').addEventListener('click', runCurrent);
$('pgc-ai').addEventListener('click', runAiAnalyze);
$('pgc-host').addEventListener('change', (e) => {
  state.host = e.target.value;
  loadDatabases();
});
$('pgc-db').addEventListener('change',  (e) => {
  state.dbname = e.target.value;
  loadSchemas();
});
$('pgc-schema').addEventListener('change', (e) => {
  state.schema = e.target.value;
});

(async () => {
  await loadHosts();
  await loadDatabases();
})();
loadSections();


// ---------------------------------------------------------------------
// AI Analyze — run every section, then ask Ollama for a single
// consolidated health report.  Avoids sending the raw rows to the LLM
// (would blow the context window); the server already summarises the
// row counts / standout values, and the LLM just categorises them.
// ---------------------------------------------------------------------

async function runAiAnalyze() {
  if (!state.host) {
    $('pgc-status').textContent = 'pick a host first';
    return;
  }
  if (!state.sections || !state.sections.length) {
    $('pgc-status').textContent = 'sections not loaded yet';
    return;
  }
  const btn = $('pgc-ai');
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '⏳ Analyzing…';
  $('pgc-status').innerHTML = '<span class="spinner"></span> collecting ' +
    `${state.sections.length} section(s)…`;
  $('pgc-result').innerHTML =
    '<div class="pgc-empty"><span class="spinner"></span> ' +
    'Running every section and asking Ollama for a single risk report. ' +
    'This can take 20–60 s on a busy cluster.</div>';

  try {
    const url =
      `/api/pg/collector/analyze?host=${encodeURIComponent(state.host)}` +
      `&dbname=${encodeURIComponent($('pgc-db').value || 'postgres')}` +
      (state.schema ? `&schema=${encodeURIComponent(state.schema)}` : '');
    const j = await api(url);
    $('pgc-result').innerHTML = renderAiReport(j);
    if (j.ok) {
      $('pgc-status').textContent =
        `done — ${j.sections_ok} ok / ${j.sections_failed} failed, ` +
        `model ${j.model || '?'} (${j.elapsed_s || 0}s)`;
    } else {
      $('pgc-status').textContent = `failed: ${j.error || ''}`;
    }
  } catch (e) {
    $('pgc-result').innerHTML =
      `<div class="pgc-error">❌ ${esc(String(e))}</div>`;
    $('pgc-status').textContent = 'failed';
  } finally {
    btn.disabled = false;
    btn.innerHTML = orig;
  }
}

function renderAiReport(j) {
  if (!j.ok) {
    return `<div class="pgc-error">❌ ${esc(j.error || 'unknown error')}</div>`;
  }
  const sectionsRun = j.sections_total || 0;
  const sectionsOk  = j.sections_ok || 0;
  const sectionsFail = j.sections_failed || 0;
  const elapsed = j.elapsed_s ? `${j.elapsed_s}s` : '?';
  const model = j.model || 'ollama';
  const findings = Array.isArray(j.findings) ? j.findings : [];
  const summary = j.summary || '';
  const suggestions = Array.isArray(j.suggestions) ? j.suggestions : [];
  const sectionList = Array.isArray(j.sections) ? j.sections : [];

  const counts = findings.reduce((a, f) => {
    a[f.level || 'ok'] = (a[f.level || 'ok'] || 0) + 1;
    return a;
  }, {});

  const html = [];
  html.push(`<div class="pgc-title">
    <h1>✨ AI Health Report</h1>
    <span class="stmt">${esc(j.host)} / ${esc(j.dbname)}</span>
  </div>`);

  html.push(`<div class="pgc-ai-meta">
    <span class="pill">Sections: <b>${sectionsOk}</b> ok / <b>${sectionsFail}</b> failed (of ${sectionsRun})</span>
    <span class="pill">🔴 critical: <b>${counts.crit || 0}</b></span>
    <span class="pill">🟠 warning: <b>${counts.warn || 0}</b></span>
    <span class="pill">🟢 ok: <b>${counts.ok || 0}</b></span>
    <span class="pill">Model: ${esc(model)}</span>
    <span class="pill">Elapsed: ${esc(elapsed)}</span>
  </div>`);

  if (summary) {
    html.push(`<div class="pgc-ai-section">
      <h2>Executive Summary</h2>
      <div class="lede">${esc(summary)}</div>
    </div>`);
  }

  if (findings.length) {
    const order = { crit: 0, warn: 1, ok: 2 };
    findings.sort((a, b) => (order[a.level] ?? 9) - (order[b.level] ?? 9));
    html.push(`<div class="pgc-ai-section">
      <h2>Findings <span class="count">(${findings.length})</span></h2>`);
    for (const f of findings) {
      const lvl = f.level || 'ok';
      const icon = lvl === 'crit' ? '🔴' : lvl === 'warn' ? '🟠' : '🟢';
      html.push(`<div class="pgc-ai-card">
        <div><span class="lvl ${esc(lvl)}">${icon} ${esc(lvl)}</span>
        <span class="title">${esc(f.title || '(untitled)')}</span></div>
        ${f.detail ? `<div class="detail">${esc(f.detail)}</div>` : ''}
        ${f.section ? `<div class="where">section: ${esc(f.section)}</div>` : ''}
      </div>`);
    }
    html.push(`</div>`);
  } else {
    html.push(`<div class="pgc-ai-empty">No findings returned by the model.</div>`);
  }

  if (suggestions.length) {
    html.push(`<div class="pgc-ai-section">
      <h2>Improvement Suggestions <span class="count">(${suggestions.length})</span></h2>`);
    for (const s of suggestions) {
      html.push(`<div class="pgc-ai-card">
        <div><span class="lvl ok">🛠️ fix</span>
        <span class="title">${esc(s.title || s.command || '(action)')}</span></div>
        ${s.detail ? `<div class="detail">${esc(s.detail)}</div>` : ''}
        ${s.command ? `<pre style="margin-top:0.4rem; background:#0b1220; color:#cbd5e1; padding:0.4rem 0.5rem; border-radius:6px; font-size:0.78rem; white-space:pre-wrap;">${esc(s.command)}</pre>` : ''}
      </div>`);
    }
    html.push(`</div>`);
  }

  if (sectionList.length) {
    html.push(`<details class="pgc-ai-section" open>
      <summary><h2 style="display:inline; cursor:pointer;">Section status <span class="count">(${sectionList.length})</span></h2></summary>`);
    html.push(`<table style="width:100%; border-collapse:collapse; font-size:0.84rem; margin-top:0.5rem;">
      <thead><tr style="background:var(--bg-soft); text-align:left;">
        <th style="padding:0.4rem 0.5rem;">Section</th>
        <th style="padding:0.4rem 0.5rem;">Rows</th>
        <th style="padding:0.4rem 0.5rem;">Status</th>
        <th style="padding:0.4rem 0.5rem;">Note</th>
      </tr></thead><tbody>`);
    for (const s of sectionList) {
      const cls = s.ok ? 'ok' : 'err';
      html.push(`<tr style="border-bottom:1px solid var(--border);">
        <td style="padding:0.4rem 0.5rem;">${esc(s.label || s.id || '?')}</td>
        <td style="padding:0.4rem 0.5rem;">${esc(String(s.row_count ?? '–'))}</td>
        <td style="padding:0.4rem 0.5rem; color:${s.ok ? '#15803d' : '#b91c1c'};">${s.ok ? '✓ ok' : '✗ failed'}</td>
        <td style="padding:0.4rem 0.5rem; color:var(--muted);">${esc(s.error || '')}</td>
      </tr>`);
    }
    html.push(`</tbody></table></details>`);
  }

  return html.join('\n');
}
