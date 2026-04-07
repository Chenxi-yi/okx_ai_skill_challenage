// ─────────────────────────────────────────────────────────────────────────────
// OKX Quant Trading Dashboard — app.js
// Single Live view with per-strategy subtabs
// All times displayed in SGT (UTC+8)
// ─────────────────────────────────────────────────────────────────────────────

const API = (path) => fetch(path).then(r => r.json());

const PLOT_LAYOUT = (extra = {}) => ({
  paper_bgcolor: 'transparent',
  plot_bgcolor:  'transparent',
  font:          { color: '#c9d1d9', size: 11, family: 'system-ui' },
  xaxis:         { gridcolor: '#21262d', linecolor: '#30363d', zeroline: false },
  yaxis:         { gridcolor: '#21262d', linecolor: '#30363d', zeroline: false },
  margin:        { l: 50, r: 20, t: 20, b: 40 },
  legend:        { bgcolor: 'transparent', bordercolor: 'transparent' },
  hovermode:     'x unified',
  ...extra,
});
const PLOT_CONFIG = { displayModeBar: false, responsive: true };

// ─── state ──────────────────────────────────────────────────────────────────
let liveData = null;
let navHistory = null;
let navEvents = null;
let tradesData = null;
let billsData = null;
let activeStrategy = null;

// ─── helpers ────────────────────────────────────────────────────────────────
const $ = id => document.getElementById(id);
const fmt  = (n, d = 2) => (Number(n) || 0).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
const fmtSigned = (n, d = 2) => { const v = Number(n) || 0; return (v >= 0 ? '+' : '') + fmt(v, d); };
const colorOf = v => Number(v) >= 0 ? '#3fb950' : '#f85149';

function toSGT(isoOrStr) {
  if (!isoOrStr) return '—';
  try {
    const d = new Date(isoOrStr);
    if (isNaN(d.getTime())) return String(isoOrStr);
    return d.toLocaleString('en-SG', {
      timeZone: 'Asia/Singapore',
      year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit',
      hour12: false,
    });
  } catch {
    return String(isoOrStr);
  }
}

function badgeRisk(s) {
  if (s === 'CASH') return `<span class="badge badge-red">CASH</span>`;
  if (s === 'REDUCED') return `<span class="badge badge-yellow">REDUCED</span>`;
  if (s === 'HIGH') return `<span class="badge badge-red">HIGH</span>`;
  if (s === 'LOW') return `<span class="badge badge-green">LOW</span>`;
  return `<span class="badge badge-blue">${s}</span>`;
}

// ─── engine badge ────────────────────────────────────────────────────────────
function updateBadge(alive, pid) {
  const dot = $('dot'), label = $('engine-label');
  dot.className = alive ? 'dot' : 'dot dead';
  label.textContent = alive ? `Running · PID ${pid}` : 'Stopped';
}

// ─── strategy tabs ──────────────────────────────────────────────────────────
function makeTabs(portfolios) {
  const el = $('strategy-tabs');
  if (!el) return;

  // Add "All" tab + per-strategy tabs
  const tabs = ['all', ...portfolios];
  el.innerHTML = tabs.map(p => {
    const label = p === 'all' ? 'All Strategies' : p;
    const isActive = (activeStrategy === p) || (!activeStrategy && p === 'all');
    return `<button class="tab-btn ${isActive ? 'active' : ''}" data-p="${p}">${label}</button>`;
  }).join('');

  el.querySelectorAll('.tab-btn').forEach(b => {
    b.addEventListener('click', () => {
      el.querySelectorAll('.tab-btn').forEach(x => x.classList.remove('active'));
      b.classList.add('active');
      activeStrategy = b.dataset.p;
      render();
    });
  });
}

// ─── render ──────────────────────────────────────────────────────────────────
function render() {
  if (!liveData) return;
  const { summary, daemon_alive } = liveData;
  if (!summary) return;

  updateBadge(daemon_alive, summary.pid);

  const portfolios = summary.portfolios || {};
  const pids = Object.keys(portfolios);
  if (!activeStrategy) activeStrategy = 'all';

  // Summary stats
  if (activeStrategy === 'all') {
    renderSummaryAll(summary);
  } else {
    renderSummaryOne(portfolios[activeStrategy]);
  }

  renderNAVChart();
  renderPositions();
  renderBills();
}

function renderSummaryAll(summary) {
  $('s-nav').textContent = '$' + fmt(summary.total_nav);
  $('s-pnl').style.color = colorOf(summary.total_pnl);
  $('s-pnl').textContent = fmtSigned(summary.total_pnl);

  const totalFees = Object.values(summary.portfolios || {}).reduce((s, p) => s + (Number(p.total_fees) || 0), 0);
  $('s-fees').textContent = '$' + fmt(totalFees);
  $('s-fees').style.color = '#f85149';

  $('s-ret').style.color = colorOf(summary.total_pnl_pct);
  $('s-ret').textContent = fmtSigned(summary.total_pnl_pct) + '%';
  $('s-upd').textContent = toSGT(summary.updated_at);
  $('nav-chart-title').textContent = 'NAV — All Strategies';
}

