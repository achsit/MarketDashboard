#!/usr/bin/env node
'use strict';

// Fetch official SOFR, IORB, NFCI, and ANFCI prints and splice them into index.html.
// A failed source keeps the last stored official series and is marked stale.
// Missing figures stay blank. Nothing is interpolated or invented.

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const DATA_PATH = path.join(ROOT, 'data', 'rates.json');
const INDEX_PATH = path.join(ROOT, 'index.html');
const START_MARK = '<!-- RATES:START -->';
const END_MARK = '<!-- RATES:END -->';

const IORB_START = '2021-07-29';
const NFCI_START = '2021-11-01';
const DAILY_TAIL = 60;

const SOURCES = [
  {
    id: 'nyFedLatest',
    label: 'NY Fed SOFR (latest)',
    url: 'https://markets.newyorkfed.org/api/rates/secured/sofr/last/1.json',
    kind: 'nyfed',
  },
  {
    id: 'nyFedRecent',
    label: 'NY Fed SOFR (last 15)',
    url: 'https://markets.newyorkfed.org/api/rates/secured/sofr/last/15.json',
    kind: 'nyfed',
  },
  {
    id: 'fredSofr',
    label: 'FRED SOFR',
    url: 'https://fred.stlouisfed.org/graph/fredgraph.csv?id=SOFR',
    kind: 'fred',
    column: 'SOFR',
  },
  {
    id: 'fredIorb',
    label: 'FRED IORB',
    url: 'https://fred.stlouisfed.org/graph/fredgraph.csv?id=IORB',
    kind: 'fred',
    column: 'IORB',
  },
  {
    id: 'fredNfci',
    label: 'FRED NFCI',
    url: 'https://fred.stlouisfed.org/graph/fredgraph.csv?id=NFCI',
    kind: 'fred',
    column: 'NFCI',
  },
  {
    id: 'fredAnfci',
    label: 'FRED ANFCI',
    url: 'https://fred.stlouisfed.org/graph/fredgraph.csv?id=ANFCI',
    kind: 'fred',
    column: 'ANFCI',
  },
];

const LINKS = {
  nyFed: 'https://www.newyorkfed.org/markets/reference-rates/sofr',
  fredSofr: 'https://fred.stlouisfed.org/series/SOFR',
  fredIorb: 'https://fred.stlouisfed.org/series/IORB',
  fredNfci: 'https://fred.stlouisfed.org/series/NFCI',
  fredAnfci: 'https://fred.stlouisfed.org/series/ANFCI',
};

function roundTo(n, digits) {
  const factor = 10 ** digits;
  return Math.round((n + Number.EPSILON) * factor) / factor;
}

function shanghaiStamp(date) {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(date);
  const get = (type) => parts.find((part) => part.type === type).value;
  return `${get('year')}-${get('month')}-${get('day')} ${get('hour')}:${get('minute')} Asia/Shanghai`;
}

function esc(value) {
  return String(value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[ch]));
}

function formatPercent(n) {
  if (!Number.isFinite(n)) return null;
  const two = roundTo(n, 2);
  if (Math.abs(n - two) < 1e-9) return two.toFixed(2);
  return roundTo(n, 4).toFixed(4);
}

function formatSigned(n, digits) {
  if (!Number.isFinite(n)) return null;
  const rounded = roundTo(n, digits);
  const body = Math.abs(rounded).toFixed(digits);
  if (rounded > 0) return `+${body}`;
  if (rounded < 0) return `−${body}`;
  return Number(0).toFixed(digits);
}

function formatBps(n) {
  if (!Number.isFinite(n)) return null;
  const rounded = roundTo(n, 2);
  const digits = Math.abs(rounded - Math.round(rounded)) < 1e-9 ? 0 : 2;
  return formatSigned(rounded, digits);
}

function ratesEqual(a, b) {
  return Number.isFinite(a) && Number.isFinite(b) && roundTo(a, 4) === roundTo(b, 4);
}

function latestPoint(points) {
  return points && points.length ? points[points.length - 1] : null;
}

