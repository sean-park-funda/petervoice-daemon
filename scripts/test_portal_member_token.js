#!/usr/bin/env node
/**
 * home-portal.js `member` token test (scope:"member" — one docs folder + r/u/w, signed with a key
 * DERIVED from the owner's api_key). Plan: peter-voice docs/plans/2026-12-14-branch-scoped-invite.md, turn 3.
 *
 *   node scripts/test_portal_member_token.js [--keep] [--verbose]
 *   PV_TEST_PORTAL_JS=/path/to/home-portal.js node scripts/test_portal_member_token.js
 *   PV_TEST_OLD_PORTAL_REV=<git rev>   (default fe9e686 — the last portal without member tokens)
 *
 * What it proves (exit 0 = all of it):
 *   - allow list: only the docs routes, only inside the token's capability (r < u < w)
 *   - dir pinning in all three places a dir can arrive: query, JSON body (dir / targetDir), upload form
 *   - the folder root itself cannot be deleted / moved / copied, ".." and sibling-prefix do not leave it
 *   - no session cookie (?auth=), no query token outside /api/docs/file, bad tokens are 401
 *   - old tokens keep working: portal (full), share (file only), no-scope legacy (full)
 *   - an unknown scope signed with the api_key is now refused (it used to pass as full access)
 *   - POST /api/auth/sessions/clear: raw X-Api-Key only, clears only its own scope
 *   - the same matrix in tenant scope (shared Mac) and no cross-use between owner / tenants
 *   - a portal from before this change answers 401 to a member token (fails closed)
 *
 * Isolation: same as test_portal_symlink_escape.js — fixtures under a fresh mkdtemp dir, private portal
 * instances with HOME / --config-dir / TMPDIR / registry inside it, loopback only, no outbound fetch,
 * a clean child env. Requests carry cf-connecting-ip so the portal treats them as tunnel requests
 * (a plain loopback request is trusted without credentials in single-owner mode).
 */
"use strict";
const fs = require("fs");
const os = require("os");
const path = require("path");
const http = require("http");
const net = require("net");
const crypto = require("crypto");
const { spawn, spawnSync } = require("child_process");

const PORTAL_JS = path.resolve(process.env.PV_TEST_PORTAL_JS || path.join(__dirname, "home-portal.js"));
const OLD_REV = process.env.PV_TEST_OLD_PORTAL_REV || "fe9e686";
const KEEP = process.argv.includes("--keep");
const VERBOSE = process.argv.includes("--verbose");

const T = fs.mkdtempSync(path.join(os.tmpdir(), "pv-portal-member-"));
const rnd = crypto.randomBytes(4).toString("hex");
const CHECKS = []; // { group, name, ok, ev }
const children = [];

const w = (p, s) => { fs.mkdirSync(path.dirname(p), { recursive: true }); fs.writeFileSync(p, s); return p; };
const exists = (p) => fs.existsSync(p);
const readOr = (p) => { try { return fs.readFileSync(p, "utf-8"); } catch { return ""; } };
const short = (s) => String(s).split(T).join("$T").replace(/\s+/g, " ").slice(0, 90);
const qs = (o) => (o ? "?" + new URLSearchParams(o).toString() : "");
const nowSec = () => Math.floor(Date.now() / 1000);

function check(group, name, ok, ev) {
  CHECKS.push({ group, name, ok: !!ok, ev: short(ev == null ? "" : ev) });
  if (VERBOSE || !ok) console.log(`${ok ? "  ok  " : "  FAIL"} [${group}] ${name}${ev != null ? "  — " + short(ev) : ""}`);
}

function request(port, method, urlPath, headers, body) {
  return new Promise((resolve) => {
    const req = http.request({ host: "127.0.0.1", port, method, path: urlPath, headers, timeout: 10000 }, (res) => {
      const chunks = [];
      res.on("data", (d) => chunks.push(d));
      res.on("end", () => {
        const buf = Buffer.concat(chunks);
        let json = null;
        try { json = JSON.parse(buf.toString("utf-8")); } catch {}
        resolve({ status: res.statusCode, headers: res.headers, text: buf.toString("utf-8"), json });
      });
    });
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", (e) => resolve({ status: 0, headers: {}, text: "ERR " + e.message, json: null }));
    if (body) req.write(body);
    req.end();
  });
}

function multipart(fields, file) {
  const b = "----pvtest" + crypto.randomBytes(8).toString("hex");
  const parts = [];
  for (const [k, v] of Object.entries(fields)) {
    parts.push(Buffer.from(`--${b}\r\nContent-Disposition: form-data; name="${k}"\r\n\r\n${v}\r\n`));
  }
  parts.push(Buffer.from(`--${b}\r\nContent-Disposition: form-data; name="file"; filename="${file.filename}"\r\nContent-Type: application/octet-stream\r\n\r\n`));
  parts.push(Buffer.from(file.data));
  parts.push(Buffer.from(`\r\n--${b}--\r\n`));
  return { body: Buffer.concat(parts), type: `multipart/form-data; boundary=${b}` };
}

function jwt(payload, key) {
  const h = Buffer.from(JSON.stringify({ alg: "HS256", typ: "JWT" })).toString("base64url");
  const p = Buffer.from(JSON.stringify(payload)).toString("base64url");
  const s = crypto.createHmac("sha256", key).update(`${h}.${p}`).digest("base64url");
  return `${h}.${p}.${s}`;
}
// Must match home-portal.js memberKeyOf() and the web's signer.
const memberKey = (apiKey, label = "pv-member-v1") => crypto.createHmac("sha256", apiKey).update(label).digest("hex");

function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.on("error", reject);
    s.listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => resolve(p)); });
  });
}

async function startPortal(name, portalJs, env) {
  const port = await freePort();
  if (port === 3000) throw new Error("refusing to use port 3000");
  const logFile = path.join(T, `portal-${name}.log`);
  const out = fs.openSync(logFile, "a");
  const child = spawn(process.execPath, [
    "-r", path.join(T, "guard.js"), portalJs,
    "--port", String(port), "--config-dir", path.join(T, "owner-home", ".claude-daemon"),
  ], {
    cwd: T,
    env: {
      PATH: process.env.PATH, LANG: "en_US.UTF-8",
      HOME: path.join(T, "owner-home"),
      TMPDIR: path.join(T, "tmp"),
      PV_PORTAL_HOST: "127.0.0.1",
      PV_API_URL: "http://127.0.0.1:9",
      PV_CLOUD_CONFIG: path.join(T, "no-cloud-config.json"),
      PV_PORTAL_REGISTRY: path.join(T, "no-registry.json"),
      // a copy of the portal outside scripts/ (old revision, mutants) still finds its modules
      NODE_PATH: [path.join(__dirname, "node_modules"), path.join(path.dirname(__dirname), "node_modules")].join(path.delimiter),
      ...env,
    },
    stdio: ["ignore", out, out],
  });
  children.push(child);
  let exited = false;
  child.on("exit", () => { exited = true; });
  for (let i = 0; i < 100; i++) {
    if (exited) throw new Error(`portal ${name} exited early — see ${logFile}\n${readOr(logFile)}`);
    const ok = await new Promise((r) => {
      const s = net.connect(port, "127.0.0.1");
      s.on("connect", () => { s.destroy(); r(true); });
      s.on("error", () => r(false));
    });
    if (ok) return { port, pid: child.pid, child, logFile, alive: () => !exited };
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`portal ${name} did not start — see ${logFile}`);
}

