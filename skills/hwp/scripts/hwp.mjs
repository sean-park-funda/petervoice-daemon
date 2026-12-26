#!/usr/bin/env node
// 한글(hwp · hwpx) 파일 읽기 — 글 · 표 · 메모를 글로 내고, 인쇄용 PDF 로 바꾼다. 한컴 설치 · sudo 가 필요 없다.
//   node hwp.mjs read <파일> [--out 낼파일.txt]
//   node hwp.mjs pdf  <파일> <낼파일.pdf>
// 여는 도구: npm @rhwp/core (MIT · Edward Kim). 첫 실행 때 ~/.cache/pv-hwp 에 한 번 설치한다(34MB). 파일은 이 기기 밖으로 나가지 않는다.
import { execFileSync, spawn } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import zlib from 'node:zlib';

const VERSION = '0.9.2'; // 판을 올릴 때는 견본으로 대조한다(쪽 수가 달라질 수 있다)
const SHOW_CHARS = 20000; // 이보다 길면 파일로 내고 앞부분만 보여 준다

const die = (message, code = 1) => { console.error(message); process.exit(code); };

// ── 여는 도구 ────────────────────────────────────────────────
const CACHE = process.env.PV_HWP_HOME || path.join(homedir(), '.cache', 'pv-hwp');

/** npm 묶음 하나를 CACHE/<칸> 에 한 번만 설치한다. 묶음 폴더를 돌려주고, 못 하면 예외 */
function installPackage(slot, name, version, probe, notice) {
  const home = path.join(CACHE, slot);
  const pkg = path.join(home, 'node_modules', name);
  if (existsSync(path.join(pkg, probe))) return pkg;
  mkdirSync(CACHE, { recursive: true });
  const temp = mkdtempSync(path.join(CACHE, 'install-'));
  try {
    console.error(notice);
    writeFileSync(path.join(temp, 'package.json'), '{"private":true}');
    execFileSync('npm', ['install', '--ignore-scripts', '--no-audit', '--no-fund', '--save-exact', `${name}@${version}`], { cwd: temp, stdio: ['ignore', 'ignore', 'pipe'], timeout: 300000 });
    if (existsSync(path.join(pkg, probe))) { rmSync(temp, { recursive: true, force: true }); return pkg; } // 그 사이 다른 실행이 끝냈다 — 쓰는 중인 폴더를 지우지 않는다
    rmSync(home, { recursive: true, force: true });
    renameSync(temp, home); // 설치가 끝난 뒤에만 제자리에 — 중간에 끊겨도 반쪽이 남지 않는다
  } catch (error) {
    rmSync(temp, { recursive: true, force: true });
    if (!existsSync(path.join(pkg, probe))) throw new Error(String(error.stderr || error.message).trim().slice(-400)); // 있으면 다른 실행이 먼저 끝낸 것
  }
  return pkg;
}

function installCore() {
  try {
    return installPackage(VERSION, '@rhwp/core', VERSION, 'rhwp_bg.wasm', '한글 파일 여는 도구를 설치합니다(처음 한 번, 34MB)…');
  } catch (error) {
    return die(`한글 파일 여는 도구를 설치하지 못했습니다(npm · 인터넷 확인): ${error.message}`, 3);
  }
}

async function openDocument(file) {
  if (!existsSync(file) || !statSync(file).isFile()) die(`파일이 없습니다: ${file}`, 2);
  const bytes = readFileSync(file);
  const pkg = installCore();
  const core = await import(pathToFileURL(path.join(pkg, 'rhwp.js')).href);
  await core.default({ module_or_path: readFileSync(path.join(pkg, 'rhwp_bg.wasm')) });
  try {
    return { core, bytes, doc: new core.HwpDocument(new Uint8Array(bytes)) };
  } catch (error) {
    const raw = String(error);
    if (/암호|비밀번호|password/i.test(raw)) die('암호가 걸린 한글 문서입니다 — 암호를 푼 파일을 받아야 합니다.', 4);
    die(`한글 파일로 열 수 없습니다: ${raw.slice(0, 300)}`, 5);
  }
}

