#!/usr/bin/env node
'use strict';

// Turn a StockCharts snapshot into the public SCTR block.
// Only rankings, counts, row fields, theme labels, and TradingView lines are kept.
// A snapshot that is not from today's Asia/Shanghai date is published as a status
// with no ticker list.
// repository_dispatch type "sctr" should send one key: { "feed": { ...allowlisted } }.

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const INDEX_PATH = process.env.INDEX_PATH || path.join(ROOT, 'index.html');
const DATA_PATH = process.env.SCTR_DATA_PATH || path.join(ROOT, 'data', 'sctr.json');
const START_MARK = '<!-- SCTR:START -->';
const END_MARK = '<!-- SCTR:END -->';
const TV_PART = /^[A-Z]+:[A-Z0-9.]+$/;
const SYMBOL = /^[A-Z0-9.]+$/;

function esc(value) {
  return String(value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[ch]));
}

function shanghaiToday(date = new Date()) {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(date);
  const get = (type) => parts.find((part) => part.type === type).value;
  return `${get('year')}-${get('month')}-${get('day')}`;
}

function text(value, max) {
  if (typeof value !== 'string') return '';
  return value.replace(/\s+/g, ' ').trim().slice(0, max);
}

function rowList(value) {
  return Array.isArray(value) ? value : [];
}

function sctrRow(row) {
  if (!row || typeof row !== 'object') return null;
  const symbol = text(row.symbol, 12).toUpperCase();
  const sctr = Number(row.sctr);
  const name = text(row.name, 80);
  const sectorIndustry = text(row.sector_industry, 80);
  const tvSymbol = text(row.tv_symbol, 20).toUpperCase();
  if (!SYMBOL.test(symbol) || !name || !Number.isFinite(sctr)) return null;
  return {
    symbol,
    sctr,
    name,
    sector_industry: sectorIndustry,
    tv_symbol: TV_PART.test(tvSymbol) ? tvSymbol : '',
  };
}

function finvizRow(row) {
  if (!row || typeof row !== 'object') return null;
  const symbol = text(row.symbol, 12).toUpperCase();
  const name = text(row.name, 80);
  const tvSymbol = text(row.tv_symbol, 20).toUpperCase();
  if (!SYMBOL.test(symbol) || !name) return null;
  return {
    symbol,
    name,
    tv_symbol: TV_PART.test(tvSymbol) ? tvSymbol : '',
  };
}

function tvLine(rows) {
  return rows.map((row) => row.tv_symbol).filter((symbol) => TV_PART.test(symbol)).join(',');
}

function themesFrom(rows) {
  const count = (keyFn) => {
    const map = new Map();
    for (const row of rows) {
      const label = keyFn(row);
      if (!label) continue;
      map.set(label, (map.get(label) || 0) + 1);
    }
    return [...map.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).slice(0, 8);
  };
  return {
    top_sectors: count((row) => text(String(row.sector_industry || '').split(' / ')[0], 40)),
    top_industries: count((row) => text(String(row.sector_industry || '').split(' / ')[1] || '', 40)),
  };
}

function allowlist(input, today) {
  if (!input || typeof input !== 'object') {
    return { status: 'failed', scraped_at_shanghai: '' };
  }
  const scraped = text(input.scraped_at_shanghai, 40);
  const fresh = scraped.slice(0, 10) === today;
  const status = input.status === 'ok' || input.status === 'ok_none_above_96' ? input.status : 'failed';
  if (!fresh || status === 'failed') {
    return {
      status: fresh ? 'failed' : 'stale',
      scraped_at_shanghai: scraped,
    };
  }
  const large = rowList(input.large_cap).map(sctrRow).filter(Boolean);
  const mid = rowList(input.mid_cap).map(sctrRow).filter(Boolean);
  const finviz = rowList(input.finviz_top40).map(finvizRow).filter(Boolean).slice(0, 40);
  let finvizStatus = 'ok';
  if (input.finviz_error || input.finviz_status === 'failed' || input.finviz_status === 'incomplete' || finviz.length < 40) {
    finvizStatus = finviz.length ? 'incomplete' : 'failed';
  }
  const published = {
    rankings_date: text(input.rankings_date, 40),
    scraped_at_shanghai: scraped,
    status,
    counts: {
      large_cap: large.length,
      mid_cap: mid.length,
      finviz: finvizStatus === 'ok' ? finviz.length : 0,
    },
    large_cap: large,
    mid_cap: mid,
    themes: themesFrom([...large, ...mid]),
    finviz_status: finvizStatus,
    finviz_top40: finvizStatus === 'ok' ? finviz : [],
    tv_large_cap: tvLine(large),
    tv_mid_cap: tvLine(mid),
  };
  if (finvizStatus === 'ok') {
    const seen = new Set();
    const merged = [];
    for (const symbol of [...tvLine(large).split(','), ...tvLine(mid).split(','), ...tvLine(finviz).split(',')]) {
      if (symbol && !seen.has(symbol)) {
        seen.add(symbol);
        merged.push(symbol);
      }
    }
    published.tv_merged = merged.join(',');
  }
  return published;
}