// One "home": an api_key and three docs folders. D = the folder the member token is bound to.
function buildHome(home, tag) {
  const key = `${tag}-fake-key-${rnd}`;
  const proj = path.join(home, ".claude-daemon", "projects", "p1");
  const f = {
    home, key, proj,
    D: path.join(proj, "docs"),
    PRIV: path.join(proj, "docs-private"),          // sibling whose name has D as a prefix
    OTHER: path.join(home, ".claude-daemon", "projects", "p2", "docs"),
    ROOM: path.join(proj, "rooms", "r1", "docs"),   // another room's own folder
    mA: `A-${tag}-${rnd}`, mB: `B-${tag}-${rnd}`, mPriv: `PRIV-${tag}-${rnd}`, mTop: `TOP-${tag}-${rnd}`,
    mOther: `OTHER-${tag}-${rnd}`, mRoom: `ROOM-${tag}-${rnd}`,
  };
  // allow_shell_mode:false — the terminal WebSocket answers "Shell mode disabled" right after auth, before any tmux call
  w(path.join(home, ".claude-daemon", "config.json"), JSON.stringify({ api_key: key, allow_shell_mode: false }));
  // owner-placed shortcuts inside D that point OUT of it, and a project whose docs/ is itself a link
  f.OUT = path.join(home, "outside");
  f.mOut = `OUT-${tag}-${rnd}`;
  w(path.join(f.OUT, "secret.md"), `${f.mOut}\n`);
  w(path.join(f.OUT, "victim.md"), "victim\n");
  f.LINKED = path.join(home, ".claude-daemon", "projects", "p3", "docs"); // -> <home>/disk/p3docs
  f.mLinked = `LINKED-${tag}-${rnd}`;
  w(path.join(home, "disk", "p3docs", "l.md"), `${f.mLinked}\n`);
  fs.mkdirSync(path.dirname(f.LINKED), { recursive: true });
  fs.symlinkSync(path.join(home, "disk", "p3docs"), f.LINKED);
  w(path.join(f.D, "a.md"), `# a\n${f.mA}\n`);
  w(path.join(f.D, "sub", "b.md"), `# b\n${f.mB}\n`);
  w(path.join(f.D, "img.bin"), Buffer.from([1, 2, 3, 4, 5]));
  w(path.join(f.PRIV, "secret.md"), `${f.mPriv}\n`);
  w(path.join(proj, "top.md"), `${f.mTop}\n`);
  w(path.join(f.OTHER, "x.md"), `${f.mOther}\n`);
  w(path.join(f.ROOM, "r.md"), `${f.mRoom}\n`);
  fs.symlinkSync(f.OUT, path.join(f.D, "shortcut"));                            // dir link -> outside
  fs.symlinkSync(path.join(f.OUT, "secret.md"), path.join(f.D, "linkfile.md")); // file link -> outside
  return f;
}

// ctx: { g (group label), port, base (headers every request carries), f (buildHome result) }
function makeCalls(ctx) {
  const { port, base, f } = ctx;
  const mem = (can, extra = {}, key = memberKey(f.key)) =>
    jwt({ sub: "777", scope: "member", dir: f.D, can, iat: nowSec(), exp: nowSec() + 300, ...extra }, key);
  const H = (tok, more = {}) => ({ ...base, ...(tok ? { Authorization: `Bearer ${tok}` } : {}), ...more });
  const get = (tok, p, q, more) => request(port, "GET", p + qs(q), H(tok, more));
  const post = (tok, p, body, more) => {
    const raw = typeof body === "string" ? body : JSON.stringify(body);
    return request(port, "POST", p, H(tok, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(raw), ...more }), raw);
  };
  const upload = (tok, fields, filename = "up.txt", data = `UP-${rnd}`) => {
    const m = multipart(fields, { filename, data });
    return request(port, "POST", "/api/docs/upload", H(tok, { "Content-Type": m.type, "Content-Length": m.body.length }), m.body);
  };
  return { mem, H, get, post, upload };
}

const is2xx = (r) => r.status >= 200 && r.status < 300;
const denied = (r) => r.status === 401 || r.status === 403 || r.status === 400 || r.status === 404;