// ── 글 · 표 뽑기 (hwpx 안의 문단 XML) ────────────────────────
function unzip(buf) {
  let end = buf.length - 22;
  while (end >= 0 && buf.readUInt32LE(end) !== 0x06054b50) end--;
  if (end < 0) throw new Error('zip 꼴이 아님');
  const files = new Map();
  let at = buf.readUInt32LE(end + 16);
  for (let left = buf.readUInt16LE(end + 10); left > 0; left--) {
    const method = buf.readUInt16LE(at + 10);
    const size = buf.readUInt32LE(at + 20);
    const nameLength = buf.readUInt16LE(at + 28);
    const local = buf.readUInt32LE(at + 42);
    const name = buf.toString('utf8', at + 46, at + 46 + nameLength);
    const start = local + 30 + buf.readUInt16LE(local + 26) + buf.readUInt16LE(local + 28);
    const raw = buf.subarray(start, start + size);
    files.set(name, () => (method === 8 ? zlib.inflateRawSync(raw, { maxOutputLength: 512 * 1024 * 1024 }) : raw));
    at += 46 + nameLength + buf.readUInt16LE(at + 30) + buf.readUInt16LE(at + 32);
  }
  return files;
}

const ENTITIES = new Map([['amp', '&'], ['lt', '<'], ['gt', '>'], ['quot', '"'], ['apos', "'"]]);
const codePoint = (n, all) => (n > 0 && n <= 0x10ffff ? String.fromCodePoint(n) : all); // 범위 밖이면 적힌 그대로 둔다
const decode = (s) => s.replace(/&(#x[0-9a-fA-F]+|#\d+|\w+);/g, (all, e) =>
  e[0] === '#' ? codePoint(e[1] === 'x' ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10), all) : ENTITIES.get(e) ?? all);