function valueOnOrBefore(points, date) {
  let lo = 0;
  let hi = points.length - 1;
  let found = null;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (points[mid].date <= date) {
      found = points[mid];
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

function exactValue(points, date) {
  let lo = 0;
  let hi = points.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (points[mid].date === date) return points[mid];
    if (points[mid].date < date) lo = mid + 1;
    else hi = mid - 1;
  }
  return null;
}

function utcWeekday(isoDate) {
  const [year, month, day] = isoDate.split('-').map(Number);
  return new Date(Date.UTC(year, month - 1, day)).getUTCDay();
}

function isoWeekKey(isoDate) {
  const [year, month, day] = isoDate.split('-').map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  const weekday = date.getUTCDay() || 7;
  date.setUTCDate(date.getUTCDate() + 4 - weekday);
  const yearStart = new Date(Date.UTC(date.getUTCFullYear(), 0, 1));
  const week = Math.ceil(((date - yearStart) / 86400000 + 1) / 7);
  return `${date.getUTCFullYear()}-W${String(week).padStart(2, '0')}`;
}

function fromDate(points, start) {
  return points.filter((point) => point.date >= start);
}

function fridayPoints(points) {
  const fridays = points.filter((point) => utcWeekday(point.date) === 5);
  return fridays.length ? fridays : points.slice();
}

function parseFred(csv, column) {
  const lines = csv.trim().split(/\r?\n/);
  if (!lines.length) throw new Error('empty CSV');
  const header = lines[0].split(',').map((cell) => cell.trim());
  const dateIdx = header.indexOf('observation_date');
  const valueIdx = header.indexOf(column);
  if (dateIdx < 0 || valueIdx < 0) throw new Error(`unexpected FRED header: ${lines[0]}`);
  const points = [];
  for (const line of lines.slice(1)) {
    if (!line.trim()) continue;
    const cols = line.split(',');
    const date = (cols[dateIdx] || '').trim();
    const raw = (cols[valueIdx] || '').trim();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) continue;
    if (raw === '' || raw === '.') continue;
    const value = Number(raw);
    if (!Number.isFinite(value)) continue;
    points.push({ date, value });
  }
  points.sort((a, b) => a.date.localeCompare(b.date));
  if (!points.length) throw new Error(`no ${column} observations`);
  return points;
}

function parseNyFed(body) {
  const parsed = JSON.parse(body);
  if (!parsed || !Array.isArray(parsed.refRates)) throw new Error('NY Fed response has no refRates');
  const points = [];
  for (const row of parsed.refRates) {
    if (!row || !/^\d{4}-\d{2}-\d{2}$/.test(row.effectiveDate)) continue;
    const value = Number(row.percentRate);
    if (!Number.isFinite(value)) continue;
    points.push({ date: row.effectiveDate, value });
  }
  points.sort((a, b) => a.date.localeCompare(b.date));
  if (!points.length) throw new Error('NY Fed response has no SOFR prints');
  return points;
}

function loadPrevious() {
  try {
    const parsed = JSON.parse(fs.readFileSync(DATA_PATH, 'utf8'));
    if (!parsed || parsed.schema !== 1 || !parsed.series) return null;
    return parsed;
  } catch (err) {
    return null;
  }
}

function emptySeries() {
  return { fetchedAtShanghai: null, stale: false, points: [] };
}