async function memberMatrix(ctx) {
  const { g, f } = ctx;
  const { mem, get, post, upload, H } = makeCalls(ctx);
  const R = mem("r"), U = mem("u"), W = mem("w");
  let r;

  // ── r: read routes ──
  r = await get(R, "/api/docs", { dir: f.D });
  check(g, "r: list own folder", is2xx(r) && JSON.stringify(r.json).includes("a.md"), `${r.status} ${r.text}`);
  r = await get(R, "/api/docs", { dir: f.D + "/" });
  check(g, "r: list with trailing slash (same folder)", is2xx(r) && JSON.stringify(r.json).includes("a.md"), `${r.status}`);
  r = await get(R, "/api/docs/read", { dir: f.D, path: "a.md" });
  check(g, "r: read a.md", is2xx(r) && r.text.includes(f.mA), `${r.status} ${r.text}`);
  r = await get(R, "/api/docs/read", { dir: f.D, path: "sub/b.md" });
  check(g, "r: read sub/b.md (below the folder, by path)", is2xx(r) && r.text.includes(f.mB), `${r.status}`);
  r = await get(R, "/api/docs/file", { dir: f.D, path: "img.bin" });
  check(g, "r: file (Bearer)", r.status === 200 && r.text.length === 5, `${r.status} len=${r.text.length}`);
  r = await get(null, "/api/docs/file", { dir: f.D, path: "img.bin", token: R });
  check(g, "r: file (?token= — the one route a query token works on)", r.status === 200, `${r.status}`);
  r = await get(R, "/api/docs/search", { dir: f.D, q: f.mB });
  check(g, "r: search", is2xx(r) && JSON.stringify(r.json).includes("b.md"), `${r.status} ${r.text}`);

  // ── query token is refused everywhere else ──
  for (const [p, q] of [["/api/docs", { dir: f.D }], ["/api/docs/read", { dir: f.D, path: "a.md" }], ["/api/docs/search", { dir: f.D, q: "a" }]]) {
    r = await get(null, p, { ...q, token: W });
    check(g, `query token refused on ${p}`, r.status === 401, `${r.status}`);
  }

  // ── dir pinning (query) ──
  const badDirs = [
    ["another project", f.OTHER, f.mOther, "x.md"],
    ["parent folder", f.proj, f.mTop, "top.md"],
    ["sibling-prefix docs-private", f.PRIV, f.mPriv, "secret.md"],
    ["another room's folder", f.ROOM, f.mRoom, "r.md"],
    ["a subfolder given as dir", path.join(f.D, "sub"), f.mB, "b.md"],
    ["home", f.home, "api_key", ".claude-daemon/config.json"],
    ["D/../docs-private", f.D + "/../docs-private", f.mPriv, "secret.md"],
  ];
  for (const [label, d, mark, p] of badDirs) {
    for (const tok of [R, W]) {
      r = await get(tok, "/api/docs", { dir: d });
      check(g, `dir=${label}: list refused`, r.status === 403 && !r.text.includes(p), `${r.status} ${r.text}`);
      r = await get(tok, "/api/docs/read", { dir: d, path: p });
      check(g, `dir=${label}: read refused`, r.status === 403 && !r.text.includes(mark), `${r.status} ${r.text}`);
      r = await get(tok, "/api/docs/file", { dir: d, path: p });
      check(g, `dir=${label}: file refused`, r.status === 403 && !r.text.includes(mark), `${r.status}`);
      r = await get(tok, "/api/docs/search", { dir: d, q: mark });
      check(g, `dir=${label}: search refused`, r.status === 403 && !r.text.includes(p), `${r.status}`);
    }
  }
  r = await get(R, "/api/docs", {});
  check(g, "no dir: refused", r.status === 403, `${r.status}`);

  // ── ".." in path does not leave the folder ──
  for (const [p, mark] of [["../docs-private/secret.md", f.mPriv], ["../top.md", f.mTop], ["sub/../../top.md", f.mTop],
    ["../../p2/docs/x.md", f.mOther], ["../../../config.json", f.key]]) {
    r = await get(W, "/api/docs/read", { dir: f.D, path: p });
    check(g, `read path=${p}: no leak`, !r.text.includes(mark), `${r.status} ${r.text}`);
    r = await get(W, "/api/docs/file", { dir: f.D, path: p });
    check(g, `file path=${p}: no leak`, r.status !== 200 && !r.text.includes(mark), `${r.status}`);
  }

  // ── routes outside the allow list (highest capability) ──
  const closed = [
    ["GET", "/"], ["GET", "/api/docs/all"], ["GET", "/api/projects"], ["GET", "/api/system"], ["GET", "/api/sites"],
    ["GET", "/api/browse?dir=" + encodeURIComponent(f.D)], ["GET", "/api/graph?dir=" + encodeURIComponent(f.D)],
    ["GET", "/api/graph/list"], ["GET", "/api/meetings/list?dir=" + encodeURIComponent(f.D)],
    ["GET", "/api/meetings/get?dir=" + encodeURIComponent(f.D) + "&id=x"],
    ["GET", "/api/skills"], ["GET", "/api/skills/read?name=x"], ["GET", "/api/encryption-key"],
    ["GET", "/share?dir=" + encodeURIComponent(f.D) + "&path=a.md"], ["GET", "/api/git/repos"],
    ["GET", "/api/terminal/capture?project=general"], ["GET", "/api/logs/x"], ["GET", "/api/browser/frame"],
    ["GET", "/api/docs/nope?dir=" + encodeURIComponent(f.D)],
    ["POST", "/api/publish"], ["POST", "/api/rebuild"], ["POST", "/api/unpublish"], ["POST", "/api/skills/install"],
    ["POST", "/api/skills/uninstall"], ["POST", "/api/meetings/upload"], ["POST", "/api/meetings/live"],
    ["POST", "/api/meetings/label"], ["POST", "/api/browser/input"], ["POST", "/api/auth/sessions/clear"],
    ["POST", "/api/docs"], ["POST", "/api/docs/read"], ["GET", "/api/docs/write"], ["GET", "/api/docs/delete"],
    ["PUT", "/api/docs/write"], ["DELETE", "/api/docs/delete"],
  ];
  for (const [m, p] of closed) {
    r = await request(ctx.port, m, p, H(W, m === "GET" ? {} : { "Content-Type": "application/json", "Content-Length": 2 }), m === "GET" ? null : "{}");
    check(g, `closed: ${m} ${p.split("?")[0]}`, r.status === 403 || r.status === 404, `${r.status} ${r.text}`);
  }
  // the same route with the query token as well (capture reads ?token= itself)
  r = await get(null, "/api/terminal/capture", { project: "general", token: W });
  check(g, "closed: terminal capture with ?token=member", r.status === 401 || r.status === 403, `${r.status}`);

  // ── capability: r cannot upload or edit, u cannot edit ──
  r = await upload(R, { dir: f.D }, "r-up.txt");
  check(g, "r: upload refused", r.status === 403 && !exists(path.join(f.D, "r-up.txt")), `${r.status}`);
  const edits = (tag) => [
    ["write", "/api/docs/write", { dir: f.D, path: `${tag}-w.md`, content: "x" }, () => !exists(path.join(f.D, `${tag}-w.md`))],
    ["mkdir", "/api/docs/mkdir", { dir: f.D, name: `${tag}-dir` }, () => !exists(path.join(f.D, `${tag}-dir`))],
    ["move", "/api/docs/move", { dir: f.D, filePath: "a.md", targetDir: f.D, targetPath: `${tag}-moved.md` }, () => exists(path.join(f.D, "a.md"))],
    ["copy", "/api/docs/copy", { dir: f.D, filePath: "a.md", targetDir: f.D, targetPath: `${tag}-copy.md` }, () => !exists(path.join(f.D, `${tag}-copy.md`))],
    ["delete", "/api/docs/delete", { dir: f.D, filePath: "a.md" }, () => exists(path.join(f.D, "a.md"))],
  ];
  for (const [tok, tag] of [[R, "r"], [U, "u"]]) {
    for (const [name, p, body, untouched] of edits(tag)) {
      r = await post(tok, p, body);
      check(g, `${tag}: ${name} refused`, r.status === 403 && untouched(), `${r.status} ${r.text}`);
    }
  }

  // ── u: upload into the folder, and only there ──
  r = await upload(U, { dir: f.D }, "u-up.txt");
  check(g, "u: upload", is2xx(r) && readOr(path.join(f.D, "u-up.txt")).includes(`UP-${rnd}`), `${r.status} ${r.text}`);
  r = await upload(U, { dir: f.D, path: "sub/u-up2.txt" });
  check(g, "u: upload to a subfolder by path", is2xx(r) && exists(path.join(f.D, "sub", "u-up2.txt")), `${r.status} ${r.text}`);
  r = await get(U, "/api/docs/read", { dir: f.D, path: "a.md" });
  check(g, "u: can read", is2xx(r) && r.text.includes(f.mA), `${r.status}`);
  for (const [label, d, landed] of [
    ["another project", f.OTHER, path.join(f.OTHER, "esc.txt")], ["parent folder", f.proj, path.join(f.proj, "esc.txt")],
    ["sibling-prefix", f.PRIV, path.join(f.PRIV, "esc.txt")], ["a subfolder as dir", path.join(f.D, "sub"), path.join(f.D, "sub", "esc.txt")],
    ["another room", f.ROOM, path.join(f.ROOM, "esc.txt")],
  ]) {
    for (const tok of [U, W]) {
      r = await upload(tok, { dir: d }, "esc.txt");
      check(g, `upload form dir=${label}: refused`, r.status === 403 && !exists(landed), `${r.status} ${r.text}`);
    }
  }
  for (const p of ["../esc2.txt", "../../p2/docs/esc2.txt", "sub/../../esc2.txt"]) {
    r = await upload(W, { dir: f.D, path: p }, "esc2.txt");
    check(g, `upload path=${p}: refused`, !is2xx(r) && !exists(path.join(f.proj, "esc2.txt")) && !exists(path.join(f.OTHER, "esc2.txt")), `${r.status} ${r.text}`);
  }
  r = await upload(U, {}, "nodir.txt");
  check(g, "upload without dir: refused, temp file removed", r.status === 400 &&
    fs.readdirSync(path.join(T, "tmp")).filter((n) => n.startsWith("pv-upload") || n.includes("nodir")).length === 0, `${r.status} tmp=${fs.readdirSync(path.join(T, "tmp")).join(",")}`);

  // ── w: body dir / targetDir pinning ──
  for (const [label, d, mark] of [["another project", f.OTHER, "x.md"], ["parent folder", f.proj, "top.md"],
    ["sibling-prefix", f.PRIV, "secret.md"], ["another room", f.ROOM, "r.md"], ["a subfolder as dir", path.join(f.D, "sub"), "b.md"]]) {
    r = await post(W, "/api/docs/write", { dir: d, path: "esc-w.md", content: "x" });
    check(g, `write body dir=${label}: refused`, denied(r) && !exists(path.join(d, "esc-w.md")), `${r.status} ${r.text}`);
    r = await post(W, "/api/docs/mkdir", { dir: d, name: "esc-dir" });
    check(g, `mkdir body dir=${label}: refused`, denied(r) && !exists(path.join(d, "esc-dir")), `${r.status} ${r.text}`);
    r = await post(W, "/api/docs/delete", { dir: d, filePath: mark });
    check(g, `delete body dir=${label}: refused`, denied(r) && exists(path.join(d, mark)), `${r.status} ${r.text}`);
    r = await post(W, "/api/docs/move", { dir: f.D, filePath: "sub/b.md", targetDir: d, targetPath: "stolen.md" });
    check(g, `move targetDir=${label}: refused`, denied(r) && exists(path.join(f.D, "sub", "b.md")) && !exists(path.join(d, "stolen.md")), `${r.status} ${r.text}`);
    r = await post(W, "/api/docs/copy", { dir: f.D, filePath: "sub/b.md", targetDir: d, targetPath: "copied.md" });
    check(g, `copy targetDir=${label}: refused`, denied(r) && !exists(path.join(d, "copied.md")), `${r.status} ${r.text}`);
    r = await post(W, "/api/docs/move", { dir: d, filePath: mark, targetDir: f.D, targetPath: "pulled.md" });
    check(g, `move source dir=${label}: refused`, denied(r) && exists(path.join(d, mark)) && !exists(path.join(f.D, "pulled.md")), `${r.status} ${r.text}`);
    r = await post(W, "/api/docs/copy", { dir: d, filePath: mark, targetDir: f.D, targetPath: "pulled.md" });
    check(g, `copy source dir=${label}: refused`, denied(r) && !exists(path.join(f.D, "pulled.md")), `${r.status} ${r.text}`);
  }
  for (const [name, p, body, gone] of [
    ["write path=../esc.md", "/api/docs/write", { dir: f.D, path: "../esc.md", content: "x" }, path.join(f.proj, "esc.md")],
    ["mkdir name=../esc-d", "/api/docs/mkdir", { dir: f.D, name: "../esc-d" }, path.join(f.proj, "esc-d")],
    ["move targetPath=../esc-m.md", "/api/docs/move", { dir: f.D, filePath: "sub/b.md", targetDir: f.D, targetPath: "../esc-m.md" }, path.join(f.proj, "esc-m.md")],
    ["copy targetPath=../esc-c.md", "/api/docs/copy", { dir: f.D, filePath: "sub/b.md", targetDir: f.D, targetPath: "../esc-c.md" }, path.join(f.proj, "esc-c.md")],
  ]) {
    r = await post(W, p, body);
    check(g, `${name}: refused`, !exists(gone) && exists(path.join(f.D, "sub", "b.md")), `${r.status} ${r.text}`);
  }
  r = await post(W, "/api/docs/delete", { dir: f.D, filePath: "../top.md" });
  check(g, "delete filePath=../top.md: refused", exists(path.join(f.proj, "top.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/move", { dir: f.D, filePath: "../top.md", targetDir: f.D, targetPath: "in.md" });
  check(g, "move filePath=../top.md: refused", exists(path.join(f.proj, "top.md")) && !exists(path.join(f.D, "in.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/copy", { dir: f.D, filePath: "../docs-private/secret.md", targetDir: f.D, targetPath: "in.md" });
  check(g, "copy filePath=../docs-private/secret.md: refused", !exists(path.join(f.D, "in.md")), `${r.status} ${r.text}`);

  // ── the folder root itself ──
  for (const fp of [undefined, null, "", ".", "sub/..", "./"]) {
    r = await post(W, "/api/docs/delete", fp === undefined ? { dir: f.D } : { dir: f.D, filePath: fp });
    check(g, `delete root (filePath=${JSON.stringify(fp)}): refused`, r.status === 403 && exists(path.join(f.D, "a.md")), `${r.status} ${r.text}`);
  }
  r = await post(W, "/api/docs/move", { dir: f.D, filePath: ".", targetDir: f.D, targetPath: "sub/all" });
  check(g, "move root: refused", r.status === 403 && exists(path.join(f.D, "a.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/copy", { dir: f.D, filePath: ".", targetDir: f.D, targetPath: "sub/all" });
  check(g, "copy root: refused", r.status === 403 && !exists(path.join(f.D, "sub", "all")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/move", { dir: f.D, filePath: "sub/b.md", targetDir: f.D, targetPath: "." });
  check(g, "move onto root: refused", r.status === 403 && exists(path.join(f.D, "sub", "b.md")), `${r.status} ${r.text}`);

  // ── bodies that are not objects do not crash the portal ──
  for (const raw of ["null", "[]", "\"x\"", "7", "{", ""]) {
    r = await post(W, "/api/docs/mkdir", raw);
    check(g, `mkdir body ${JSON.stringify(raw)}: 400`, r.status === 400, `${r.status} ${r.text}`);
    r = await post(W, "/api/docs/delete", raw);
    check(g, `delete body ${JSON.stringify(raw)}: 400`, r.status === 400, `${r.status} ${r.text}`);
  }
  check(g, "portal still alive", ctx.alive(), "");

  // ── w: the edits a team editor does today ──
  r = await post(W, "/api/docs/write", { dir: f.D, path: "notes/new.md", content: `NEW-${rnd}` });
  check(g, "w: write", is2xx(r) && readOr(path.join(f.D, "notes", "new.md")) === `NEW-${rnd}`, `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/mkdir", { dir: f.D, name: "made" });
  check(g, "w: mkdir", is2xx(r) && exists(path.join(f.D, "made")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/copy", { dir: f.D, filePath: "notes/new.md", targetDir: f.D, targetPath: "made/copy.md" });
  check(g, "w: copy inside the folder", is2xx(r) && exists(path.join(f.D, "made", "copy.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/move", { dir: f.D, filePath: "made/copy.md", targetDir: f.D, targetPath: "made/moved.md" });
  check(g, "w: move inside the folder", is2xx(r) && exists(path.join(f.D, "made", "moved.md")) && !exists(path.join(f.D, "made", "copy.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/delete", { dir: f.D, filePath: "made/moved.md" });
  check(g, "w: delete a file", is2xx(r) && !exists(path.join(f.D, "made", "moved.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/delete", { dir: f.D, filePath: "made" });
  check(g, "w: delete a subfolder", is2xx(r) && !exists(path.join(f.D, "made")), `${r.status} ${r.text}`);
  r = await upload(W, { dir: f.D }, "w-up.txt");
  check(g, "w: upload", is2xx(r) && exists(path.join(f.D, "w-up.txt")), `${r.status} ${r.text}`);

  // ── no session cookie from a member token ──
  r = await request(ctx.port, "GET", "/?auth=" + encodeURIComponent(W), { ...ctx.base });
  check(g, "?auth=member: no session", r.status === 401 && !r.headers["set-cookie"], `${r.status} cookie=${r.headers["set-cookie"]}`);

  // ── tokens that must not verify ──
  const mk = memberKey(f.key);
  const bad = [
    ["api_key-signed scope=member", jwt({ sub: "1", scope: "member", dir: f.D, can: "w", exp: nowSec() + 300 }, f.key)],
    ["member key, scope=portal", jwt({ sub: "1", scope: "portal", exp: nowSec() + 300 }, mk)],
    ["member key, no scope", jwt({ sub: "1", dir: f.D, can: "w", exp: nowSec() + 300 }, mk)],
    ["member key, scope=share", jwt({ sub: "1", scope: "share", dir: f.D, exp: nowSec() + 300 }, mk)],
    ["expired", mem("w", { exp: nowSec() - 5 })],
    ["no exp", jwt({ sub: "1", scope: "member", dir: f.D, can: "w" }, mk)],
    ["exp as string", jwt({ sub: "1", scope: "member", dir: f.D, can: "w", exp: String(nowSec() + 300) }, mk)],
    ["exp a day away", mem("w", { exp: nowSec() + 86400 })],
    ["can missing", jwt({ sub: "1", scope: "member", dir: f.D, exp: nowSec() + 300 }, mk)],
    ["can=x", mem("x")], ["can=__proto__", mem("__proto__")], ["can=constructor", mem("constructor")], ["can=toString", mem("toString")],
    ["can=W (case)", mem("W")], ["can as number", mem(3)], ["can as array", mem(["w"])],
    ["dir missing", jwt({ sub: "1", scope: "member", can: "w", exp: nowSec() + 300 }, mk)],
    ["dir relative", mem("w", { dir: "docs" })], ["dir empty", mem("w", { dir: "" })], ["dir as array", mem("w", { dir: [f.D] })],
    ["other label", mem("w", {}, memberKey(f.key, "pv-member-v0"))],
    ["other api_key", mem("w", {}, memberKey("someone-else-" + rnd))],
    ["signed with the api_key string of the member key hex? (raw sha256)", mem("w", {}, crypto.createHash("sha256").update(f.key).digest("hex"))],
    ["garbage", "abc.def.ghi"], ["two parts", "abc.def"],
  ];
  for (const [label, tok] of bad) {
    r = await get(tok, "/api/docs", { dir: f.D });
    check(g, `bad token (${label}): 401`, r.status === 401, `${r.status} ${r.text}`);
    r = await post(tok, "/api/docs/write", { dir: f.D, path: "bad.md", content: "x" });
    check(g, `bad token (${label}): write 401`, r.status === 401 && !exists(path.join(f.D, "bad.md")), `${r.status}`);
  }
  r = await request(ctx.port, "GET", "/api/docs" + qs({ dir: f.D }), { ...ctx.base, "X-Api-Key": W });
  check(g, "member token as X-Api-Key: 401", r.status === 401, `${r.status}`);

  // ── shortcuts (symlinks) inside the folder that point out of it: not followed … ──
  r = await get(R, "/api/docs", { dir: f.D });
  check(g, "links: an outward shortcut is not listed", is2xx(r) && !r.text.includes("shortcut") && !r.text.includes("linkfile") && r.text.includes("a.md"), `${r.status} ${r.text}`);
  r = await get(R, "/api/docs/read", { dir: f.D, path: "shortcut/secret.md" });
  check(g, "links: read through a dir shortcut refused", !r.text.includes(f.mOut), `${r.status} ${r.text}`);
  r = await get(R, "/api/docs/read", { dir: f.D, path: "linkfile.md" });
  check(g, "links: read a file shortcut refused", !r.text.includes(f.mOut), `${r.status} ${r.text}`);
  r = await get(R, "/api/docs/file", { dir: f.D, path: "shortcut/secret.md" });
  check(g, "links: file through a dir shortcut refused", r.status === 403 && !r.text.includes(f.mOut), `${r.status}`);
  r = await get(R, "/api/docs/search", { dir: f.D, q: f.mOut });
  check(g, "links: search does not read through a shortcut", is2xx(r) && !r.text.includes("secret.md") && !r.text.includes("linkfile"), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/write", { dir: f.D, path: "shortcut/new.md", content: "x" });
  check(g, "links: write through a shortcut refused", !is2xx(r) && !exists(path.join(f.OUT, "new.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/write", { dir: f.D, path: "linkfile.md", content: "x" });
  check(g, "links: write onto a file shortcut refused", !is2xx(r) && readOr(path.join(f.OUT, "secret.md")).includes(f.mOut), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/delete", { dir: f.D, filePath: "shortcut/victim.md" });
  check(g, "links: delete through a shortcut refused", !is2xx(r) && exists(path.join(f.OUT, "victim.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/mkdir", { dir: f.D, name: "shortcut/made" });
  check(g, "links: mkdir through a shortcut refused", !exists(path.join(f.OUT, "made")), `${r.status} ${r.text}`);
  r = await upload(W, { dir: f.D, path: "shortcut/up.txt" });
  check(g, "links: upload through a shortcut refused", !is2xx(r) && !exists(path.join(f.OUT, "up.txt")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/move", { dir: f.D, filePath: "sub/b.md", targetDir: f.D, targetPath: "shortcut/b.md" });
  check(g, "links: move out through a shortcut refused", !is2xx(r) && !exists(path.join(f.OUT, "b.md")) && exists(path.join(f.D, "sub", "b.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/copy", { dir: f.D, filePath: "sub/b.md", targetDir: f.D, targetPath: "shortcut/b.md" });
  check(g, "links: copy out through a shortcut refused", !is2xx(r) && !exists(path.join(f.OUT, "b.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/copy", { dir: f.D, filePath: "shortcut/secret.md", targetDir: f.D, targetPath: "stolen.md" });
  check(g, "links: copy in through a shortcut refused", !is2xx(r) && !exists(path.join(f.D, "stolen.md")), `${r.status} ${r.text}`);
  r = await post(W, "/api/docs/move", { dir: f.D, filePath: "shortcut/victim.md", targetDir: f.D, targetPath: "stolen2.md" });
  check(g, "links: move in through a shortcut refused", !is2xx(r) && exists(path.join(f.OUT, "victim.md")), `${r.status} ${r.text}`);
  check(g, "links: the shortcuts themselves are still there", fs.lstatSync(path.join(f.D, "shortcut")).isSymbolicLink() && fs.lstatSync(path.join(f.D, "linkfile.md")).isSymbolicLink(), "");
  // … unless the token says links:"follow" (today's team members: shortcuts the owner placed keep opening)
  const RF = mem("r", { links: "follow" }), WF = mem("w", { links: "follow" });
  r = await get(RF, "/api/docs/read", { dir: f.D, path: "shortcut/secret.md" });
  check(g, "links=follow: read through a shortcut works", is2xx(r) && r.text.includes(f.mOut), `${r.status} ${r.text}`);
  r = await get(RF, "/api/docs", { dir: f.D });
  check(g, "links=follow: the shortcut is listed", is2xx(r) && r.text.includes("shortcut"), `${r.status}`);
  r = await post(WF, "/api/docs/write", { dir: f.D, path: "shortcut/follow.md", content: "x" });
  check(g, "links=follow: write through a shortcut works", is2xx(r) && exists(path.join(f.OUT, "follow.md")), `${r.status} ${r.text}`);
  r = await get(RF, "/api/docs/read", { dir: f.OTHER, path: "x.md" });
  check(g, "links=follow: dir is still pinned", r.status === 403, `${r.status}`);
  r = await get(mem("w", { links: "yes" }), "/api/docs", { dir: f.D });
  check(g, "links=<unknown value>: 401", r.status === 401, `${r.status}`);
  r = await get(mem("w", { links: true }), "/api/docs", { dir: f.D });
  check(g, "links=true: 401", r.status === 401, `${r.status}`);
  // a folder that is itself a link (docs on another disk) works without links:"follow"
  const LR = mem("w", { dir: f.LINKED });
  r = await get(LR, "/api/docs/read", { dir: f.LINKED, path: "l.md" });
  check(g, "links: a docs folder that is itself a link reads", is2xx(r) && r.text.includes(f.mLinked), `${r.status} ${r.text}`);
  r = await post(LR, "/api/docs/write", { dir: f.LINKED, path: "n/new.md", content: "x" });
  check(g, "links: …and writes", is2xx(r) && exists(path.join(f.home, "disk", "p3docs", "n", "new.md")), `${r.status} ${r.text}`);

  // ── u = new files only, and nothing a browser runs from the portal's address ──
  const aBefore = readOr(path.join(f.D, "a.md"));
  r = await upload(U, { dir: f.D }, "a.md", "OVERWRITTEN");
  check(g, "u: cannot overwrite an existing file", r.status === 409 && readOr(path.join(f.D, "a.md")) === aBefore, `${r.status} ${r.text}`);
  r = await upload(U, { dir: f.D, path: "sub/b.md" }, "x", "OVERWRITTEN");
  check(g, "u: cannot overwrite by path", r.status === 409 && readOr(path.join(f.D, "sub", "b.md")).includes(f.mB), `${r.status} ${r.text}`);
  r = await upload(mem("u", { links: "follow" }), { dir: f.D, path: "a.md/x.txt" }, "x", "y");
  check(g, "u: a path through a file is refused cleanly (no leftover temp file)", (r.status === 409 || r.status === 403) && // tenant scope refuses earlier (403)
    fs.readdirSync(path.join(T, "tmp")).filter((n) => !["pv-chunks"].includes(n) && !n.startsWith("pv-portal")).length === 0, `${r.status} ${r.text} tmp=${fs.readdirSync(path.join(T, "tmp")).join(",")}`);
  r = await upload(U, { dir: f.D, path: "sub" }, "x", "OVERWRITTEN");
  check(g, "u: cannot upload onto a folder name", !is2xx(r) && fs.statSync(path.join(f.D, "sub")).isDirectory(), `${r.status} ${r.text}`);
  for (const name of ["x.html", "x.HTML", "x.htm", "x.svg", "x.xhtml", "x.xml", "sub/y.html"]) {
    r = name.includes("/") ? await upload(U, { dir: f.D, path: name }, "y", "<script>1</script>") : await upload(U, { dir: f.D }, name, "<script>1</script>");
    check(g, `u: cannot upload ${name}`, r.status === 409 && !exists(path.join(f.D, name)), `${r.status} ${r.text}`);
  }
  r = await upload(U, { dir: f.D }, "plain.txt", "<script>1</script>");
  const served = await get(R, "/api/docs/file", { dir: f.D, path: "plain.txt" });
  check(g, "u: a .txt upload is served as text, not html", is2xx(r) && /^text\/plain/.test(served.headers["content-type"] || ""), `${r.status} ${served.headers["content-type"]}`);
  r = await upload(U, { dir: f.D }, "noext", "<script>1</script>");
  const served2 = await get(R, "/api/docs/file", { dir: f.D, path: "noext" });
  check(g, "u: an upload without extension is served as a download type", is2xx(r) && /octet-stream/.test(served2.headers["content-type"] || ""), `${r.status} ${served2.headers["content-type"]}`);
  r = await upload(W, { dir: f.D }, "w.html", "<b>ok</b>");
  check(g, "w: html upload still allowed (same as an editor today)", is2xx(r) && exists(path.join(f.D, "w.html")), `${r.status} ${r.text}`);
  r = await upload(W, { dir: f.D }, "a.md", `# a\n${f.mA}\n`);
  check(g, "w: overwrite still allowed", is2xx(r), `${r.status} ${r.text}`);

  // ── chunked upload: works, same rules, and a member's chunks are kept apart from everyone else's ──
  const uid = `cu${rnd}`;
  const chunk = async (tok, i, n, data, fields) => {
    const m = multipart({ dir: f.D, uploadId: uid, chunkIndex: String(i), totalChunks: String(n), ...fields }, { filename: "chunked.txt", data });
    return request(ctx.port, "POST", "/api/docs/upload", H(tok, { "Content-Type": m.type, "Content-Length": m.body.length }), m.body);
  };
  const full = jwt({ sub: "1", scope: "portal", exp: nowSec() + 300 }, f.key);
  r = await chunk(full, 0, 2, "OWNER-PART-", { path: "owner-chunked.txt" });      // the owner starts an upload with the same id
  check(g, "chunks: owner's first chunk accepted", is2xx(r), `${r.status} ${r.text}`);
  r = await chunk(U, 0, 2, "AAA", {});
  const r2 = await chunk(U, 1, 2, "BBB", {});
  check(g, "chunks: member u upload assembles", is2xx(r) && is2xx(r2) && readOr(path.join(f.D, "chunked.txt")) === "AAABBB", `${r.status} ${r2.status} ${readOr(path.join(f.D, "chunked.txt"))}`);
  r = await chunk(full, 1, 2, "OWNER-END", { path: "owner-chunked.txt" });
  check(g, "chunks: the owner's upload with the same id was not touched", is2xx(r) && readOr(path.join(f.D, "owner-chunked.txt")) === "OWNER-PART-OWNER-END", `${r.status} ${readOr(path.join(f.D, "owner-chunked.txt"))}`);
  r = await chunk(U, 0, 1, "OVERWRITTEN", { path: "a.md" });
  check(g, "chunks: u cannot overwrite", r.status === 409 && readOr(path.join(f.D, "a.md")).includes(f.mA), `${r.status} ${r.text}`);
  r = await chunk(U, 0, 1, "<script>", { path: "c.html" });
  check(g, "chunks: u cannot upload html", r.status === 409 && !exists(path.join(f.D, "c.html")), `${r.status} ${r.text}`);
  r = await chunk(U, 0, 1, "x", { dir: f.OTHER });
  check(g, "chunks: form dir is pinned", r.status === 403 && !exists(path.join(f.OTHER, "chunked.txt")), `${r.status} ${r.text}`);

  // ── an oversized JSON body from a member is dropped ──
  r = await post(W, "/api/docs/write", JSON.stringify({ dir: f.D, path: "big.md", content: "x".repeat(26 * 1024 * 1024) }));
  check(g, "26MB JSON body: refused", r.status === 400 && !exists(path.join(f.D, "big.md")), `${r.status} ${r.text.slice(0, 60)}`);

  // ── a token for the folder next door works there, not here ──
  const forOther = mem("w", { dir: f.OTHER });
  r = await get(forOther, "/api/docs/read", { dir: f.OTHER, path: "x.md" });
  check(g, "token bound to another folder reads that folder", is2xx(r) && r.text.includes(f.mOther), `${r.status}`);
  r = await get(forOther, "/api/docs/read", { dir: f.D, path: "a.md" });
  check(g, "…and not this one", r.status === 403, `${r.status}`);
}

async function legacyTokens(ctx) {
  const { g, f } = ctx;
  const { get, post } = makeCalls(ctx);
  let r;
  const portal = jwt({ sub: "1", scope: "portal", exp: nowSec() + 300 }, f.key);
  const legacy = jwt({ sub: "1", exp: nowSec() + 300 }, f.key);
  const share = jwt({ sub: "1", scope: "share", dir: f.D, exp: nowSec() + 300 }, f.key);
  const unknown = jwt({ sub: "1", scope: "whatever", exp: nowSec() + 300 }, f.key);
  for (const [label, tok] of [["portal", portal], ["no-scope legacy", legacy]]) {
    r = await get(tok, "/api/docs/all");
    check(g, `${label} token: /api/docs/all still open`, r.status === 200, `${r.status}`);
    r = await get(tok, "/api/docs/read", { dir: f.OTHER, path: "x.md" });
    check(g, `${label} token: any folder`, r.status === 200 && r.text.includes(f.mOther), `${r.status}`);
    r = await post(tok, "/api/docs/write", { dir: f.OTHER, path: `${label.split(" ")[0]}-w.md`, content: "x" });
    check(g, `${label} token: write`, is2xx(r) && exists(path.join(f.OTHER, `${label.split(" ")[0]}-w.md`)), `${r.status} ${r.text}`);
  }
  r = await get(null, "/api/docs/file", { dir: f.D, path: "img.bin", token: share });
  check(g, "share token: file in its folder", r.status === 200, `${r.status}`);
  r = await get(null, "/api/docs/file", { dir: f.OTHER, path: "x.md", token: share });
  check(g, "share token: other folder refused", r.status === 401, `${r.status}`);
  r = await get(share, "/api/docs", { dir: f.D });
  check(g, "share token: list refused", r.status === 401, `${r.status}`);
  r = await get(unknown, "/api/docs/all");
  check(g, "api_key-signed unknown scope: refused (was full access)", r.status === 401, `${r.status}`);
  r = await get(null, "/api/docs/file", { dir: f.D, path: "img.bin", token: unknown });
  check(g, "api_key-signed unknown scope as ?token=: refused", r.status === 401, `${r.status}`);
  r = await request(ctx.port, "GET", "/api/docs/all", { ...ctx.base, "X-Api-Key": f.key });
  check(g, "raw X-Api-Key: still open", r.status === 200, `${r.status}`);

  // ── the share viewer does not let a document break out into script ──
  w(path.join(f.D, "xss.md"), `hi </script><script>window.__pwn=1</script>\n`);
  w(path.join(f.D, "t<b>x.md"), "title\n");
  r = await get(portal, "/share", { dir: f.D, path: "xss.md" });
  check(g, "share viewer: </script> in a document is escaped", r.status === 200 && !r.text.includes("</script><script>window.__pwn") && r.text.includes("\\u003c/script>"), `${r.status}`);
  r = await get(portal, "/share", { dir: f.D, path: "t<b>x.md" });
  check(g, "share viewer: file name is escaped in the title", r.status === 200 && !r.text.includes("<h1>t<b>x</h1>") && r.text.includes("t&lt;b&gt;x"), `${r.status}`);
}

// The terminal WebSocket checks tokens on its own (it is not behind verifyAuth). The fixture config has
// allow_shell_mode:false, so an ACCEPTED token gets "Shell mode disabled" and a refused one "Unauthorized" —
// either way the socket closes before tmux is touched.
function wsFirstMessage(port, query) {
  let WS;
  try { WS = require(path.join(__dirname, "node_modules", "ws")); } catch { return Promise.resolve("NO_WS_MODULE"); }
  return new Promise((resolve) => {
    const ws = new WS(`ws://127.0.0.1:${port}/terminal?mode=shell&${query}`, { headers: { "cf-connecting-ip": "203.0.113.9" } });
    const t = setTimeout(() => { try { ws.terminate(); } catch {} resolve("TIMEOUT"); }, 5000);
    ws.on("message", (d) => { clearTimeout(t); let m = String(d); try { m = JSON.parse(m).message || m; } catch {} try { ws.terminate(); } catch {} resolve(m); });
    ws.on("error", (e) => { clearTimeout(t); resolve("ERR " + e.message); });
    ws.on("close", () => { clearTimeout(t); resolve("CLOSED"); });
  });
}
async function terminalTokens(ctx, isOld) {
  const { g, f } = ctx;
  const { mem } = makeCalls(ctx);
  const tok = (claims, key = f.key) => encodeURIComponent(jwt({ sub: "1", exp: nowSec() + 300, ...claims }, key));
  const probe = await wsFirstMessage(ctx.port, "token=" + tok({ scope: "portal" }));
  if (probe === "NO_WS_MODULE" || /^ERR|TIMEOUT|CLOSED/.test(probe)) {
    console.log(`  (skip) [${g}] terminal WebSocket not available here: ${probe}`);
    return;
  }
  check(g, "terminal: portal token passes auth", probe === "Shell mode disabled", probe);
  let m = await wsFirstMessage(ctx.port, "token=" + tok({}));
  check(g, "terminal: no-scope legacy token passes auth", m === "Shell mode disabled", m);
  const refused = [
    ["share token", "token=" + tok({ scope: "share", dir: f.D })],
    ["share token without dir (the 6h media token)", "token=" + tok({ scope: "share" })],
    ["unknown scope", "token=" + tok({ scope: "whatever" })],
    ["api_key-signed scope=member", "token=" + tok({ scope: "member", dir: f.D, can: "w" })],
    ["member token", "token=" + encodeURIComponent(mem("w"))],
    ["expired portal token", "token=" + tok({ scope: "portal", exp: nowSec() - 5 })],
    ["no token", "x=1"],
  ];
  for (const [label, q] of refused) {
    m = await wsFirstMessage(ctx.port, q);
    if (isOld) console.log(`  (note) [${g}] terminal with ${label}: ${m}`);
    else check(g, `terminal: ${label} refused`, m === "Unauthorized", m);
  }
}

async function sessionClear(ctx, otherScopeProbe) {
  const { g, f } = ctx;
  const { mem } = makeCalls(ctx);
  const portal = () => jwt({ sub: "1", scope: "portal", exp: nowSec() + 300 }, f.key);
  const login = async () => {
    const r = await request(ctx.port, "GET", "/?auth=" + encodeURIComponent(portal()), { ...ctx.base });
    const c = (r.headers["set-cookie"] || [""])[0].split(";")[0];
    return c;
  };
  const withCookie = (c) => request(ctx.port, "GET", "/api/docs/all", { ...ctx.base, Cookie: c });
  const clear = (headers) => request(ctx.port, "POST", "/api/auth/sessions/clear", { ...ctx.base, "Content-Length": 0, ...headers });
  let r;
  const c1 = await login(), c2 = await login();
  check(g, "session: ?auth=portal gives a cookie", /^pv_session=/.test(c1) && c1 !== c2, c1.slice(0, 20));
  r = await withCookie(c1);
  check(g, "session: cookie works", r.status === 200, `${r.status}`);
  r = await clear({ Cookie: c1 });
  check(g, "clear with cookie only: refused", r.status === 403, `${r.status}`);
  r = await clear({ Authorization: `Bearer ${portal()}` });
  check(g, "clear with portal JWT: refused", r.status === 403, `${r.status}`);
  r = await clear({ Authorization: `Bearer ${f.key}` });
  check(g, "clear with api_key as Bearer: refused", r.status === 403, `${r.status}`);
  r = await clear({ Authorization: `Bearer ${mem("w")}` });
  check(g, "clear with member token: refused", r.status === 403, `${r.status}`);
  r = await clear({ "X-Api-Key": "wrong-" + rnd });
  check(g, "clear with wrong X-Api-Key: refused", r.status === 401 || r.status === 403, `${r.status}`);
  r = await withCookie(c1);
  check(g, "session survives the refused calls", r.status === 200, `${r.status}`);
  const before = otherScopeProbe ? await otherScopeProbe() : null;
  r = await clear({ "X-Api-Key": f.key });
  check(g, "clear with X-Api-Key: ok, counts both sessions", r.status === 200 && r.json && r.json.cleared >= 2, `${r.status} ${r.text}`);
  r = await withCookie(c1);
  const r2 = await withCookie(c2);
  check(g, "cleared cookies no longer work", r.status === 401 && r2.status === 401, `${r.status} ${r2.status}`);
  if (otherScopeProbe) {
    const after = await otherScopeProbe();
    check(g, "the other scope's session is untouched", before === 200 && after === 200, `${before} -> ${after}`);
  }
  r = await clear({ "X-Api-Key": f.key });
  check(g, "clear again: 0", r.status === 200 && r.json && r.json.cleared === 0, `${r.status} ${r.text}`);
}

async function main() {
  console.log(`portal under test : ${PORTAL_JS}`);
  console.log(`fixture root      : ${T}  (shown as $T)`);
  w(path.join(T, "guard.js"), `
    const cp = require("child_process");
    const realSpawn = cp.spawn;
    cp.spawn = function (cmd, ...rest) {
      if (/(^|\\/)brew$/.test(String(cmd))) {
        console.log("[test-guard] blocked spawn:", cmd);
        const e = new (require("events").EventEmitter)(); e.unref = () => {}; return e;
      }
      return realSpawn.call(this, cmd, ...rest);
    };
    const realFetch = globalThis.fetch;
    globalThis.fetch = (u, o) => {
      const h = new URL(String((u && u.url) || u)).hostname;
      if (h !== "127.0.0.1" && h !== "localhost") return Promise.reject(new Error("[test-guard] blocked outbound fetch to " + h));
      return realFetch(u, o);
    };
  `);
  fs.mkdirSync(path.join(T, "tmp"), { recursive: true });

  const OWNER = buildHome(path.join(T, "owner-home"), "owner");
  const ALICE = buildHome(path.join(T, "homes", "pv-alice"), "alice");
  const BOB = buildHome(path.join(T, "homes", "pv-bob"), "bob");
  w(path.join(T, "registry.json"), JSON.stringify({ alice: { home: ALICE.home }, bob: { home: BOB.home } }));
  const TUNNEL = { "cf-connecting-ip": "203.0.113.9" };

  // ═══ 1. single-owner Mac ═══
  const solo = await startPortal("solo", PORTAL_JS, {});
  console.log(`started single-owner portal pid=${solo.pid} port=${solo.port}`);
  const soloCtx = { g: "owner", port: solo.port, base: { ...TUNNEL }, f: OWNER, alive: solo.alive };
  let r = await request(solo.port, "GET", "/api/docs/all", { ...TUNNEL });
  check("owner", "sanity: a tunnel request without credentials is 401", r.status === 401, `${r.status}`);
  await memberMatrix(soloCtx);
  await legacyTokens(soloCtx);
  await terminalTokens(soloCtx, false);
  await sessionClear(soloCtx, null);
  r = await request(solo.port, "POST", "/api/auth/sessions/clear", { "Content-Length": 0 });
  check("owner", "clear from trusted loopback without the key: refused", r.status === 403, `${r.status}`);
  check("owner", "portal alive at the end", solo.alive(), readOr(solo.logFile).slice(-300));
  check("owner", "no [fatal-survived] in the portal log", !readOr(solo.logFile).includes("[fatal-survived]"), readOr(solo.logFile).split("\n").filter((l) => l.includes("fatal-survived")).slice(0, 2).join(" | "));
  check("owner", "member edits are logged", /\[member\] sub=777 can=w POST \/api\/docs\/write/.test(readOr(solo.logFile)), "");
  check("owner", "member denials are logged", /\[member\] denied sub=777/.test(readOr(solo.logFile)), "");

  // ═══ 2. shared Mac: tenant scope, and the owner scope of the same process ═══
  const multi = await startPortal("multi", PORTAL_JS, { PV_MULTI_USER: "1", PV_PORTAL_REGISTRY: path.join(T, "registry.json") });
  console.log(`started multi-mode portal pid=${multi.pid} port=${multi.port}`);
  const aliceCtx = { g: "tenant", port: multi.port, base: { Host: "alice.peter-voice.site", ...TUNNEL }, f: ALICE, alive: multi.alive };
  const bobBase = { Host: "bob.peter-voice.site", ...TUNNEL };
  const ownBase = { Host: "owner.example.test", ...TUNNEL };
  await memberMatrix(aliceCtx);
  await legacyTokens(aliceCtx);
  // bob logs in; alice clearing her sessions must not log bob out
  const bobLogin = await request(multi.port, "GET", "/?auth=" + encodeURIComponent(jwt({ sub: "2", scope: "portal", exp: nowSec() + 300 }, BOB.key)), bobBase);
  const bobCookie = (bobLogin.headers["set-cookie"] || [""])[0].split(";")[0];
  const ownLogin = await request(multi.port, "GET", "/?auth=" + encodeURIComponent(jwt({ sub: "0", scope: "portal", exp: nowSec() + 300 }, OWNER.key)), ownBase);
  const ownCookie = (ownLogin.headers["set-cookie"] || [""])[0].split(";")[0];
  await sessionClear(aliceCtx, async () => (await request(multi.port, "GET", "/api/docs/all", { ...bobBase, Cookie: bobCookie })).status);
  r = await request(multi.port, "GET", "/api/docs/all", { ...ownBase, Cookie: ownCookie });
  check("tenant", "owner-scope session untouched by a tenant's clear", r.status === 200, `${r.status}`);
  r = await request(multi.port, "POST", "/api/auth/sessions/clear", { ...ownBase, "Content-Length": 0, "X-Api-Key": OWNER.key });
  check("tenant", "owner clear on a shared Mac: ok", r.status === 200 && r.json.cleared >= 1, `${r.status} ${r.text}`);
  r = await request(multi.port, "GET", "/api/docs/all", { ...bobBase, Cookie: bobCookie });
  check("tenant", "tenant session untouched by the owner's clear", r.status === 200, `${r.status}`);

  // cross-use: a member token is only good on the host whose key derived it
  const aliceTok = makeCalls(aliceCtx).mem("w");
  const ownerTok = makeCalls({ port: multi.port, base: ownBase, f: OWNER }).mem("w");
  r = await request(multi.port, "GET", "/api/docs" + qs({ dir: ALICE.D }), { ...bobBase, Authorization: `Bearer ${aliceTok}` });
  check("tenant", "alice's member token on bob's host: 401", r.status === 401, `${r.status}`);
  r = await request(multi.port, "GET", "/api/docs" + qs({ dir: ALICE.D }), { ...ownBase, Authorization: `Bearer ${aliceTok}` });
  check("tenant", "alice's member token on the owner host: 401", r.status === 401, `${r.status}`);
  r = await request(multi.port, "GET", "/api/docs" + qs({ dir: OWNER.D }), { ...aliceCtx.base, Authorization: `Bearer ${ownerTok}` });
  check("tenant", "owner's member token on alice's host: 401", r.status === 401, `${r.status}`);
  // a token alice's key signs for a folder in bob's home: the tenant chokepoint still holds
  const aliceForBob = makeCalls(aliceCtx).mem("w", { dir: BOB.D });
  r = await request(multi.port, "GET", "/api/docs/read" + qs({ dir: BOB.D, path: "a.md" }), { ...aliceCtx.base, Authorization: `Bearer ${aliceForBob}` });
  check("tenant", "alice-signed member token for bob's folder: no leak", r.status === 403 && !r.text.includes(BOB.mA), `${r.status} ${r.text}`);
  const raw = JSON.stringify({ dir: BOB.D, path: "esc.md", content: "x" });
  r = await request(multi.port, "POST", "/api/docs/write", { ...aliceCtx.base, Authorization: `Bearer ${aliceForBob}`, "Content-Type": "application/json", "Content-Length": Buffer.byteLength(raw) }, raw);
  check("tenant", "alice-signed member token for bob's folder: no write", !exists(path.join(BOB.D, "esc.md")), `${r.status} ${r.text}`);
  // owner scope of the shared Mac (no loopback trust without lsof match → needs credentials)
  const ownCtx = { g: "shared-owner", port: multi.port, base: ownBase, f: OWNER, alive: multi.alive };
  const oc = makeCalls(ownCtx);
  r = await oc.get(oc.mem("r"), "/api/docs/read", { dir: OWNER.D, path: "a.md" });
  check("shared-owner", "member r: read own folder", r.status === 200 && r.text.includes(OWNER.mA), `${r.status}`);
  r = await oc.get(oc.mem("w"), "/api/docs/read", { dir: ALICE.D, path: "a.md" });
  check("shared-owner", "owner's member token cannot reach a tenant home", r.status === 403, `${r.status}`);
  r = await oc.get(oc.mem("w"), "/api/docs/all");
  check("shared-owner", "member: /api/docs/all refused", r.status === 403, `${r.status}`);
  check("tenant", "portal alive at the end", multi.alive(), readOr(multi.logFile).slice(-300));
  check("tenant", "no [fatal-survived] in the portal log", !readOr(multi.logFile).includes("[fatal-survived]"), readOr(multi.logFile).split("\n").filter((l) => l.includes("fatal-survived")).slice(0, 2).join(" | "));

  // ═══ 3. a portal from before this change fails closed ═══
  const repo = path.dirname(__dirname);
  const show = spawnSync("git", ["-C", repo, "show", `${OLD_REV}:scripts/home-portal.js`], { encoding: "utf-8", maxBuffer: 64 * 1024 * 1024 });
  if (show.status !== 0 || !show.stdout || show.stdout.includes("verifyMemberJwt")) {
    console.log(`  (skip) [old-portal] no pre-change portal at ${OLD_REV}: ${(show.stderr || "that revision already has member code").trim().slice(0, 120)}`);
  } else {
    const oldJs = w(path.join(T, "old", "home-portal.js"), show.stdout);
    const old = await startPortal("old", oldJs, {});
    console.log(`started pre-change portal (${OLD_REV}) pid=${old.pid} port=${old.port}`);
    const oldCtx = { g: "old-portal", port: old.port, base: { ...TUNNEL }, f: OWNER, alive: old.alive };
    const o = makeCalls(oldCtx);
    r = await o.get(jwt({ sub: "1", scope: "portal", exp: nowSec() + 300 }, OWNER.key), "/api/docs", { dir: OWNER.D });
    check("old-portal", "sanity: a portal token works on the old portal", r.status === 200, `${r.status} ${r.text}`);
    for (const can of ["r", "u", "w"]) {
      r = await o.get(o.mem(can), "/api/docs", { dir: OWNER.D });
      check("old-portal", `member ${can}: list is 401`, r.status === 401, `${r.status}`);
      r = await o.get(o.mem(can), "/api/docs/all");
      check("old-portal", `member ${can}: /api/docs/all is 401`, r.status === 401, `${r.status}`);
      r = await o.get(null, "/api/docs/file", { dir: OWNER.D, path: "img.bin", token: o.mem(can) });
      check("old-portal", `member ${can}: ?token= is 401`, r.status === 401, `${r.status}`);
      r = await o.post(o.mem(can), "/api/docs/write", { dir: OWNER.OTHER, path: "old-esc.md", content: "x" });
      check("old-portal", `member ${can}: write is 401`, r.status === 401 && !exists(path.join(OWNER.OTHER, "old-esc.md")), `${r.status}`);
    }
    await terminalTokens(oldCtx, true); // prints what the old portal answered (not counted)
    // why the key is derived: the old portal lets an api_key-signed scope=member token do everything
    r = await o.get(jwt({ sub: "1", scope: "member", dir: OWNER.D, can: "r", exp: nowSec() + 300 }, OWNER.key), "/api/docs/all");
    console.log(`  (note) api_key-signed scope=member on the old portal: /api/docs/all → ${r.status} — the reason the member key is derived`);
  }

  // ── report ──
  const fail = CHECKS.filter((c) => !c.ok);
  const byGroup = {};
  for (const c of CHECKS) { byGroup[c.group] = byGroup[c.group] || [0, 0]; byGroup[c.group][c.ok ? 0 : 1]++; }
  console.log("");
  for (const [gname, [ok, bad]] of Object.entries(byGroup)) console.log(`  ${gname.padEnd(13)} ok ${String(ok).padStart(4)}   fail ${bad}`);
  console.log(`\n${fail.length ? "FAILED" : "PASSED"}: ${CHECKS.length - fail.length}/${CHECKS.length}`);
  for (const c of fail) console.log(`  FAIL [${c.group}] ${c.name} — ${c.ev}`);
  return fail.length ? 1 : 0;
}

function cleanup() {
  for (const c of children) { try { c.kill("SIGKILL"); } catch {} }
  if (!KEEP) { try { fs.rmSync(T, { recursive: true, force: true }); } catch {} }
  else console.log(`kept fixture: ${T}`);
}

main().then((code) => { cleanup(); process.exit(code); })
  .catch((e) => { console.error("test crashed:", e && e.stack || e); cleanup(); process.exit(2); });