/** XML → {name, attrs, children, text} 나무. 이름의 앞머리(hp:)는 뗀다 */
function parseXml(xml) {
  const root = { name: '#root', attrs: {}, children: [] };
  const stack = [root];
  const token = /<!\[CDATA\[([\s\S]*?)\]\]>|<[!?][^>]*>|<\/([^\s>]+)\s*>|<([^\s/>]+)((?:\s+[^\s=]+\s*=\s*(?:"[^"]*"|'[^']*'))*)\s*(\/?)>|([^<]+)/g;
  for (let m; (m = token.exec(xml));) {
    const top = stack[stack.length - 1];
    if (m[1] !== undefined) top.children.push(m[1]);
    else if (m[2]) { if (stack.length > 1) stack.pop(); }
    else if (m[3]) {
      const attrs = {};
      for (const a of m[4].matchAll(/([^\s=]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g)) attrs[a[1]] = decode(a[2] ?? a[3] ?? '');
      const node = { name: m[3].replace(/^.*:/, ''), attrs, children: [] };
      top.children.push(node);
      if (!m[5]) stack.push(node);
    } else if (m[6] !== undefined) top.children.push(decode(m[6]));
  }
  return root;
}

const kids = (node, name) => node.children.filter((c) => typeof c === 'object' && c.name === name);
const kid = (node, name) => kids(node, name)[0];
const allText = (node) => node.children.map((c) => (typeof c === 'string' ? c : allText(c))).join('');
// 글로 읽을 것이 없는 자리(모양 정보). fieldBegin 안의 글은 메모 · 누름틀 안내라 본문이 아니다 — 메모는 따로 낸다
const SKIP = new Set(['secPr', 'linesegarray', 'fieldBegin', 'fieldEnd', 'sz', 'pos', 'outMargin', 'inMargin', 'shapeComment', 'colPr', 'pageNum', 'renderingInfo', 'lineShape', 'fillBrush', 'shadow', 'caption']);

/** 문단 하나 → 줄 목록. 표는 markdown 표로 사이에 끼운다 */
function readParagraph(p, ctx) {
  const out = [];
  let line = '';
  const flush = () => { if (line.trim()) out.push(line.replace(/[ \t]+$/, '')); line = ''; };
  const block = (lines) => { if (!lines.length) return; flush(); out.push(...lines); };
  const walk = (node) => {
    for (const c of node.children) {
      if (typeof c === 'string') continue; // 글은 t 안에만 있다
      if (SKIP.has(c.name)) continue;
      if (c.name === 't') {
        for (const piece of c.children) {
          if (typeof piece === 'string') line += piece;
          else if (piece.name === 'tab') line += '\t';
          else if (piece.name === 'lineBreak') line += '\n';
          else if (/Space$/.test(piece.name)) line += ' ';
          else if (piece.name === 'hyphen') line += '-';
          else line += allText(piece); // 형광펜 · 변경 추적 같은 표시 안의 글
        }
      } else if (c.name === 'tbl') {
        const caption = kid(c, 'caption');
        block(readTable(c, ctx));
        if (caption) block(readList(caption, ctx));
      } else if (c.name === 'footNote' || c.name === 'endNote') {
        line += ` [${c.name === 'footNote' ? '각주' : '미주'}: ${readList(c, ctx).join(' ')}]`;
      } else if (c.name === 'header' || c.name === 'footer') {
        const text = readList(c, ctx).join(' ').trim();
        const label = c.name === 'header' ? '머리말' : '꼬리말';
        if (text) ctx.margins.add(`${label}: ${text}`);
      } else if (c.name === 'hiddenComment') {
        line += ` [숨은 설명: ${readList(c, ctx).join(' ')}]`;
      } else if (c.name === 'equation') {
        line += ` [수식: ${allText(kid(c, 'script') ?? c).trim()}]`;
      } else if (c.name === 'pic') {
        line += '[그림]';
        const caption = kid(c, 'caption');
        if (caption) block(readList(caption, ctx));
      } else if (c.name === 'dutmal') {
        line += `${allText(kid(c, 'mainText') ?? { children: [] })}(${allText(kid(c, 'subText') ?? { children: [] })})`;
      } else if (c.name === 'compose') {
        line += c.attrs.composeText ?? '';
      } else if (c.name === 'drawText') {
        block(readList(c, ctx)); // 글상자
      } else walk(c);
    }
  };
  walk(p);
  flush();
  return out;
}

/** 문단들이 든 자리(칸 · 글상자 · 각주 …) → 줄 목록 */
function readList(node, ctx) {
  const out = [];
  for (const c of node.children) {
    if (typeof c === 'string') continue;
    if (c.name === 'p') out.push(...readParagraph(c, ctx));
    else if (c.name === 'subList' || c.name === 'drawText') out.push(...readList(c, ctx));
  }
  return out;
}

function readTable(tbl, ctx) {
  const cells = [];
  for (const tr of kids(tbl, 'tr')) for (const tc of kids(tr, 'tc')) {
    const addr = kid(tc, 'cellAddr')?.attrs ?? {};
    const span = kid(tc, 'cellSpan')?.attrs ?? {};
    cells.push({ row: +addr.rowAddr || 0, col: +addr.colAddr || 0, rows: +span.rowSpan || 1, cols: +span.colSpan || 1, lines: readList(tc, { ...ctx, depth: ctx.depth + 1 }) });
  }
  if (!cells.length) return [];
  // 칸 하나짜리 표는 테두리 상자로 쓴 것 — 글만 낸다
  if (cells.length === 1) return cells[0].lines;
  const cellText = (c) => c.lines.join('\n').replace(/\|/g, '¦').split('\n').map((s) => s.trim()).filter(Boolean).join(' / ');
  if (ctx.depth > 0) { // 표 안의 표 — 줄마다 한 덩어리로
    const rows = new Map();
    for (const c of cells) rows.set(c.row, [...(rows.get(c.row) ?? []), cellText(c)]);
    return [...rows.values()].map((r) => `[${r.join(' ; ')}]`);
  }
  // 합친 칸은 왼쪽 위에만 글을 두고 나머지는 비운다. 통째로 비는 줄 · 열(모양용)은 뺀다
  const grid = new Map(cells.map((c) => [`${c.row},${c.col}`, cellText(c)]));
  const rowIds = [...new Set(cells.map((c) => c.row))].sort((a, b) => a - b);
  const colIds = [...new Set(cells.map((c) => c.col))].sort((a, b) => a - b);
  const rows = rowIds.map((r) => `| ${colIds.map((c) => grid.get(`${r},${c}`) ?? '').join(' | ')} |`);
  return ['', rows[0], `|${' --- |'.repeat(colIds.length)}`, ...rows.slice(1), ''];
}

function readBody(doc, bytes) {
  const isZip = bytes.length > 4 && bytes.readUInt32LE(0) === 0x04034b50;
  const files = unzip(isZip ? bytes : Buffer.from(doc.exportHwpx()));
  const names = [...files.keys()].filter((n) => /^Contents\/section\d+\.xml$/.test(n)).sort((a, b) => parseInt(a.match(/\d+/)[0], 10) - parseInt(b.match(/\d+/)[0], 10));
  const ctx = { margins: new Set(), depth: 0 };
  const lines = [];
  let page = 0;
  names.forEach((name, section) => {
    const root = parseXml(files.get(name)().toString('utf8'));
    const sec = kid(root, 'sec') ?? root;
    kids(sec, 'p').forEach((p, para) => {
      let now = page;
      try { now = Number(JSON.parse(doc.getPageOfPosition(section, para)).page) + 1 || page; } catch { /* 쪽을 모르면 앞 쪽에 이어 쓴다 */ }
      const got = readParagraph(p, ctx);
      if (got.length && now > page) { page = now; lines.push('', `── ${page}쪽 ──`); }
      lines.push(...got);
    });
  });
  return { text: lines.join('\n').replace(/\n{3,}/g, '\n\n').trim(), margins: [...ctx.margins] };
}

/** 뽑은 글이 「전체 글」을 다 담았는지 글자 수로 대조한다. 빠진 비율(0~1) */
function missingRatio(full, mine) {
  const count = (s) => { const m = new Map(); for (const ch of s) if (/[\p{L}\p{N}]/u.test(ch)) m.set(ch, (m.get(ch) ?? 0) + 1); return m; };
  const have = count(mine);
  let total = 0;
  let missing = 0;
  for (const [ch, n] of count(full)) { total += n; missing += Math.max(0, n - (have.get(ch) ?? 0)); }
  return total ? missing / total : 0;
}

function readMemos(doc) {
  try {
    return JSON.parse(doc.getMemoList())
      .map((m, i) => ({ page: m.page || 1, para: m.paraIndex || 0, i, author: m.author || '', text: String(m.text || '').trim() }))
      .filter((m) => m.text)
      .sort((a, b) => a.page - b.page || a.para - b.para || a.i - b.i);
  } catch { return []; }
}

async function read(file, outFile) {
  const { doc, bytes } = await openDocument(file);
  const pages = doc.pageCount();
  let full = '';
  try { const raw = doc.getTextFileText(); full = decode((raw.startsWith('"') ? JSON.parse(raw) : raw).replace(/\r\n?/g, '\n')); /* 완성형에 없는 글자는 &#9711; 꼴로 온다 */ } catch { /* 대조만 못 한다 */ }
  let body = { text: '', margins: [] };
  let note = '';
  try { body = readBody(doc, bytes); } catch (error) { note = `표 모양을 못 살렸습니다(${String(error.message || error).slice(0, 120)}) — 아래는 글만 순서대로입니다.`; }
  const missing = missingRatio(full, `${body.text}\n${body.margins.join('\n')}`);
  if (!note && missing > 0.02) note = `표 모양을 살린 글에서 ${(missing * 100).toFixed(1)}%가 빠져, 전체 글을 뒤에 한 번 더 붙였습니다.`;
  const memos = readMemos(doc);
  const parts = [`# ${path.basename(file)} — ${pages}쪽${memos.length ? ` · 메모 ${memos.length}개` : ''}`];
  if (note) parts.push(`(${note})`);
  if (body.margins.length) parts.push(body.margins.join('\n'));
  if (memos.length) parts.push(`## 메모 (인쇄본에는 안 찍힘)\n${memos.map((m) => `- ${m.page}쪽${m.author ? ` · ${m.author}` : ''}: ${m.text.replace(/\n+/g, ' / ')}`).join('\n')}`);
  if (body.text) parts.push(`## 본문\n${body.text}`);
  if (!body.text || missing > 0.02) parts.push(`## 전체 글(순서대로)\n${full.trim()}`);
  if (!body.text && !full.trim() && note) { console.error('이 문서에서 글을 뽑지 못했습니다(파일이 일부 깨졌을 수 있음) — pdf 로 바꿔 눈으로 보세요.'); process.exitCode = 5; return; }
  if (!body.text && !full.trim()) parts.push('(글이 없습니다 — 그림으로만 된 문서일 수 있습니다. pdf 로 바꿔 눈으로 보세요.)');
  const result = `${parts.join('\n\n')}\n`;
  if (outFile) { mkdirSync(path.dirname(path.resolve(outFile)), { recursive: true }); writeFileSync(outFile, result); console.log(`${pages}쪽 · ${result.length}자 → ${outFile}`); return; }
  if (result.length <= SHOW_CHARS) { process.stdout.write(result); return; }
  const whole = path.join(mkdtempSync(path.join(tmpdir(), 'hwp-')), `${path.basename(file, path.extname(file))}.txt`);
  writeFileSync(whole, result);
  process.stdout.write(`${result.slice(0, SHOW_CHARS)}\n\n…(전체 ${result.length}자 중 앞 ${SHOW_CHARS}자만 보였습니다. 전체: ${whole})\n`);
}

// ── PDF ──────────────────────────────────────────────────────
/** 인쇄에 쓸 크롬 후보(앞에서부터 해 본다) */
function findBrowsers() {
  const home = homedir();
  const fixed = [
    process.env.CHROME_PATH,
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    path.join(home, 'Applications/Google Chrome.app/Contents/MacOS/Google Chrome'),
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
    '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    '/Applications/Brave Browser.app/Contents/MacOS/Brave Browser',
    '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable', '/usr/bin/chromium', '/usr/bin/chromium-browser',
  ].filter(Boolean);
  // agent-browser · Playwright 가 받아 둔 크롬
  const search = (dir, names, depth) => {
    let entries = [];
    try { entries = readdirSync(dir, { withFileTypes: true }); } catch { return null; }
    for (const e of entries) if (e.isFile() && names.includes(e.name)) return path.join(dir, e.name);
    if (depth > 0) for (const e of entries.filter((x) => x.isDirectory()).sort((a, b) => b.name.localeCompare(a.name, 'en', { numeric: true }))) {
      const found = search(path.join(dir, e.name), names, depth - 1);
      if (found) return found;
    }
    return null;
  };
  const downloaded = (names) => [path.join(home, '.agent-browser', 'browsers'), path.join(home, '.cache', 'ms-playwright'), path.join(home, 'Library', 'Caches', 'ms-playwright'), process.env.PLAYWRIGHT_BROWSERS_PATH]
    .filter(Boolean).map((dir) => search(dir, names, 6));
  const shell = downloaded(['chrome-headless-shell', 'headless_shell']);
  const full = [...fixed.filter((p) => existsSync(p)), ...downloaded(['chrome', 'Google Chrome for Testing', 'Chromium'])];
  // 클라우드 컨테이너에서는 온전한 크롬이 인쇄를 못 끝내고 멈춘다(2026-12-16 실측) — 리눅스는 가벼운 것부터
  return [...new Set((process.platform === 'linux' ? [...shell, ...full] : [...full, ...shell]).filter(Boolean))];
}

/** 한글 글꼴이 없는 리눅스(클라우드 컨테이너)면 나눔고딕을 받아 이 인쇄에만 쓴다. 기기 설정은 안 건드린다 */
function fontEnv() {
  if (process.platform !== 'linux') return {};
  try { if (execFileSync('fc-list', [':lang=ko'], { encoding: 'utf8' }).trim()) return {}; } catch { /* fc-list 가 없으면 받아 둔다 */ }
  try {
    const fonts = installPackage('nanum-gothic-0.4.0', '@expo-google-fonts/nanum-gothic', '0.4.0', 'package.json', '한글 글꼴(나눔고딕)을 받습니다(처음 한 번, 7MB)…');
    const conf = path.join(CACHE, 'fonts.conf');
    writeFileSync(conf, `<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "fonts.dtd"><fontconfig><include ignore_missing="yes">/etc/fonts/fonts.conf</include><dir>${fonts}</dir></fontconfig>`);
    return { FONTCONFIG_FILE: conf };
  } catch (error) {
    console.error(`한글 글꼴을 받지 못했습니다 — PDF 의 한글이 네모로 나올 수 있습니다: ${error.message}`);
    return {};
  }
}

/** 크롬을 자기 묶음으로 띄우고, 시간이 넘으면 딸린 프로세스까지 같이 끝낸다 */
function runBrowser(browser, args, env, limit) {
  return new Promise((resolve) => {
    const child = spawn(browser, args, { env, stdio: 'ignore', detached: true });
    const stop = () => { try { process.kill(-child.pid, 'SIGKILL'); } catch { /* 이미 끝났다 */ } };
    const timer = setTimeout(stop, limit);
    const finish = () => { clearTimeout(timer); if (child.pid) stop(); resolve(); };
    child.on('error', finish);
    child.on('exit', finish);
  });
}

async function toPdf(file, outFile) {
  const { doc } = await openDocument(file);
  const browsers = findBrowsers();
  if (!browsers.length) die('PDF 로 바꾸려면 크롬이 필요합니다(이 기기에서 못 찾음). 글은 read 로 읽을 수 있습니다.', 6);
  const pages = doc.pageCount();
  const work = mkdtempSync(path.join(tmpdir(), 'hwp-pdf-'));
  try {
    const sizes = new Map();
    let body = '';
    for (let i = 0; i < pages; i++) {
      const info = JSON.parse(doc.getPageInfo(i));
      const key = `${info.width}x${info.height}`;
      if (!sizes.has(key)) sizes.set(key, { id: `s${sizes.size}`, width: info.width, height: info.height });
      // 쪽은 그림 파일로만 건다 — 문서에서 나온 글자가 HTML 로 해석되지 않는다
      writeFileSync(path.join(work, `p${i}.svg`), doc.renderPageSvg(i));
      body += `<div class="${sizes.get(key).id}"><img src="p${i}.svg"></div>`;
    }
    const css = [...sizes.values()].map((s) => `@page ${s.id}{size:${s.width}px ${s.height}px;margin:0}.${s.id}{page:${s.id};width:${s.width}px;height:${s.height - 0.5}px}`).join('');
    writeFileSync(path.join(work, 'all.html'), `<!doctype html><meta charset="utf-8"><style>${css}body{margin:0}div{overflow:hidden;break-after:page}div:last-child{break-after:auto}img{display:block;width:100%}</style>${body}`);
    const pdf = path.join(work, 'out.pdf');
    const env = { ...process.env, ...fontEnv() };
    const made = () => existsSync(pdf) && statSync(pdf).size >= 1000;
    for (const [n, browser] of browsers.slice(0, 2).entries()) {
      const args = ['--headless=new', `--user-data-dir=${path.join(work, `profile${n}`)}`, '--no-first-run', '--disable-gpu', '--no-pdf-header-footer', `--print-to-pdf=${pdf}`];
      if (process.platform === 'linux') args.push('--no-sandbox', '--disable-dev-shm-usage');
      await runBrowser(browser, [...args, pathToFileURL(path.join(work, 'all.html')).href], env, 20000 + pages * 500);
      if (made()) break; // 결과 파일로 판정하고, 없으면 다음 후보
    }
    if (!made()) throw new Error('크롬이 PDF 를 만들지 못했습니다.'); // die 는 바로 끝나 임시 폴더를 못 지운다
    mkdirSync(path.dirname(path.resolve(outFile)), { recursive: true });
    writeFileSync(outFile, readFileSync(pdf));
    console.log(`${pages}쪽 → ${outFile}`);
  } catch (error) {
    console.error(String(error.message || error).slice(0, 400));
    process.exitCode = 7;
  } finally {
    rmSync(work, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }
}

// ── 명령 ─────────────────────────────────────────────────────
const [command, file, ...rest] = process.argv.slice(2);
const USAGE = '쓰는 법:\n  node hwp.mjs read <한글 파일> [--out 낼파일.txt]\n  node hwp.mjs pdf <한글 파일> <낼파일.pdf>';
const isHwp = (p) => /\.(hwp|hwpx)$/i.test(p); // 낼 파일 자리에 한글 파일을 주면 원본이 덮인다
if (command === 'read' && file && (!rest.length || (rest[0] === '--out' && rest[1] && !isHwp(rest[1])))) await read(file, rest[1]);
else if (command === 'pdf' && file && /\.pdf$/i.test(rest[0] ?? '')) await toPdf(file, rest[0]);
else die(USAGE, 2);
