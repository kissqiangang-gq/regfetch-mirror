// GxVera 境外抓取器 V1.0
// 零依赖（Node 20+ 内置 fetch）。在 GitHub Actions 海外 runner 上运行，
// 抓取 8 条监管源页面 → 正文抽取 → 摘录式摘要 → 内容哈希 → 变更比对 → 落盘。
// 落盘结构：
//   out/latest.json              本轮全量结果（服务器只认这一个文件）
//   out/history/<ts>.json        每轮精简快照（保留最近 90 轮）
//   out/text/<sid>/<pid>.txt     各页最新正文（覆盖写，供对照引用）
//   out/last-run.txt             单行人类可读摘要

import { createHash } from 'node:crypto';
import { mkdir, readFile, writeFile, readdir, unlink } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import path from 'node:path';
import os from 'node:os';

const UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
  '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';

const TIMEOUT_MS = Number(process.env.FETCH_TIMEOUT_MS || 25000);
const MAX_TRIES = Number(process.env.FETCH_TRIES || 3);
const ONLY = (process.env.ONLY || '')
  .split(',')
  .map((s) => s.trim().toLowerCase())
  .filter(Boolean);
const OUT = 'out';
const HISTORY_KEEP = 90;

const ENTITIES = {
  amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ',
  ndash: '–', mdash: '—', rsquo: '’', lsquo: '‘', rdquo: '”', ldquo: '“',
  hellip: '…', copy: '©', reg: '®', trade: '™', euro: '€', pound: '£',
};

function decodeEntities(s) {
  return s
    .replace(/&#x([0-9a-f]+);/gi, (_, h) => String.fromCodePoint(parseInt(h, 16)))
    .replace(/&#(\d+);/g, (_, d) => String.fromCodePoint(parseInt(d, 10)))
    .replace(/&([a-z][a-z0-9]*);/gi, (m, n) => ENTITIES[n.toLowerCase()] ?? m);
}

function htmlToText(html) {
  const body = html
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/<(script|style|noscript|svg|template|iframe)\b[\s\S]*?<\/\1>/gi, ' ')
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<\/(p|div|h1|h2|h3|h4|h5|h6|li|tr|section|article|main|header|footer|td)>/gi, '\n')
    .replace(/<li\b[^>]*>/gi, '\n• ')
    .replace(/<[^>]+>/g, ' ');
  return decodeEntities(body)
    .split('\n')
    .map((l) => l.replace(/[ \t\u00a0\u200b]+/g, ' ').trim())
    .filter((l) => l.length > 0)
    .join('\n')
    .trim();
}

