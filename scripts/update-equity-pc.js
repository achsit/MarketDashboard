#!/usr/bin/env node
'use strict';

const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const DATA_PATH = path.join(ROOT, 'data', 'equity-pc.json');
const INDEX_PATH = path.join(ROOT, 'index.html');

const CBOE_DAILY_URL = 'https://cdn.cboe.com/data/us/options/market_statistics/daily/{date}_daily_options';
const SPX_RECENT_URL = 'https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=1mo&interval=1d';

const START_MARKER = '<!-- EQUITY_PC:START -->';
const END_MARKER = '<!-- EQUITY_PC:END -->';

function formatDateUTC(date) {
  return date.toISOString().slice(0, 10);
}

function addDays(dateStr, delta) {
  const d = new Date(`${dateStr}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + delta);
  return formatDateUTC(d);
}

function isWeekday(dateStr) {
  const day = new Date(`${dateStr}T00:00:00Z`).getUTCDay();
  return day !== 0 && day !== 6;
}

async function fetchJson(url, timeoutMs = 12000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, {
      signal: controller.signal,
      headers: { 'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36' }
    });
    if (res.status === 403 || res.status === 404) return { status: res.status, data: null };
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return { status: res.status, data: await res.json() };
  } finally {
    clearTimeout(timer);
  }
}

async function fetchCboeDay(dateStr) {
  const url = CBOE_DAILY_URL.replace('{date}', dateStr);
  const { status, data } = await fetchJson(url);
  if (status !== 200 || !data) return null;

  const ratioObj = (data.ratios || []).find(
    (r) => String(r.name || '').trim().toUpperCase() === 'EQUITY PUT/CALL RATIO'
  );
  if (!ratioObj || ratioObj.value == null) return null;

  const pc = Number.parseFloat(ratioObj.value);
  if (!Number.isFinite(pc)) return null;

  const volObj = (data['EQUITY OPTIONS'] || []).find(
    (r) => String(r.name || '').trim().toUpperCase() === 'VOLUME'
  );

  return {
    d: dateStr,
    pc: Math.round(pc * 100) / 100,
    c: volObj && Number.isFinite(Number(volObj.call)) ? Number(volObj.call) : null,
    p: volObj && Number.isFinite(Number(volObj.put)) ? Number(volObj.put) : null
  };
}

async function fetchRecentSpx() {
  const map = new Map();
  try {
    const { status, data } = await fetchJson(SPX_RECENT_URL);
    if (status !== 200 || !data?.chart?.result?.[0]) return map;
    const res = data.chart.result[0];
    const ts = res.timestamp || [];
    const closes = res.indicators?.quote?.[0]?.close || [];
    for (let i = 0; i < ts.length; i++) {
      if (closes[i] == null) continue;
      const d = formatDateUTC(new Date(ts[i] * 1000));
      map.set(d, Math.round(closes[i] * 100) / 100);
    }
  } catch (err) {
    console.warn('Warning: failed to fetch recent SPX:', err.message);
  }
  return map;
}

function sma(series, n) {
  if (series.length < n) return null;
  let sum = 0;
  for (let i = series.length - n; i < series.length; i++) sum += series[i].pc;
  return sum / n;
}

function percentileRank(values, target) {
  if (!values.length) return null;
  let belowOrEqual = 0;
  for (const v of values) {
    if (v <= target) belowOrEqual++;
  }
  return Math.round((belowOrEqual / values.length) * 100);
}

function formatInt(n) {
  return n == null ? '—' : Number(n).toLocaleString('en-US');
}

function classifyRegime(pc, sma10) {
  if (pc >= 0.90 || (sma10 != null && sma10 >= 0.80)) {
    return { label: 'Extreme Fear (Contrarian Bullish)', cls: 'is-extreme-fear' };
  }
  if (pc >= 0.75) {
    return { label: 'Elevated Hedging', cls: 'is-elevated' };
  }
  if (pc <= 0.48) {
    return { label: 'Extreme Complacency', cls: 'is-complacent' };
  }
  return { label: 'Neutral', cls: 'is-neutral' };
}

function buildHtmlSummary(payload) {
  const { series } = payload;
  const latest = series[series.length - 1];
  const prev = series[series.length - 2];
  const delta = prev ? latest.pc - prev.pc : 0;
  const deltaSign = delta > 0 ? '+' : delta < 0 ? '−' : '';
  const deltaStr = prev ? `${deltaSign}${Math.abs(delta).toFixed(2)} vs prior` : '';

  const sma5 = sma(series, 5);
  const sma10 = sma(series, 10);
  const sma20 = sma(series, 20);
  const pct = percentileRank(series.map((r) => r.pc), latest.pc);
  const regime = classifyRegime(latest.pc, sma10);

  return [
    `<div class="eqpc-header">`,
    `  <div>`,
    `    <div class="title">Cboe Equity Put/Call Ratio <span class="eqpc-badge ${regime.cls}">${regime.label}</span></div>`,
    `    <div class="caption">Daily Cboe equity options put/call volume ratio (${payload.startDate} to ${payload.endDate}, ${payload.count.toLocaleString('en-US')} sessions) overlaid with S&amp;P 500 to evaluate extreme-fear bottom timing.</div>`,
    `  </div>`,
    `  <a class="eqpc-source-link" href="https://www.cboe.com/markets/us/options/market-statistics/daily/" target="_blank" rel="noopener noreferrer">Cboe Daily Stats ↗</a>`,
    `</div>`,
    `<div class="eqpc-kpis">`,
    `  <div class="eqpc-kpi is-primary">`,
    `    <div class="eqpc-kpi-label">Latest Equity P/C</div>`,
    `    <div class="eqpc-kpi-val">${latest.pc.toFixed(2)}</div>`,
    `    <div class="eqpc-kpi-sub">${latest.d}${deltaStr ? ` · ${deltaStr}` : ''}</div>`,
    `  </div>`,
    `  <div class="eqpc-kpi">`,
    `    <div class="eqpc-kpi-label">5D / 10D / 20D SMA</div>`,
    `    <div class="eqpc-kpi-val">${sma5 != null ? sma5.toFixed(2) : '—'} / ${sma10 != null ? sma10.toFixed(2) : '—'} / ${sma20 != null ? sma20.toFixed(2) : '—'}</div>`,
    `    <div class="eqpc-kpi-sub">Smoothed sentiment trend</div>`,
    `  </div>`,
    `  <div class="eqpc-kpi">`,
    `    <div class="eqpc-kpi-label">Historical Percentile</div>`,
    `    <div class="eqpc-kpi-val">${pct != null ? `${pct}th` : '—'}</div>`,
    `    <div class="eqpc-kpi-sub">Since ${payload.startDate}</div>`,
    `  </div>`,
    `  <div class="eqpc-kpi">`,
    `    <div class="eqpc-kpi-label">Equity Put / Call Vol</div>`,
    `    <div class="eqpc-kpi-val">${formatInt(latest.p)} / ${formatInt(latest.c)}</div>`,
    `    <div class="eqpc-kpi-sub">SPX close: ${latest.spx != null ? latest.spx.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : '—'}</div>`,
    `  </div>`,
    `</div>`
  ].join('\n');
}

async function main() {
  if (!fs.existsSync(DATA_PATH)) {
    throw new Error(`Missing dataset: ${DATA_PATH}`);
  }
  const payload = JSON.parse(fs.readFileSync(DATA_PATH, 'utf8'));
  const byDate = new Map(payload.series.map((r) => [r.d, r]));

  const lastDate = payload.series[payload.series.length - 1].d;
  const scanFrom = addDays(lastDate, -5);
  const todayStr = formatDateUTC(new Date());

  const spxMap = await fetchRecentSpx();

  // Backfill any recent missing SPX values
  for (const [d, spx] of spxMap.entries()) {
    const rec = byDate.get(d);
    if (rec && rec.spx == null) rec.spx = spx;
  }

  let added = 0;
  for (let d = scanFrom; d <= todayStr; d = addDays(d, 1)) {
    if (!isWeekday(d)) continue;
    if (byDate.has(d) && byDate.get(d).spx != null) continue;
    try {
      const cboe = await fetchCboeDay(d);
      if (!cboe) continue;
      const existing = byDate.get(d);
      byDate.set(d, {
        d,
        pc: cboe.pc,
        c: cboe.c,
        p: cboe.p,
        spx: spxMap.get(d) ?? existing?.spx ?? null
      });
      if (!existing) added++;
    } catch (err) {
      console.warn(`Warning: failed fetching Cboe for ${d}:`, err.message);
    }
  }

  const sorted = Array.from(byDate.values()).sort((a, b) => a.d.localeCompare(b.d));
  const updatedPayload = {
    updatedAt: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'),
    startDate: sorted[0].d,
    endDate: sorted[sorted.length - 1].d,
    count: sorted.length,
    series: sorted
  };

  fs.writeFileSync(DATA_PATH, JSON.stringify(updatedPayload));
  console.log(`Equity P/C updated: ${updatedPayload.count} sessions (${updatedPayload.startDate} to ${updatedPayload.endDate}, +${added} new)`);

  if (fs.existsSync(INDEX_PATH)) {
    const html = fs.readFileSync(INDEX_PATH, 'utf8');
    const startIdx = html.indexOf(START_MARKER);
    const endIdx = html.indexOf(END_MARKER);
    if (startIdx !== -1 && endIdx !== -1 && endIdx > startIdx) {
      const block = buildHtmlSummary(updatedPayload);
      const nextHtml =
        html.slice(0, startIdx + START_MARKER.length) +
        '\n' +
        block +
        '\n        ' +
        html.slice(endIdx);
      fs.writeFileSync(INDEX_PATH, nextHtml);
      console.log('Updated #sentiment Equity P/C summary in index.html');
    } else {
      console.warn('Markers EQUITY_PC:START / EQUITY_PC:END not found in index.html');
    }
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