function renderSummaryOne(snap) {
  if (!snap) return;
  const strategy = snap.strategy || snap.strategy_id || activeStrategy;
  $('s-nav').textContent = '$' + fmt(snap.nav);
  $('s-pnl').style.color = colorOf(snap.pnl);
  $('s-pnl').textContent = fmtSigned(snap.pnl) + ' (' + fmtSigned(snap.pnl_pct) + '%)';

  $('s-fees').textContent = '$' + fmt(snap.total_fees || 0);
  $('s-fees').style.color = '#f85149';

  const ret = snap.pnl_pct || 0;
  $('s-ret').style.color = colorOf(ret);
  $('s-ret').textContent = fmtSigned(ret) + '%';
  $('s-upd').textContent = toSGT(snap.last_rebalance || liveData?.summary?.updated_at);
  $('nav-chart-title').textContent = `NAV — ${activeStrategy} (${strategy})`;
}

// ─── timezone helper — shift UTC ISO string to Beijing (UTC+8) ─────────────
function toBeijing(iso) {
  if (!iso) return iso;
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const shifted = new Date(d.getTime() + 8 * 3600_000);
  return shifted.toISOString().replace('Z', '');
}

// ─── NAV chart (from nav_history + nav_events) ─────────────────────────────
function buildEventMarkers(events) {
  if (!events || !events.length) return { shapes: [], annotations: [] };
  const shortLabel = { capital: '$', entry: 'EN', exit: 'EX', slot_done: 'OK' };

  // Group by timestamp to merge co-located events
  const grouped = {};
  events.forEach(e => {
    const ts = toBeijing(e.ts);
    if (!grouped[ts]) grouped[ts] = [];
    grouped[ts].push(e);
  });
  const uniqueTs = Object.keys(grouped).sort();

  const shapes = uniqueTs.map(ts => ({
    type: 'line',
    x0: ts, x1: ts, y0: 0, y1: 1,
    xref: 'x', yref: 'paper',
    line: { color: grouped[ts][0].color || '#8b949e', width: 1, dash: 'dot' },
  }));

  const annotations = uniqueTs.map((ts, gi) => {
    const items = grouped[ts];
    const merged = items.map(e => {
      const tag = shortLabel[e.type] || '?';
      const desc = e.label.replace(/^Slot \d+:\s*/, '');
      return `${tag} ${desc}`;
    }).join(' → ');
    return {
      x: ts,
      y: -0.08 - (gi % 3) * 0.07,
      xref: 'x', yref: 'paper',
      text: `<b>${merged}</b>`,
      showarrow: false,
      font: { size: 9, color: items[0].color || '#c9d1d9' },
      textangle: -35,
    };
  });
  return { shapes, annotations };
}

function renderNAVChart() {
  if (!navHistory || !navHistory.length) {
    $('chart-nav').innerHTML = '<div class="loading">Collecting NAV data… (refreshes every 15s)</div>';
    return;
  }

  const colors = ['#3fb950', '#58a6ff', '#bc8cff', '#d29922', '#f0883e', '#8b949e', '#f85149'];
  const timestamps = navHistory.map(r => toBeijing(r.ts));
  const { shapes, annotations } = buildEventMarkers(navEvents);

  if (activeStrategy === 'all') {
    const keys = Object.keys(navHistory[0]).filter(k => k !== 'ts' && k !== 'total');

    const traces = [{
      x: timestamps,
      y: navHistory.map(r => Number(r.total) || 0),
      name: 'Total',
      type: 'scatter', mode: 'lines',
      line: { color: '#ffffff', width: 2.5 },
    }];

    keys.forEach((key, i) => {
      traces.push({
        x: timestamps,
        y: navHistory.map(r => Number(r[key]) || 0),
        name: key,
        type: 'scatter', mode: 'lines',
        line: { color: colors[i % colors.length], width: 1.2 },
      });
    });

    Plotly.react('chart-nav', traces, PLOT_LAYOUT({
      height: 380,
      margin: { l: 50, r: 20, t: 20, b: 90 },
      xaxis: { title: 'Beijing Time (UTC+8)', gridcolor: '#21262d', linecolor: '#30363d', zeroline: false },
      yaxis: { title: 'NAV ($)', gridcolor: '#21262d' },
      shapes, annotations,
    }), PLOT_CONFIG);
  } else {
    const vals = navHistory.map(r => Number(r[activeStrategy]) || 0).filter(v => v > 0);
    if (!vals.length) {
      $('chart-nav').innerHTML = '<div class="loading">No NAV data for this strategy yet</div>';
      return;
    }

    Plotly.react('chart-nav', [{
      x: timestamps.slice(-vals.length),
      y: vals,
      name: 'NAV',
      type: 'scatter', mode: 'lines',
      line: { color: '#3fb950', width: 2 },
      fill: 'tozeroy', fillcolor: 'rgba(63,185,80,.08)',
    }], PLOT_LAYOUT({
      height: 380,
      margin: { l: 50, r: 20, t: 20, b: 90 },
      xaxis: { title: 'Beijing Time (UTC+8)', gridcolor: '#21262d', linecolor: '#30363d', zeroline: false },
      yaxis: { title: 'NAV ($)', gridcolor: '#21262d' },
      shapes, annotations,
    }), PLOT_CONFIG);
  }
}