function mainSlice(html) {
  // 尽量只取正文容器，减少导航/页脚噪声影响哈希
  const patterns = [
    /<main\b[^>]*>([\s\S]*?)<\/main>/i,
    /<article\b[^>]*>([\s\S]*?)<\/article>/i,
    /<div[^>]+id=["'](?:content|main-content|main|wrapper)["'][^>]*>([\s\S]*?)<\/div>/i,
    /<body\b[^>]*>([\s\S]*?)<\/body>/i,
  ];
  for (const p of patterns) {
    const m = html.match(p);
    if (m && m[1] && m[1].length > 400) return m[1];
  }
  return html;
}

function pickTitle(html, text) {
  const t = html.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
  if (t) return decodeEntities(t[1]).replace(/\s+/g, ' ').trim().slice(0, 200);
  const h1 = html.match(/<h1[^>]*>([\s\S]*?)<\/h1>/i);
  if (h1) return htmlToText(h1[1]).slice(0, 200);
  return text.split('\n')[0]?.slice(0, 200) || '';
}

const NOISE = /^(home|menu|skip to|search|login|log in|contact|subscribe|newsletter|cookie|privacy|terms|accessibility|sitemap|share|print|download|back to top|français|english)\b/i;

function digestOf(text, limit = 420) {
  const lines = text
    .split('\n')
    .map((l) => l.replace(/^•\s*/, '').trim())
    .filter((l) => l.length >= 60 && !NOISE.test(l) && !/^\W+$/.test(l));
  const picked = [];
  let joined = '';
  for (const l of lines) {
    picked.push(l);
    joined = picked.join(' ');
    if (joined.length >= limit) break;
  }
  return joined.slice(0, limit).trim();
}

const sha256 = (s) => createHash('sha256').update(s, 'utf8').digest('hex');

async function fetchPage(url) {
  let last = null;
  for (let attempt = 1; attempt <= MAX_TRIES; attempt++) {
    const t0 = Date.now();
    const ac = new AbortController();
    const timer = setTimeout(() => ac.abort(), TIMEOUT_MS);
    try {
      const res = await fetch(url, {
        redirect: 'follow',
        signal: ac.signal,
        headers: {
          'User-Agent': UA,
          Accept: 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
          'Accept-Language': 'en-US,en;q=0.9',
          'Cache-Control': 'no-cache',
        },
      });
      const buf = Buffer.from(await res.arrayBuffer());
      const ct = res.headers.get('content-type') || '';
      return {
        status: res.status,
        ok: res.ok,
        bytes: buf.length,
        ms: Date.now() - t0,
        contentType: ct,
        etag: res.headers.get('etag') || '',
        lastModified: res.headers.get('last-modified') || '',
        server: res.headers.get('server') || '',
        body: /html|xml|text/i.test(ct) ? buf.toString('utf8') : null,
        attempts: attempt,
        error: null,
      };
    } catch (e) {
      last = {
        status: 0, ok: false, bytes: 0, ms: Date.now() - t0, contentType: '',
        etag: '', lastModified: '', server: '', body: null, attempts: attempt,
        error: (e && (e.cause?.code || e.name || e.message)) || 'unknown',
      };
      if (attempt < MAX_TRIES) await new Promise((r) => setTimeout(r, 900 * attempt));
    } finally {
      clearTimeout(timer);
    }
  }
  return last;
}

async function loadPrev() {
  const p = path.join(OUT, 'latest.json');
  if (!existsSync(p)) return null;
  try {
    return JSON.parse(await readFile(p, 'utf8'));
  } catch {
    return null;
  }
}

async function pruneHistory() {
  const dir = path.join(OUT, 'history');
  if (!existsSync(dir)) return;
  const files = (await readdir(dir)).filter((f) => f.endsWith('.json')).sort();
  while (files.length > HISTORY_KEEP) {
    await unlink(path.join(dir, files.shift())).catch(() => {});
  }
}

function slug(s) {
  return s.replace(/[^a-z0-9_-]+/gi, '-').replace(/^-+|-+$/g, '').slice(0, 40);
}

async function main() {
  const registry = JSON.parse(await readFile('sources.json', 'utf8'));
  const all = registry.sources.filter((s) => (ONLY.length ? ONLY.includes(s.id) : true));
  if (!all.length) {
    console.error(`ONLY 未匹配任何源：${ONLY.join(',')}`);
    process.exit(1);
  }

  await mkdir(OUT, { recursive: true });
  await mkdir(path.join(OUT, 'history'), { recursive: true });

  const prev = await loadPrev();
  const prevSha = new Map();
  if (prev) {
    for (const s of prev.sources || [])
      for (const p of s.pages || []) prevSha.set(`${s.id}/${p.id}`, p.sha256);
  }

  const startedAt = new Date();
  const result = {
    generated_at: startedAt.toISOString(),
    registry_version: registry.version,
    runner: {
      platform: process.platform,
      node: process.version,
      host: os.hostname(),
      egress: 'github-actions-overseas',
      run_id: process.env.GITHUB_RUN_ID || '',
      ref: process.env.GITHUB_REF_NAME || '',
    },
    sources: [],
    summary: {},
  };

  for (const src of all) {
    const entry = {
      id: src.id, name: src.name, name_cn: src.name_cn || '', country: src.country,
      regulator: src.regulator, home: src.home,
      blocked_from_cn: !!src.blocked_from_cn,
      no_official_abstract: !!src.no_official_abstract,
      ok: false, pages: [],
    };
    for (const pg of src.pages) {
      const r = await fetchPage(pg.url);
      const rec = {
        id: pg.id, url: pg.url, kind: pg.kind,
        status: r.status, ok: false, bytes: r.bytes, ms: r.ms,
        attempts: r.attempts, error: r.error,
        etag: r.etag, last_modified: r.lastModified, server: r.server,
        min_bytes: pg.min_bytes || 0,
      };

      if (r.ok && r.body && r.bytes >= (pg.min_bytes || 0)) {
        const text = htmlToText(mainSlice(r.body));
        if (text.length < (pg.min_text || 0)) {
          rec.error = `text too short (${text.length} < ${pg.min_text})`;
          entry.pages.push(rec);
          console.log(`[${src.id}/${pg.id}] text too short (${text.length})`);
          continue;
        }
        const title = pickTitle(r.body, text);
        const digest = digestOf(text);
        const h = sha256(text.replace(/\r/g, ''));
        rec.ok = true;
        rec.title = title;
        rec.digest = digest;
        rec.digest_source = 'extractive-first-paragraph'; // 非官方摘要，摘录式
        rec.sha256 = h;
        rec.text_bytes = Buffer.byteLength(text, 'utf8');
        rec.changed = prevSha.has(`${src.id}/${pg.id}`) ? prevSha.get(`${src.id}/${pg.id}`) !== h : null;
        const kw = (src.keywords || []).filter((k) => text.toLowerCase().includes(k.toLowerCase()));
        rec.keyword_hits = kw;

        const tdir = path.join(OUT, 'text', src.id);
        await mkdir(tdir, { recursive: true });
        await writeFile(path.join(tdir, `${slug(pg.id)}.txt`), text, 'utf8');
      } else if (r.ok && r.body && r.bytes < (pg.min_bytes || 0)) {
        rec.error = `body too small (${r.bytes} < ${pg.min_bytes})`;
      } else if (r.ok && !r.body) {
        rec.error = `non-text content-type: ${r.contentType}`;
      }

      entry.pages.push(rec);
      console.log(
        `[${src.id}/${pg.id}] status=${rec.status} bytes=${rec.bytes} ms=${rec.ms} ` +
          `ok=${rec.ok}${rec.error ? ` err=${rec.error}` : ''}`
      );
    }
    entry.ok = entry.pages.some((p) => p.ok);
    result.sources.push(entry);
  }

  const pages = result.sources.flatMap((s) => s.pages);
  result.summary = {
    sources_total: result.sources.length,
    sources_ok: result.sources.filter((s) => s.ok).length,
    pages_total: pages.length,
    pages_ok: pages.filter((p) => p.ok).length,
    pages_failed: pages.filter((p) => !p.ok).length,
    pages_changed: pages.filter((p) => p.changed === true).length,
    pages_new: pages.filter((p) => p.changed === null && p.ok).length,
    failed_sources: result.sources.filter((s) => !s.ok).map((s) => s.id),
  };

  await writeFile(path.join(OUT, 'latest.json'), JSON.stringify(result, null, 1), 'utf8');

  const ts = startedAt.toISOString().replace(/[-:]/g, '').replace(/\..+/, 'Z');
  const snap = {
    generated_at: result.generated_at,
    summary: result.summary,
    pages: pages.map((p) => ({ id: p.id, status: p.status, sha256: p.sha256 || '', changed: p.changed, ms: p.ms })),
    sources: result.sources.map((s) => ({ id: s.id, ok: s.ok, page_ids: s.pages.map((p) => p.id) })),
  };
  await writeFile(path.join(OUT, 'history', `${ts}.json`), JSON.stringify(snap), 'utf8');
  await pruneHistory();

  const line =
    `[${result.generated_at}] sources ${result.summary.sources_ok}/${result.summary.sources_total} ` +
    `pages ${result.summary.pages_ok}/${result.summary.pages_total} ` +
    `changed=${result.summary.pages_changed} new=${result.summary.pages_new}` +
    (result.summary.failed_sources.length ? ` FAILED=${result.summary.failed_sources.join(',')}` : '');
  await writeFile(path.join(OUT, 'last-run.txt'), line + '\n', 'utf8');
  console.log(line);
}

main().catch((e) => {
  console.error('fatal:', e);
  process.exit(1);
});
