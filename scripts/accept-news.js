#!/usr/bin/env node
'use strict';

// Validate a market-news digest and splice allowlisted fields into index.html.
// Unknown keys are dropped. A rejected payload does not replace a stored digest.
// This script does not call Gemini and does not read Drive, Notion, or Sheets.

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const INDEX_PATH = process.env.INDEX_PATH || path.join(ROOT, 'index.html');
const DATA_PATH = process.env.NEWS_DATA_PATH || path.join(ROOT, 'data', 'news.json');
const START_MARK = '<!-- NEWS:START -->';
const END_MARK = '<!-- NEWS:END -->';
const PERSONAL = /\b(my position|my portfolio|my book|i hold|i am long|i am short|your position|your portfolio|account size)\b/i;

function esc(value) {
  return String(value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[ch]));
}

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch (err) {
    return null;
  }
}

function loadIncoming() {
  const fileArg = process.argv[2];
  if (fileArg) return readJson(fileArg);
  if (process.env.GITHUB_EVENT_PATH && fs.existsSync(process.env.GITHUB_EVENT_PATH)) {
    const event = readJson(process.env.GITHUB_EVENT_PATH);
    if (event && event.client_payload && Object.keys(event.client_payload).length) {
      return event.client_payload;
    }
  }
  return null;
}

function asText(value, max) {
  if (typeof value !== 'string') return null;
  const text = value.replace(/\s+/g, ' ').trim();
  if (!text || text.length > max) return null;
  return text;
}

function validate(input) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) {
    return { ok: false, reason: 'Digest was not an object.' };
  }
  const sessionDate = asText(input.session_date_et, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(sessionDate || '')) {
    return { ok: false, reason: 'session_date_et must be the New York session date.' };
  }
  const generatedAt = asText(input.generated_at_hkt, 40);
  if (!generatedAt) return { ok: false, reason: 'generated_at_hkt is missing.' };
  if (typeof input.quiet !== 'boolean') return { ok: false, reason: 'quiet must be true or false.' };
  if (!Array.isArray(input.stories) || input.stories.length < 1 || input.stories.length > 5) {
    return { ok: false, reason: 'The digest needs 1 to 5 stories.' };
  }
  const stories = [];
  for (const story of input.stories) {
    if (!story || typeof story !== 'object') return { ok: false, reason: 'A story was not an object.' };
    const headline = asText(story.headline, 180);
    const why = asText(story.why_it_matters, 280);
    const source = asText(story.source, 80);
    if (!headline || !why || !source) {
      return { ok: false, reason: 'Each story needs a headline, a tape line, and a source.' };
    }
    if (PERSONAL.test(`${headline} ${why} ${source}`)) {
      return { ok: false, reason: 'A story mentions a personal book or account, so it was not published.' };
    }
    let sourceUrl = '';
    if (story.source_url != null && story.source_url !== '') {
      sourceUrl = asText(story.source_url, 300);
      if (!sourceUrl || !/^https?:\/\//i.test(sourceUrl)) {
        return { ok: false, reason: 'A source URL must start with http:// or https://.' };
      }
    }
    stories.push({ headline, why_it_matters: why, source, source_url: sourceUrl });
  }
  return {
    ok: true,
    digest: {
      session_date_et: sessionDate,
      generated_at_hkt: generatedAt,
      quiet: input.quiet,
      stories,
    },
  };
}

function render(digest, rejection) {
  if (!digest) {
    const reason = rejection ? ` ${esc(rejection)}` : '';
    return `<p class="news-empty">Digest not published yet.${reason}</p>`;
  }
  const banner = rejection ? `<p class="rates-alert">${esc(rejection)} The previous digest is unchanged.</p>` : '';
  const quiet = digest.quiet ? '<p class="news-quiet">Markets are quiet. These are the five best available stories.</p>' : '';
  const items = digest.stories.map((story) => {
    const source = story.source_url
      ? `<a href="${esc(story.source_url)}">${esc(story.source)}</a>`
      : esc(story.source);
    return `<li><strong>${esc(story.headline)}</strong><span>${esc(story.why_it_matters)}</span><span class="news-source">${source}</span></li>`;
  }).join('');
  return `${banner}<p class="rates-asof">US session ${esc(digest.session_date_et)}. As of ${esc(digest.generated_at_hkt)} HKT.</p>${quiet}<ul class="news-list">${items}</ul>`;
}

function splice(html, block) {
  const start = html.indexOf(START_MARK);
  const end = html.indexOf(END_MARK);
  if (start < 0 || end < start) throw new Error('index.html is missing NEWS markers');
  return `${html.slice(0, start + START_MARK.length)}\n${block}\n      ${html.slice(end)}`;
}

function writeIndex(block) {
  const html = fs.readFileSync(INDEX_PATH, 'utf8');
  fs.writeFileSync(INDEX_PATH, splice(html, block));
}

function main() {
  const incoming = loadIncoming();
  const stored = readJson(DATA_PATH);
  const storedOk = stored ? validate(stored) : null;
  const previous = storedOk && storedOk.ok ? storedOk.digest : null;

  if (!incoming) {
    writeIndex(render(previous, null));
    console.log(previous ? 'News digest rendered from the stored file.' : 'News digest is not published yet.');
    return;
  }

  const result = validate(incoming);
  if (!result.ok) {
    writeIndex(render(previous, result.reason));
    console.error(`News digest rejected: ${result.reason}`);
    return;
  }

  fs.mkdirSync(path.dirname(DATA_PATH), { recursive: true });
  fs.writeFileSync(DATA_PATH, `${JSON.stringify(result.digest, null, 2)}\n`);
  writeIndex(render(result.digest, null));
  console.log(`News digest accepted for ${result.digest.session_date_et}.`);
}

if (require.main === module) main();