// ─── positions table ────────────────────────────────────────────────────────
function renderPositions() {
  const portfolios = liveData?.summary?.portfolios || {};

  let allPositions = [];
  if (activeStrategy === 'all') {
    for (const [pid, snap] of Object.entries(portfolios)) {
      for (const [sym, pos] of Object.entries(snap.positions || {})) {
        allPositions.push({ pid, sym, ...pos });
      }
    }
  } else {
    const snap = portfolios[activeStrategy];
    if (snap) {
      for (const [sym, pos] of Object.entries(snap.positions || {})) {
        allPositions.push({ pid: activeStrategy, sym, ...pos });
      }
    }
  }

  if (!allPositions.length) {
    $('pos-tbody').innerHTML = '<tr><td colspan="8" class="muted" style="text-align:center;padding:16px">No open positions</td></tr>';
    return;
  }

  $('pos-tbody').innerHTML = allPositions.map(p => `
    <tr>
      <td><strong>${p.sym}</strong>${activeStrategy === 'all' ? `<br><span class="muted" style="font-size:10px">${p.pid}</span>` : ''}</td>
      <td><span class="badge ${p.side === 'long' ? 'badge-green' : 'badge-red'}">${(p.side || '?').toUpperCase()}</span></td>
      <td class="muted">${fmt(p.qty, 4)}</td>
      <td class="muted">${fmt(p.entry, 4)}</td>
      <td>${fmt(p.mark, 4)}</td>
      <td>$${fmt(p.notional)}</td>
      <td style="color:${colorOf(p.weight)}">${fmtSigned((p.weight || 0) * 100, 1)}%</td>
      <td style="color:${colorOf(p.upnl)}">${fmtSigned(p.upnl)}</td>
    </tr>`).join('');
}

// ─── bills (live from OKX) ──────────────────────────────────────────────────
function renderBills() {
  let bills = billsData || [];

  if (!bills.length) {
    $('bills-tbody').innerHTML = '<tr><td colspan="9" class="muted" style="text-align:center;padding:16px">No bills yet</td></tr>';
    return;
  }

  // Filter by strategy's instruments if a specific strategy is selected
  if (activeStrategy !== 'all') {
    const snap = liveData?.summary?.portfolios?.[activeStrategy];
    if (snap) {
      const instruments = new Set();
      for (const sym of Object.keys(snap.positions || {})) {
        // Convert BTC/USDT → BTC-USDT-SWAP or keep as-is
        const base = sym.split('/')[0].split('-')[0];
        instruments.add(base + '-USDT-SWAP');
      }
      // Also check strategy type for elite strategies
      const strategy = snap.strategy || snap.strategy_id || '';
      if (strategy === 'elite_flow' || strategy === 'elite_alpha') {
        instruments.add('BTC-USDT-SWAP');
        instruments.add('ETH-USDT-SWAP');
      }
      if (instruments.size > 0) {
        bills = bills.filter(b => instruments.has(b.instId));
      }
    }
  }

  // Bills already sorted newest-first from API
  $('bills-tbody').innerHTML = bills.slice(0, 300).map(b => {
    const pnl = Number(b.pnl) || 0;
    const fee = Number(b.fee) || 0;
    return `<tr>
      <td class="muted" style="white-space:nowrap">${toSGT(b.time)}</td>
      <td><strong>${b.instId || '—'}</strong></td>
      <td><span class="badge ${b.side === 'buy' ? 'badge-green' : 'badge-red'}">${(b.side || '?').toUpperCase()}</span></td>
      <td class="muted">${b.fillSz}</td>
      <td class="muted">${fmt(b.fillPx, 2)}</td>
      <td>$${fmt(b.notional)}</td>
      <td style="color:#f85149">${fmt(fee, 4)}</td>
      <td style="color:${colorOf(pnl)}">${pnl !== 0 ? fmtSigned(pnl, 4) : '—'}</td>
      <td><span class="badge badge-blue">${b.tag || '—'}</span></td>
    </tr>`;
  }).join('');
}

// ─── load all data ──────────────────────────────────────────────────────────
async function loadAll() {
  [liveData, navHistory, navEvents, billsData] = await Promise.all([
    API('/api/live'),
    API('/api/nav_history'),
    API('/api/nav_events'),
    API('/api/bills'),
  ]);

  const portfolios = Object.keys(liveData?.summary?.portfolios || {});
  if (!activeStrategy) activeStrategy = 'all';

  makeTabs(portfolios);
  render();
}

// ─── auto-refresh ───────────────────────────────────────────────────────────
loadAll();
setInterval(loadAll, 30_000);