async function fetchOnce(source) {
  const response = await fetch(source.url, {
    headers: {
      'user-agent': 'MarketDashboard/1.0 (public funding rates)',
      accept: source.kind === 'nyfed' ? 'application/json' : 'text/csv,*/*',
    },
    signal: AbortSignal.timeout(45000),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const body = await response.text();
  return source.kind === 'nyfed' ? parseNyFed(body) : parseFred(body, source.column);
}

async function fetchSource(source, failSet) {
  if (failSet.has(source.id)) throw new Error('simulated source failure');
  let lastError;
  for (let attempt = 1; attempt <= 2; attempt += 1) {
    try {
      return await fetchOnce(source);
    } catch (err) {
      lastError = err;
      if (attempt === 1) await new Promise((resolve) => setTimeout(resolve, 1500));
    }
  }
  throw lastError;
}

function adopt(source, result, previous, fetchedAtShanghai) {
  if (result.status === 'fulfilled') {
    return {
      fetchedAtShanghai,
      stale: false,
      points: result.value,
      error: null,
    };
  }
  const message = result.reason && result.reason.message ? result.reason.message : 'fetch failed';
  const prior = previous && previous.series && previous.series[source.id];
  if (prior && Array.isArray(prior.points) && prior.points.length) {
    return {
      fetchedAtShanghai: prior.fetchedAtShanghai || null,
      stale: true,
      points: prior.points,
      error: message,
      keptPrevious: true,
    };
  }
  return {
    fetchedAtShanghai: null,
    stale: false,
    points: [],
    error: message,
    keptPrevious: false,
  };
}

function joinSofrIorb(sofrPoints, iorbPoints) {
  const rows = [];
  for (const point of fromDate(sofrPoints, IORB_START)) {
    const iorb = valueOnOrBefore(iorbPoints, point.date);
    if (!iorb || iorb.date < IORB_START) continue;
    rows.push({
      date: point.date,
      sofr: point.value,
      iorb: iorb.value,
      spread: roundTo(point.value - iorb.value, 4),
    });
  }
  return rows;
}

function sampleJoined(rows) {
  if (rows.length <= DAILY_TAIL) return rows;
  const daily = rows.slice(-DAILY_TAIL);
  const cutoff = daily[0].date;
  const older = [];
  let weekKey = null;
  let last = null;
  for (const row of rows) {
    if (row.date >= cutoff) break;
    const key = isoWeekKey(row.date);
    if (weekKey && key !== weekKey && last) older.push(last);
    weekKey = key;
    last = row;
  }
  if (last) older.push(last);
  const sampled = older.concat(daily);
  if (rows.length && (!sampled.length || sampled[0].date !== rows[0].date)) {
    return [rows[0], ...sampled];
  }
  return sampled;
}

function chartSofrPoints(fredSofr, nyFedLatest, nyFedRecent) {
  if (fredSofr.points.length && !fredSofr.stale) {
    const fredLast = latestPoint(fredSofr.points);
    const nyLast = latestPoint(nyFedLatest.points);
    if (!nyFedLatest.stale && nyLast && fredLast && nyLast.date > fredLast.date) {
      return fredSofr.points.concat([nyLast]);
    }
    return fredSofr.points;
  }
  if (fredSofr.points.length) return fredSofr.points;
  if (nyFedRecent.points.length) return nyFedRecent.points;
  return nyFedLatest.points.slice();
}

function buildModel(series, fetchedAtShanghai) {
  const ny = latestPoint(series.nyFedLatest.points);
  const fred = latestPoint(series.fredSofr.points);
  const iorb = latestPoint(series.fredIorb.points);
  const nfciPoints = fridayPoints(fromDate(series.fredNfci.points, NFCI_START));
  const anfciPoints = fridayPoints(fromDate(series.fredAnfci.points, NFCI_START));
  const nfci = latestPoint(nfciPoints);
  const nfciPrev = nfciPoints.length >= 2 ? nfciPoints[nfciPoints.length - 2] : null;

  const sofrFresh = !series.nyFedLatest.error;
  const fredFresh = !series.fredSofr.error;
  let sofr = null;
  let sofrSource = null;
  let sofrStale = false;
  if (ny && sofrFresh) {
    sofr = ny;
    sofrSource = 'nyfed';
    sofrStale = false;
  } else if (fred && fredFresh) {
    sofr = fred;
    sofrSource = 'fred';
    sofrStale = false;
  } else if (ny) {
    sofr = ny;
    sofrSource = 'nyfed';
    sofrStale = true;
  } else if (fred) {
    sofr = fred;
    sofrSource = 'fred';
    sofrStale = true;
  }
  let crossStatus = 'incomplete';
  let crossText = 'Cross-check incomplete.';
  if (sofrFresh && fredFresh && ny && fred) {
    if (ny.date === fred.date && ratesEqual(ny.value, fred.value)) {
      crossStatus = 'match';
      crossText = `NY Fed and FRED SOFR match at ${formatPercent(ny.value)}% on ${ny.date}.`;
    } else {
      crossStatus = 'differ';
      crossText = `NY Fed SOFR is ${formatPercent(ny.value)}% on ${ny.date}. FRED SOFR is ${formatPercent(fred.value)}% on ${fred.date}. Both are shown.`;
    }
  } else if (!sofrFresh && !fredFresh) {
    crossText = 'Cross-check incomplete. NY Fed SOFR and FRED SOFR were not refreshed.';
  } else if (!sofrFresh) {
    crossText = fred
      ? `Cross-check incomplete. NY Fed SOFR was not refreshed. FRED SOFR is ${formatPercent(fred.value)}% on ${fred.date}.`
      : 'Cross-check incomplete. NY Fed SOFR was not refreshed.';
  } else {
    crossText = ny
      ? `Cross-check incomplete. FRED SOFR was not refreshed. NY Fed SOFR is ${formatPercent(ny.value)}% on ${ny.date}.`
      : 'Cross-check incomplete. FRED SOFR was not refreshed.';
  }

  const fredDiffers = Boolean(
    sofrFresh && fredFresh && ny && fred && (ny.date !== fred.date || !ratesEqual(ny.value, fred.value)),
  );

  let spread = null;
  if (sofr && iorb) {
    const pp = roundTo(sofr.value - iorb.value, 4);
    spread = {
      pp,
      bps: roundTo(pp * 100, 2),
      stale: Boolean(sofrStale || series.fredIorb.stale),
      sofrDate: sofr.date,
      iorbDate: iorb.date,
      sofrSource,
    };
  }
  let fredSpread = null;
  if (fredDiffers && fred && iorb && !ratesEqual(fred.value, sofr.value)) {
    const pp = roundTo(fred.value - iorb.value, 4);
    fredSpread = {
      pp,
      bps: roundTo(pp * 100, 2),
      sofrDate: fred.date,
      iorbDate: iorb.date,
    };
  }

  let wow = null;
  if (nfci && nfciPrev) wow = roundTo(nfci.value - nfciPrev.value, 4);
  let stance = null;
  if (nfci) {
    if (nfci.value > 0) stance = 'Tighter than average';
    else if (nfci.value < 0) stance = 'Looser than average';
    else stance = 'In line with average';
  }

  let recent = [];
  let recentStale = false;
  if (series.nyFedRecent.points.length && !series.nyFedRecent.stale) {
    recent = series.nyFedRecent.points;
  } else if (series.fredSofr.points.length && !series.fredSofr.stale) {
    recent = series.fredSofr.points;
  } else if (series.nyFedRecent.points.length) {
    recent = series.nyFedRecent.points;
    recentStale = true;
  } else {
    recent = series.fredSofr.points;
    recentStale = Boolean(series.fredSofr.stale);
  }
  const last10Sofr = recent.slice(-10).reverse().map((point) => {
    const iorbPoint = series.fredIorb.points.length
      ? valueOnOrBefore(series.fredIorb.points, point.date)
      : null;
    const iorbValue = iorbPoint && iorbPoint.date >= IORB_START ? iorbPoint.value : null;
    return {
      date: point.date,
      sofr: point.value,
      iorb: iorbValue,
      spread: iorbValue == null ? null : roundTo(point.value - iorbValue, 4),
      stale: recentStale || series.fredIorb.stale,
    };
  });

  const last10Nfci = nfciPoints.slice(-10).reverse().map((point) => {
    const adjusted = exactValue(anfciPoints, point.date);
    return {
      date: point.date,
      nfci: point.value,
      anfci: adjusted ? adjusted.value : null,
      stale: series.fredNfci.stale || series.fredAnfci.stale,
    };
  });

  const joined = sampleJoined(joinSofrIorb(
    chartSofrPoints(series.fredSofr, series.nyFedLatest, series.nyFedRecent),
    series.fredIorb.points,
  ));
  const nfciChart = nfciPoints.map((point) => {
    const adjusted = exactValue(anfciPoints, point.date);
    return { date: point.date, nfci: point.value, anfci: adjusted ? adjusted.value : null };
  });

  const failures = SOURCES.filter((source) => series[source.id].error).map((source) => ({
    id: source.id,
    label: source.label,
    url: source.url,
    message: series[source.id].error,
    keptPrevious: Boolean(series[source.id].keptPrevious),
  }));

  return {
    schema: 1,
    asOfShanghai: fetchedAtShanghai,
    crossCheck: { status: crossStatus, text: crossText },
    failures,
    headline: {
      spread,
      fredSpread,
      sofr: sofr
        ? { value: sofr.value, date: sofr.date, source: sofrSource, stale: Boolean(sofrStale) }
        : null,
      fredSofr: fred ? { value: fred.value, date: fred.date, differs: fredDiffers, stale: series.fredSofr.stale } : null,
      iorb: iorb ? { value: iorb.value, date: iorb.date, stale: series.fredIorb.stale } : null,
      nfci: nfci
        ? {
            value: nfci.value,
            date: nfci.date,
            wow,
            stance,
            stale: series.fredNfci.stale,
          }
        : null,
    },
    last10Sofr,
    last10Nfci,
    charts: {
      sofrIorb: joined,
      spread: joined,
      nfci: nfciChart,
      sofrHistoryStale: series.fredSofr.stale,
      iorbStale: series.fredIorb.stale,
      nfciStale: series.fredNfci.stale,
      anfciStale: series.fredAnfci.stale,
    },
    series: {
      nyFedLatest: publicSeries('nyFedLatest', series.nyFedLatest),
      nyFedRecent: publicSeries('nyFedRecent', series.nyFedRecent),
      fredSofr: publicSeries('fredSofr', series.fredSofr),
      fredIorb: publicSeries('fredIorb', series.fredIorb),
      fredNfci: publicSeries('fredNfci', series.fredNfci),
      fredAnfci: publicSeries('fredAnfci', series.fredAnfci),
    },
  };
}

function publicSeries(id, series) {
  const start = id === 'fredNfci' || id === 'fredAnfci'
    ? NFCI_START
    : (id === 'fredSofr' || id === 'fredIorb' ? IORB_START : null);
  const points = start ? series.points.filter((point) => point.date >= start) : series.points;
  return {
    fetchedAtShanghai: series.fetchedAtShanghai,
    stale: series.stale,
    points,
  };
}

function niceDomain(min, max, includeZero) {
  if (includeZero) {
    min = Math.min(min, 0);
    max = Math.max(max, 0);
  }
  if (!(max > min)) {
    const pad = Math.abs(min) > 1 ? Math.abs(min) * 0.08 : 0.05;
    min -= pad;
    max += pad;
  }
  const span = max - min;
  const rough = span / 4;
  const mag = 10 ** Math.floor(Math.log10(Math.abs(rough) || 1));
  const err = rough / mag;
  const step = err >= 7.5 ? 10 * mag : err >= 3.5 ? 5 * mag : err >= 1.5 ? 2 * mag : mag;
  const niceMin = Math.floor(min / step) * step;
  const niceMax = Math.ceil(max / step) * step;
  const ticks = [];
  for (let value = niceMin; value <= niceMax + step * 0.001; value += step) {
    ticks.push(roundTo(value, 6));
  }
  return { min: niceMin, max: niceMax === niceMin ? niceMin + step : niceMax, ticks, step };
}

function formatTick(value, step) {
  const digits = step >= 1 ? 0 : step >= 0.1 ? 1 : step >= 0.01 ? 2 : 3;
  return roundTo(value, digits).toFixed(digits);
}

function lineChart(spec) {
  const width = 920;
  const height = 300;
  const left = 56;
  const right = 16;
  const top = 34;
  const bottom = 36;
  const plotW = width - left - right;
  const plotH = height - top - bottom;
  const dated = spec.series.flatMap((series) => series.points);
  if (!dated.length) return '';
  const times = dated.map((point) => Date.parse(`${point.date}T00:00:00Z`));
  const t0 = Math.min(...times);
  const t1 = Math.max(...times);
  const values = dated.map((point) => point.value);
  const domain = niceDomain(Math.min(...values), Math.max(...values), spec.includeZero);
  const xOf = (date) => {
    const t = Date.parse(`${date}T00:00:00Z`);
    if (t1 === t0) return left + plotW / 2;
    return left + ((t - t0) / (t1 - t0)) * plotW;
  };
  const yOf = (value) => top + ((domain.max - value) / (domain.max - domain.min)) * plotH;
  const grid = domain.ticks.map((tick) => {
    const y = yOf(tick);
    return `<line x1="${left}" y1="${y.toFixed(1)}" x2="${width - right}" y2="${y.toFixed(1)}" stroke="rgba(255,255,255,.08)" />`
      + `<text x="${left - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#9cafc9" font-size="11">${esc(formatTick(tick, domain.step))}</text>`;
  }).join('');
  const drawable = spec.series.filter((series) => series.points.length);
  const paths = drawable.map((series) => {
    const cmds = series.points.map((point, index) => {
      const cmd = index === 0 ? 'M' : 'L';
      return `${cmd}${xOf(point.date).toFixed(1)} ${yOf(point.value).toFixed(1)}`;
    }).join(' ');
    return `<path d="${cmds}" fill="none" stroke="${series.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" />`;
  }).join('');
  const uniqueDates = [...new Set(dated.map((point) => point.date))].sort();
  const labelDates = [
    uniqueDates[0],
    uniqueDates[Math.floor(uniqueDates.length / 2)],
    uniqueDates[uniqueDates.length - 1],
  ].filter((date, index, all) => all.indexOf(date) === index);
  const xLabels = labelDates.map((date, index) => {
    const anchor = index === 0 ? 'start' : index === labelDates.length - 1 ? 'end' : 'middle';
    return `<text x="${xOf(date).toFixed(1)}" y="${height - 12}" text-anchor="${anchor}" fill="#9cafc9" font-size="11">${esc(date)}</text>`;
  }).join('');
  const zero = spec.includeZero && domain.min < 0 && domain.max > 0
    ? `<line x1="${left}" y1="${yOf(0).toFixed(1)}" x2="${width - right}" y2="${yOf(0).toFixed(1)}" stroke="rgba(255,255,255,.28)" />`
    : '';
  const legend = drawable.map((series, index) => (
    `<rect x="${left + index * 150}" y="10" width="14" height="4" rx="2" fill="${series.color}" />`
    + `<text x="${left + 20 + index * 150}" y="16" fill="#e8eefc" font-size="12">${esc(series.name)}</text>`
  )).join('');
  return `<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="${esc(spec.label)}" font-family="Inter, ui-sans-serif, system-ui, sans-serif">`
    + `<title>${esc(spec.label)}</title>`
    + grid + zero + paths + xLabels + legend
    + `</svg>`;
}

function statCard(kicker, valueHtml, meta, stale) {
  return `<article class="rates-stat${stale ? ' is-stale' : ''}">`
    + `<p class="rates-kicker">${esc(kicker)}</p>`
    + `<p class="rates-value">${valueHtml}</p>`
    + `<p class="rates-meta">${meta}</p>`
    + `</article>`;
}

function dash() {
  return '<span class="rates-missing">—</span>';
}

function renderHtml(model) {
  const failureHtml = model.failures.length
    ? `<ul class="rates-alert">${model.failures.map((failure) => {
        const outcome = failure.keptPrevious
          ? 'Last official print kept.'
          : 'No stored print, so this figure is blank.';
        return `<li>${esc(failure.label)} failed (${esc(failure.message)}). ${outcome} <a href="${esc(failure.url)}">${esc(failure.url)}</a></li>`;
      }).join('')}</ul>`
    : '';

  const spread = model.headline.spread;
  const spreadValue = spread
    ? `${esc(formatSigned(spread.pp, 2))} pp <span>${esc(formatBps(spread.bps))} bp</span>`
    : dash();
  const spreadMeta = spread
    ? `${esc(formatPercent(model.headline.sofr.value))}% on ${esc(spread.sofrDate)} minus ${esc(formatPercent(model.headline.iorb.value))}% on ${esc(spread.iorbDate)}${spread.stale ? ' · stale' : ''}`
    : 'Spread needs both a SOFR print and an IORB print.';
  const fredSpread = model.headline.fredSpread;
  const fredSpreadMeta = fredSpread
    ? `<br />FRED spread ${esc(formatSigned(fredSpread.pp, 2))} pp (${esc(formatBps(fredSpread.bps))} bp), FRED SOFR ${esc(formatPercent(model.headline.fredSofr.value))}% on ${esc(fredSpread.sofrDate)}.`
    : '';

  const sofr = model.headline.sofr;
  const fred = model.headline.fredSofr;
  const sofrValue = sofr ? `${esc(formatPercent(sofr.value))}%` : dash();
  let sofrMeta = sofr
    ? `Effective ${esc(sofr.date)} · ${sofr.source === 'nyfed' ? 'NY Fed' : 'FRED'}${sofr.stale ? ' · stale' : ''}`
    : 'No SOFR print.';
  if (sofr && fred && fred.differs) {
    sofrMeta += `<br />FRED SOFR ${esc(formatPercent(fred.value))}% on ${esc(fred.date)}${fred.stale ? ' · stale' : ''}.`;
  }

  const iorb = model.headline.iorb;
  const iorbValue = iorb ? `${esc(formatPercent(iorb.value))}%` : dash();
  const iorbMeta = iorb
    ? `Effective ${esc(iorb.date)}${iorb.stale ? ' · stale' : ''}`
    : 'No IORB print.';

  const nfci = model.headline.nfci;
  const nfciValue = nfci ? esc(formatSigned(nfci.value, 3)) : dash();
  const nfciMeta = nfci
    ? `Week ending ${esc(nfci.date)} · WoW ${nfci.wow == null ? '—' : esc(formatSigned(nfci.wow, 3))} · ${esc(nfci.stance)}${nfci.stale ? ' · stale' : ''}`
    : 'No NFCI print.';

  const stats = `<div class="rates-stats">`
    + statCard('SOFR − IORB', spreadValue, spreadMeta + fredSpreadMeta, Boolean(spread && spread.stale))
    + statCard('SOFR', sofrValue, sofrMeta, Boolean(sofr && sofr.stale))
    + statCard('IORB', iorbValue, iorbMeta, Boolean(iorb && iorb.stale))
    + statCard('NFCI', nfciValue, nfciMeta, Boolean(nfci && nfci.stale))
    + `</div>`;

  const charts = [
    renderChart({
      title: 'SOFR and IORB',
      note: 'Weekly samples before the last 60 sessions, then daily. Starts at IORB inception on 2021-07-29.',
      stale: model.charts.sofrHistoryStale || model.charts.iorbStale,
      svg: lineChart({
        label: 'SOFR and IORB since 2021-07-29',
        includeZero: false,
        series: [
          { name: 'SOFR', color: '#7dd3fc', points: model.charts.sofrIorb.map((row) => ({ date: row.date, value: row.sofr })) },
          { name: 'IORB', color: '#fbbf24', points: model.charts.sofrIorb.map((row) => ({ date: row.date, value: row.iorb })) },
        ],
      }),
    }),
    renderChart({
      title: 'SOFR − IORB',
      note: 'Percentage points. Negative means SOFR is below IORB.',
      stale: model.charts.sofrHistoryStale || model.charts.iorbStale,
      svg: lineChart({
        label: 'SOFR minus IORB since 2021-07-29',
        includeZero: true,
        series: [
          { name: 'Spread', color: '#a5b4fc', points: model.charts.spread.map((row) => ({ date: row.date, value: row.spread })) },
        ],
      }),
    }),
    renderChart({
      title: 'NFCI and ANFCI',
      note: 'Weekly Friday week-ending values from November 2021. Positive is tighter than average. Negative is looser.',
      stale: model.charts.nfciStale || model.charts.anfciStale,
      svg: lineChart({
        label: 'NFCI and ANFCI since November 2021',
        includeZero: true,
        series: [
          { name: 'NFCI', color: '#7dd3fc', points: model.charts.nfci.map((row) => ({ date: row.date, value: row.nfci })) },
          {
            name: 'ANFCI',
            color: '#fbbf24',
            points: model.charts.nfci.filter((row) => row.anfci != null).map((row) => ({ date: row.date, value: row.anfci })),
          },
        ],
      }),
    }),
  ].join('');

  const sofrRows = model.last10Sofr.length
    ? model.last10Sofr.map((row) => (
      `<tr><td>${esc(row.date)}</td><td>${esc(formatPercent(row.sofr))}</td><td>${row.iorb == null ? '—' : esc(formatPercent(row.iorb))}</td><td>${row.spread == null ? '—' : esc(formatSigned(row.spread, 2))}</td></tr>`
    )).join('')
    : '<tr><td colspan="4">No SOFR prints.</td></tr>';
  const nfciRows = model.last10Nfci.length
    ? model.last10Nfci.map((row) => (
      `<tr><td>${esc(row.date)}</td><td>${esc(formatSigned(row.nfci, 3))}</td><td>${row.anfci == null ? '—' : esc(formatSigned(row.anfci, 3))}</td></tr>`
    )).join('')
    : '<tr><td colspan="3">No NFCI prints.</td></tr>';

  const sofrTableNote = model.last10Sofr.some((row) => row.stale) ? ' <span class="rates-stale">stale</span>' : '';
  const nfciTableNote = model.last10Nfci.some((row) => row.stale) ? ' <span class="rates-stale">stale</span>' : '';
  const tables = `<div class="rates-tables">`
    + `<div class="rates-table-wrap"><h3>Last 10 SOFR prints${sofrTableNote}</h3><table class="rates-table"><thead><tr><th>Effective Date</th><th>SOFR</th><th>IORB</th><th>SOFR − IORB</th></tr></thead><tbody>${sofrRows}</tbody></table></div>`
    + `<div class="rates-table-wrap"><h3>Last 10 NFCI prints${nfciTableNote}</h3><table class="rates-table"><thead><tr><th>Week Ending</th><th>NFCI</th><th>ANFCI</th></tr></thead><tbody>${nfciRows}</tbody></table></div>`
    + `</div>`;

  const defs = `<div class="rates-defs">`
    + `<p><strong>SOFR</strong> is the Secured Overnight Financing Rate published by the New York Fed. <a href="${LINKS.nyFed}">New York Fed</a> · <a href="${LINKS.fredSofr}">FRED SOFR</a></p>`
    + `<p><strong>IORB</strong> is the interest rate the Federal Reserve pays on reserve balances. <a href="${LINKS.fredIorb}">FRED IORB</a></p>`
    + `<p><strong>SOFR − IORB</strong> is the spread in percentage points. Basis points equal that spread times 100. A negative spread means SOFR is below IORB.</p>`
    + `<p><strong>NFCI</strong> is the Chicago Fed National Financial Conditions Index. Positive is tighter than the historical average, and negative is looser. <strong>ANFCI</strong> is the adjusted index. <a href="${LINKS.fredNfci}">FRED NFCI</a> · <a href="${LINKS.fredAnfci}">FRED ANFCI</a></p>`
    + `</div>`;

  return `<p class="rates-asof">As of ${esc(model.asOfShanghai)}. ${esc(model.crossCheck.text)}</p>`
    + failureHtml
    + stats
    + charts
    + tables
    + defs;
}

function renderChart(spec) {
  const body = spec.svg
    ? spec.svg
    : '<p class="rates-missing">Chart unavailable. The official series was not loaded.</p>';
  const stale = spec.stale ? ' <span class="rates-stale">stale</span>' : '';
  return `<figure class="rates-chart"><figcaption>${esc(spec.title)}${stale}</figcaption>${body}<p class="rates-note">${esc(spec.note)}</p></figure>`;
}

function spliceIndex(html, block) {
  const start = html.indexOf(START_MARK);
  const end = html.indexOf(END_MARK);
  if (start < 0 || end < start) {
    throw new Error('index.html is missing RATES markers');
  }
  return `${html.slice(0, start + START_MARK.length)}\n${block}\n      ${html.slice(end)}`;
}

async function main() {
  const failSet = new Set(
    (process.env.RATES_FAIL_SOURCES || '').split(',').map((item) => item.trim()).filter(Boolean),
  );
  const fetchedAtShanghai = shanghaiStamp(new Date());
  const previous = loadPrevious();
  const results = await Promise.all(SOURCES.map(async (source) => {
    try {
      const points = await fetchSource(source, failSet);
      return { status: 'fulfilled', value: points };
    } catch (err) {
      return { status: 'rejected', reason: err };
    }
  }));

  const series = {};
  SOURCES.forEach((source, index) => {
    series[source.id] = adopt(source, results[index], previous, fetchedAtShanghai);
    if (series[source.id].error) {
      const outcome = series[source.id].keptPrevious ? 'kept last official print' : 'no stored print';
      console.error(`${source.label} failed (${series[source.id].error}); ${outcome}. ${source.url}`);
    }
  });

  const model = buildModel(series, fetchedAtShanghai);
  fs.mkdirSync(path.dirname(DATA_PATH), { recursive: true });
  const persisted = {
    schema: model.schema,
    asOfShanghai: model.asOfShanghai,
    crossCheck: model.crossCheck,
    failures: model.failures,
    headline: model.headline,
    last10Sofr: model.last10Sofr,
    last10Nfci: model.last10Nfci,
    series: model.series,
  };
  fs.writeFileSync(DATA_PATH, `${JSON.stringify(persisted)}\n`);
  const html = fs.readFileSync(INDEX_PATH, 'utf8');
  fs.writeFileSync(INDEX_PATH, spliceIndex(html, renderHtml(model)));
  console.log(`Funding rates written. Cross-check: ${model.crossCheck.status}. As of ${model.asOfShanghai}.`);
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