function copyBlock(id, label, line) {
  if (!line) return '';
  return `<div class="tv-block"><div class="tv-head"><span>${esc(label)}</span><button type="button" class="copy-btn" data-copy-target="${id}">Copy</button></div><pre id="${id}" class="tv-line">${esc(line)}</pre></div>`;
}

function table(headers, rows) {
  const head = headers.map((header) => `<th>${esc(header)}</th>`).join('');
  const body = rows.length
    ? rows.map((row) => `<tr>${row.map((cell) => `<td>${esc(cell)}</td>`).join('')}</tr>`).join('')
    : `<tr><td colspan="${headers.length}">None</td></tr>`;
  return `<div class="rates-table-wrap"><table class="rates-table"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}

function render(data) {
  if (!data || (data.status !== 'ok' && data.status !== 'ok_none_above_96')) {
    const when = data && data.scraped_at_shanghai ? ` Last scrape: ${esc(data.scraped_at_shanghai)}.` : '';
    const why = data && data.status === 'stale'
      ? 'SCTR leaders were not updated for today.'
      : 'SCTR leaders are not published yet.';
    return `<p class="news-empty">${why}${when}</p>`;
  }
  const header = `<p class="rates-asof">Rankings date ${esc(data.rankings_date || 'Unknown')}. Scraped ${esc(data.scraped_at_shanghai)}. Large cap ${data.counts.large_cap}. Mid cap ${data.counts.mid_cap}. Finviz ${data.counts.finviz}.</p>`;
  if (data.status === 'ok_none_above_96') {
    return `${header}<p class="news-quiet">None are above 96.</p>`;
  }
  const merged = data.finviz_status === 'ok'
    ? copyBlock('tv-merged', 'Merged TradingView line', data.tv_merged)
    : '<p class="rates-alert">Finviz top 40 could not be read or was incomplete. The merged line is omitted.</p>';
  const sctrTable = (rows) => table(
    ['Symbol', 'SCTR', 'Name', 'Sector / industry'],
    rows.map((row) => [row.tv_symbol || row.symbol, Number(row.sctr).toFixed(1), row.name, row.sector_industry]),
  );
  const themeLine = (label, pairs) => {
    if (!pairs.length) return '';
    return `<p class="news-source">${esc(label)}: ${pairs.map(([name, count]) => `${esc(name)} (${count})`).join(', ')}</p>`;
  };
  const finviz = data.finviz_status === 'ok'
    ? `<h3>Finviz top 40</h3>${table(['Ticker', 'Company'], data.finviz_top40.map((row) => [row.symbol, row.name]))}`
    : '';
  const themes = '<h3>Themes</h3>'
    + (themeLine('Sectors', data.themes.top_sectors) || '<p class="news-empty">No sector labels on the scraped rows.</p>')
    + themeLine('Industries', data.themes.top_industries);
  return themes
    + header
    + merged
    + '<h3>Large cap SCTR above 96</h3>'
    + sctrTable(data.large_cap)
    + '<h3>Mid cap SCTR above 96</h3>'
    + sctrTable(data.mid_cap)
    + finviz
    + '<h3>Separate TradingView lines</h3>'
    + copyBlock('tv-large', 'Large cap', data.tv_large_cap)
    + copyBlock('tv-mid', 'Mid cap', data.tv_mid_cap);
}

function splice(html, block) {
  const start = html.indexOf(START_MARK);
  const end = html.indexOf(END_MARK);
  if (start < 0 || end < start) throw new Error('index.html is missing SCTR markers');
  return `${html.slice(0, start + START_MARK.length)}\n${block}\n      ${html.slice(end)}`;
}

function loadInput() {
  const fromFlag = process.argv.indexOf('--from');
  if (fromFlag >= 0) return JSON.parse(fs.readFileSync(process.argv[fromFlag + 1], 'utf8'));
  if (process.env.GITHUB_EVENT_PATH && fs.existsSync(process.env.GITHUB_EVENT_PATH)) {
    const event = JSON.parse(fs.readFileSync(process.env.GITHUB_EVENT_PATH, 'utf8'));
    if (event && event.client_payload && Object.keys(event.client_payload).length) {
      return event.client_payload.feed || event.client_payload;
    }
  }
  if (fs.existsSync(DATA_PATH)) return JSON.parse(fs.readFileSync(DATA_PATH, 'utf8'));
  return null;
}

function main() {
  const input = loadInput();
  const published = allowlist(input, shanghaiToday());
  fs.mkdirSync(path.dirname(DATA_PATH), { recursive: true });
  fs.writeFileSync(DATA_PATH, `${JSON.stringify(published, null, 2)}\n`);
  const html = fs.readFileSync(INDEX_PATH, 'utf8');
  fs.writeFileSync(INDEX_PATH, splice(html, render(published)));
  console.log(`SCTR block rendered. Status: ${published.status}. Large ${published.counts ? published.counts.large_cap : 0}. Mid ${published.counts ? published.counts.mid_cap : 0}.`);
}

if (require.main === module) main();

module.exports = { allowlist, shanghaiToday };
