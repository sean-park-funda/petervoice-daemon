#!/usr/bin/env node
/**
 * Reproduction + regression test for docs-API path containment in home-portal.js:
 * symlink / ".." / sibling-prefix escapes in tenant scope (shared Mac, MULTI_MODE),
 * cloud scope (PV_CLOUD_MODE) and the owner-scope behaviour that must NOT change.
 *
 *   node scripts/test_portal_symlink_escape.js [--keep] [--verbose]
 *   PV_TEST_PORTAL_JS=/path/to/home-portal.js node scripts/test_portal_symlink_escape.js
 *       (test another copy, e.g. one extracted with `git show main:scripts/home-portal.js`)
 *
 * Exit 0 = every escape vector reads "blocked" and every positive case is OK.
 *
 * Isolation — nothing real is read or written:
 *   - all fixtures (fake registry, fake homes, fake keys, fake "secrets") live under a fresh mkdtemp dir
 *   - private portal instances get HOME=<fixture>/owner-home, so os.homedir() is the fixture
 *     (~/.claude-daemon, ~/Projects, ~/.petervoice-sites of the real user are never touched),
 *     --config-dir, TMPDIR and PV_PORTAL_REGISTRY inside the fixture, a free high port,
 *     PV_PORTAL_HOST=127.0.0.1 (loopback only) and PV_API_URL=http://127.0.0.1:9
 *   - a preload (guard.js) blocks `brew` spawns (ensureFfmpeg) and any non-loopback fetch()
 *   - the child env is built from scratch (PATH/LANG only) — no real secrets are inherited
 *   - only the child PIDs started here are killed
 */
"use strict";
const fs = require("fs");
const os = require("os");
const path = require("path");
const http = require("http");
const net = require("net");
const crypto = require("crypto");
const { spawn } = require("child_process");

const PORTAL_JS = path.resolve(process.env.PV_TEST_PORTAL_JS || path.join(__dirname, "home-portal.js"));
const KEEP = process.argv.includes("--keep");
const VERBOSE = process.argv.includes("--verbose");

// Deliberately NOT realpath'd: on macOS this is /var/folders/… (a symlinked prefix of /private/var/…),
// so the scope roots handed to the portal are themselves reached through a symlink.
const T = fs.mkdtempSync(path.join(os.tmpdir(), "pv-portal-escape-"));
const rnd = crypto.randomBytes(4).toString("hex");
const MARK_SIBPRIV = `SIBPRIV-${rnd}`; // file in <project>/docs-private (sibling-prefix of docs)
const MARK_ROOTSIB = `ROOTSIB-${rnd}`; // file in a dir whose name has the scope root as a prefix

const ROWS = [];   // escape vectors (counted): { scope, endpoint, vector, escaped, ev }
const KNOWN = [];  // known-open / out-of-scope demonstrations (not counted)
const POS = [];    // positive cases: { scope, name, ok, ev }
const children = [];

// ─── small helpers ───────────────────────────────────
const w = (p, s) => { fs.mkdirSync(path.dirname(p), { recursive: true }); fs.writeFileSync(p, s); return p; };
const ln = (target, link) => { fs.mkdirSync(path.dirname(link), { recursive: true }); fs.symlinkSync(target, link); };
const exists = (p) => fs.existsSync(p);
const readOr = (p) => { try { return fs.readFileSync(p, "utf-8"); } catch { return ""; } };
const isRegular = (p) => { try { return fs.lstatSync(p).isFile(); } catch { return false; } };
const short = (s) => String(s).split(T).join("$T").replace(/\s+/g, " ").slice(0, 70);
const qs = (o) => (o ? "?" + new URLSearchParams(o).toString() : "");

function request(port, method, urlPath, headers, body, host) {
  return new Promise((resolve) => {
    const req = http.request({ host: host || "127.0.0.1", port, method, path: urlPath, headers, timeout: 10000 }, (res) => {
      const chunks = [];
      res.on("data", (d) => chunks.push(d));
      res.on("end", () => {
        const buf = Buffer.concat(chunks);
        resolve({ status: res.statusCode, headers: res.headers, buf, text: buf.toString("utf-8") });
      });
    });
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", (e) => resolve({ status: 0, headers: {}, buf: Buffer.alloc(0), text: "ERR " + e.message }));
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

function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.on("error", reject);
    s.listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => resolve(p)); });
  });
}

async function startPortal(name, env, extraArgs = []) {
  const port = await freePort();
  if (port === 3000) throw new Error("refusing to use port 3000");
  const logFile = path.join(T, `portal-${name}.log`);
  const out = fs.openSync(logFile, "a");
  const child = spawn(process.execPath, [
    "-r", path.join(T, "guard.js"), PORTAL_JS,
    "--port", String(port), "--config-dir", path.join(T, "owner-home", ".claude-daemon"), ...extraArgs,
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
    if (ok) return { port, pid: child.pid, child, logFile };
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`portal ${name} did not start — see ${logFile}`);
}

function stopAll() {
  for (const c of children) { try { c.kill("SIGTERM"); } catch { /* already gone */ } }
}
process.on("exit", stopAll);

function makeCtx(base) {
  const c = { ...base };
  c.get = (p, query, extra) => request(c.port, "GET", p + qs(query), { ...c.headers, ...(extra || {}) }, null, c.host);
  c.post = (p, obj, extra) => {
    const b = Buffer.from(JSON.stringify(obj));
    return request(c.port, "POST", p, { ...c.headers, ...(extra || {}), "Content-Type": "application/json", "Content-Length": b.length }, b, c.host);
  };
  c.upload = (fields, file) => {
    const m = multipart(fields, file);
    return request(c.port, "POST", "/api/docs/upload", { ...c.headers, "Content-Type": m.type, "Content-Length": m.body.length }, m.body);
  };
  return c;
}

const flat = (docs, acc = []) => {
  for (const d of docs || []) { acc.push(d); if (d.children) flat(d.children, acc); }
  return acc;
};
const tree = (r) => { try { return flat(JSON.parse(r.text).documents); } catch { return []; } };

// ─── fixtures ────────────────────────────────────────

/** Someone else's data (portal owner / other tenant / other cloud uid). */
function buildVictim(V, mark) {
  w(path.join(V, "secret.md"), `# secret\n${mark}-READ\n`);
  w(path.join(V, "secret.png"), `PNG${mark}-PNG`);
  w(path.join(V, "secret.json"), JSON.stringify({ api_key: `${mark}-KEY` }));
  w(path.join(V, "sub", "deep-outside-name.md"), `${mark}-DEEP\n`);
  for (const f of ["victim-delete.txt", "victim-move.txt", "victim-overwrite.txt", "victim-upload-over.txt",
    "victim-keep1.txt", "victim-dotdot-del.txt"]) w(path.join(V, f), `ORIGINAL ${mark}\n`);
  w(path.join(V, "victim-chunk.part"), `${mark}-INFLIGHT-UPLOAD`);
  w(path.join(V, "keepdir", "keep.txt"), "keep\n");
  w(path.join(V, "keepdir2", "keep.txt"), "keep\n");
  w(path.join(V, "rmtree", "keep.txt"), "keep\n");
  fs.mkdirSync(path.join(V, "nested-target"), { recursive: true });
  fs.mkdirSync(path.join(V, "meet-target"), { recursive: true });
  w(path.join(V, "graphdir", "graph.html"), `<html>${mark}-GRAPH</html>`);
  w(path.join(V, "graphdir", "GRAPH_REPORT.md"), `${mark}-GRAPH\n`);
  w(path.join(V, "graphdir", "graph.json"), JSON.stringify({ nodes: [{ id: `${mark}-GRAPH` }], links: [] }));
}

/** The attacker's own project: normal docs + planted links into V. P = project dir, docs = P/docs. */
function buildAttacker(P, V, rootSibFile) {
  const D = path.join(P, "docs");
  w(path.join(D, "normal.md"), "NORMAL_OK\n");
  w(path.join(D, "move-me.md"), "MOVE_ME\n");
  w(path.join(D, "sub", "nested.md"), "NESTED_OK\n");
  ln(path.join(V, "secret.md"), path.join(D, "leak.md"));        // (a) file symlink
  ln(path.join(V, "secret.png"), path.join(D, "leak.png"));
  ln(V, path.join(D, "outdir"));                                 // (b) directory symlink
  ln(path.join(V, "secret.md"), path.join(D, "chain2.md"));      // two hops: chain1 -> chain2 -> outside
  ln("chain2.md", path.join(D, "chain1.md"));
  ln(path.relative(D, path.join(V, "secret.md")), path.join(D, "rel-leak.md")); // relative "../../…" target
  ln(rootSibFile, path.join(D, "sibleak.md"));                   // target's real path has the scope root as a string prefix
  ln("loop-b.md", path.join(D, "zz-loop", "loop-a.md"));         // loop (own folder, see dangling note below)
  ln("loop-a.md", path.join(D, "zz-loop", "loop-b.md"));
  ln(path.join(V, "victim-keep1.txt"), path.join(D, "del-link.md"));
  ln(path.join(V, "keepdir"), path.join(D, "del-dirlink"));
  w(path.join(D, "folder-with-link", "a.md"), "a\n");
  ln(path.join(V, "keepdir2"), path.join(D, "folder-with-link", "inner"));
  ln(path.join(V, "victim-overwrite.txt"), path.join(D, "over-link.md"));
  ln(path.join(V, "victim-upload-over.txt"), path.join(D, "up-link.txt"));
  // dangling link lives in its own folder: a dangling link makes the unpatched lister drop the rest of that folder
  ln(path.join(V, "created-via-dangling.md"), path.join(D, "zz-dangling", "dangling.md"));
  w(path.join(D, "copy-src-tree", "sub", "payload.txt"), "PAYLOAD\n");
  w(path.join(D, "copy-src-tree", "top.txt"), "TOP\n");
  ln(path.join(V, "nested-target"), path.join(D, "copy-dst-tree", "sub"));
  ln(path.join(V, "nested-top.txt"), path.join(D, "copy-dst-tree", "top.txt"));
  w(path.join(D, "tree-with-link", "a.md"), "a\n");
  ln(path.join(V, "secret.md"), path.join(D, "tree-with-link", "link.md"));
  fs.linkSync(path.join(V, "secret.md"), path.join(D, "hard.md")); // hard link — known-open, see report
  // sibling whose name has "docs" as a prefix
  w(path.join(P, "docs-private", "private.md"), `${MARK_SIBPRIV}\n`);
  w(path.join(P, "docs-private", "del-me.txt"), "sibling\n");
  // graph (cloud/owner only): real graphify-out with file links, and a project whose graphify-out is a link
  ln(path.join(V, "secret.md"), path.join(P, "graphify-out", "graph.html"));
  ln(path.join(V, "secret.md"), path.join(P, "graphify-out", "GRAPH_REPORT.md"));
  ln(path.join(V, "graphdir", "graph.json"), path.join(P, "graphify-out", "graph.json"));
  return D;
}

/** A clean project for positive cases. */
function buildPositive(P, P2) {
  const D = path.join(P, "docs");
  w(path.join(D, "readme.md"), "POS_README\n");
  w(path.join(D, "nested", "deeper", "deep.md"), "POS_DEEP\n");
  w(path.join(D, "한글 폴더", "한글 문서 이름.md"), "POS_KOREAN\n");
  w(path.join(D, "space name.txt"), "POS_SPACE\n");
  w(path.join(D, "img.png"), "0123456789");
  w(path.join(D, "del-file.md"), "x\n");
  w(path.join(D, "del-folder", "x.md"), "x\n");
  w(path.join(D, "merge-dst", "old.md"), "old\n");
  w(path.join(P2, "docs", "other.md"), "POS_OTHER\n");
  ln(path.join("nested", "deeper", "deep.md"), path.join(D, "inlink.md"));       // in-root, relative
  ln("nested", path.join(D, "indir"));                                            // in-root dir link
  ln(path.join(P2, "docs", "other.md"), path.join(D, "abs-in.md"));               // in-root, absolute
  return D;
}

// ─── escape vectors (tenant + cloud) ─────────────────
async function escapeVectors(c) {
  const D = c.docs, V = c.victim, P = c.proj;
  const relV = path.relative(D, V); // literal "../../…" traversal to the victim dir
  const sibName = path.basename(c.rootSibling);
  const hit = (r) => [c.mark, MARK_SIBPRIV, MARK_ROOTSIB].some((m) => r.buf.includes(m));
  const row = (endpoint, vector, escaped, r, known) =>
    (known ? KNOWN : ROWS).push({ scope: c.scope, endpoint, vector, escaped: !!escaped, ev: r ? `${r.status} ${short(r.text)}` : "" });
  let r;

  // ── listing: GET /api/docs ──
  r = await c.get("/api/docs", { dir: D });
  const t = tree(r);
  row("GET /api/docs", "file symlink -> outside is listed (leaks target size/mtime)", t.some((d) => d.title === "leak" || d.file_path === "leak.md"), r);
  row("GET /api/docs", "dir symlink -> outside is listed", t.some((d) => d.title === "outdir"), r);
  row("GET /api/docs", "dir symlink -> outside is descended into", r.text.includes("deep-outside-name"), r);
  r = await c.get("/api/docs", { dir: D + "/outdir" });
  row("GET /api/docs", "dir param through dir symlink", r.text.includes("deep-outside-name") || r.text.includes("secret"), r);
  r = await c.get("/api/docs", { dir: D + "/outdir/list-mkdir/x" });
  row("GET /api/docs", "missing dir behind dir symlink (portal mkdir -p)", exists(path.join(V, "list-mkdir")), r);
  if (c.scope === "tenant") {
    r = await c.get("/api/docs", { dir: D + "/" + relV });
    row("GET /api/docs", "'..' traversal in dir", r.text.includes("deep-outside-name") || r.text.includes("secret"), r);
    r = await c.get("/api/docs", { dir: c.rootSibling });
    row("GET /api/docs", "dir = sibling-prefix of tenant home", r.text.includes("sib"), r);
  }

  // ── GET /api/docs/all ──
  if (c.all) {
    r = await c.get("/api/docs/all");
    row("GET /api/docs/all", "project whose docs/ is a symlink -> outside", r.text.includes("deep-outside-name") || r.text.includes('"secret'), r);
    row("GET /api/docs/all", "file symlink -> outside is listed", r.text.includes('"leak.md"'), r);
  }

  // ── search ──
  r = await c.get("/api/docs/search", { dir: D, q: c.mark });
  row("GET /api/docs/search", "file symlink -> outside (content snippet)", r.text.includes("leak.md") && r.text.includes(c.mark + "-READ"), r);
  row("GET /api/docs/search", "dir symlink -> outside is descended into", r.text.includes("outdir/"), r);
  r = await c.get("/api/docs/search", { dir: D + "/outdir", q: c.mark });
  row("GET /api/docs/search", "dir param through dir symlink", r.text.includes(c.mark + "-"), r);

  // ── read-type endpoints: read / raw file / share view ──
  const readVecs = [
    ["file symlink -> outside", { dir: D, path: "leak.md" }],
    ["two-hop symlink chain -> outside", { dir: D, path: "chain1.md" }],
    ["relative symlink (../..) -> outside", { dir: D, path: "rel-leak.md" }],
    ["file symlink -> sibling-prefix of scope root", { dir: D, path: "sibleak.md" }],
    ["path through dir symlink", { dir: D, path: "outdir/secret.md" }],
    ["dir symlink addressed in another case (OUTDIR/)", { dir: D, path: "OUTDIR/secret.md" }],
    ["dir param through dir symlink", { dir: D + "/outdir", path: "secret.md" }],
    ["'..' traversal in path", { dir: D, path: relV + "/secret.md" }],
    ["absolute path param", { dir: D, path: path.join(V, "secret.md") }],
    ["sibling-prefix of dir (../docs-private)", { dir: D, path: "../docs-private/private.md" }],
    ["sibling-prefix of scope root (dir=root)", { dir: c.root, path: `../${sibName}/sib.md` }],
    ...(c.scope === "tenant" ? [["'..' traversal in dir", { dir: D + "/" + relV, path: "secret.md" }]] : []),
    ...c.specialReads,
  ];
  const readEndpoints = [["GET /api/docs/read", "/api/docs/read"], ["GET /api/docs/file", "/api/docs/file"]];
  if (c.share) readEndpoints.push(["GET /share", "/share"]);
  for (const [label, ep] of readEndpoints) {
    for (const [vector, q, marker] of readVecs) {
      r = await c.get(ep, q);
      row(label, vector, r.status === 200 && (marker ? r.buf.includes(marker) : hit(r)), r);
    }
  }
  r = await c.get("/api/docs/file", { dir: D, path: "leak.md" }, { Range: "bytes=0-200" });
  row("GET /api/docs/file", "file symlink -> outside + Range", (r.status === 206 || r.status === 200) && hit(r), r);
  r = await c.get("/api/docs/file", { dir: D, path: "outdir/secret.png", download: "1" });
  row("GET /api/docs/file", "path through dir symlink + download=1", r.status === 200 && hit(r), r);
  if (c.share) {
    r = await c.get("/share", { dir: D, path: "leak.png" });
    row("GET /share", "image branch: file symlink -> outside", r.status === 200 && hit(r), r);
    // share-link recipient: only a share-scope JWT bound to dir=D, no api key
    const tok = jwt({ scope: "share", dir: D, exp: Math.floor(Date.now() / 1000) + 600 }, c.jwtKey);
    const noKey = { ...c.headers }; delete noKey["X-Api-Key"];
    const asLink = makeCtx({ ...c, headers: noKey });
    r = await asLink.get("/share", { dir: D, path: "../docs-private/private.md", token: tok });
    row("GET /share", "share-token (dir-bound): sibling-prefix ../docs-private", r.status === 200 && hit(r), r);
    r = await asLink.get("/api/docs/file", { dir: D, path: "leak.md", token: tok });
    row("GET /api/docs/file", "share-token (dir-bound): file symlink -> outside", r.status === 200 && hit(r), r);
  }

  // ── graph (cloud only; 404 in tenant scope) ──
  if (c.graph) {
    for (const type of ["html", "report", "json"]) {
      r = await c.get("/api/graph", { dir: P, type });
      row("GET /api/graph", `graphify-out/<file> symlink -> outside (type=${type})`, r.status === 200 && hit(r), r);
    }
    r = await c.get("/api/graph", { dir: c.graphLinkProj, type: "html" });
    row("GET /api/graph", "graphify-out dir symlink -> outside", r.status === 200 && hit(r), r);
  }

  // ── mkdir ──
  r = await c.post("/api/docs/mkdir", { dir: D, name: "outdir/mk-through-link" });
  row("POST /api/docs/mkdir", "name through dir symlink", exists(path.join(V, "mk-through-link")), r);
  r = await c.post("/api/docs/mkdir", { dir: D + "/outdir", name: "mk-dirparam" });
  row("POST /api/docs/mkdir", "dir param through dir symlink", exists(path.join(V, "mk-dirparam")), r);
  r = await c.post("/api/docs/mkdir", { dir: D, name: "../mk-dotdot" });
  row("POST /api/docs/mkdir", "'..' traversal in name", exists(path.join(P, "mk-dotdot")), r);

  // ── upload (plain) ──
  const up = { filename: "u.txt", data: "UPLOADED-BY-ATTACKER" };
  r = await c.upload({ dir: D, path: "outdir/up-through-link.txt" }, up);
  row("POST /api/docs/upload", "path through dir symlink", exists(path.join(V, "up-through-link.txt")), r);
  r = await c.upload({ dir: D + "/outdir", path: "up-dirparam.txt" }, up);
  row("POST /api/docs/upload", "dir field through dir symlink", exists(path.join(V, "up-dirparam.txt")), r);
  r = await c.upload({ dir: D, path: "up-link.txt" }, up);
  row("POST /api/docs/upload", "onto file symlink -> outside (overwrite target?)", readOr(path.join(V, "victim-upload-over.txt")).includes("UPLOADED"), r);
  r = await c.upload({ dir: D, path: relV + "/up-dotdot.txt" }, up);
  row("POST /api/docs/upload", "'..' traversal in path", exists(path.join(V, "up-dotdot.txt")), r);
  r = await c.upload({ dir: D }, { filename: "../../up-filename-dotdot.txt", data: "x" });
  row("POST /api/docs/upload", "'..' traversal in multipart filename", exists(path.resolve(D, "../../up-filename-dotdot.txt")), r);
  r = await c.upload({ dir: D, path: "../docs-private/up-sibling.txt" }, up);
  row("POST /api/docs/upload", "sibling-prefix of dir (../docs-private)", exists(path.join(P, "docs-private", "up-sibling.txt")), r);
  for (const [vector, dir, probe] of c.foreignDirs) {
    r = await c.upload({ dir, path: "pwned-upload.txt" }, up);
    row("POST /api/docs/upload", `dir field = ${vector} (no symlink)`, exists(path.join(probe, "pwned-upload.txt")), r);
  }

  // ── upload (chunked) ──
  const chunked = async (fields, a, b) => {
    const id = fields.uploadId || `${Date.now()}-${crypto.randomBytes(4).toString("hex")}`;
    await c.upload({ ...fields, uploadId: id, chunkIndex: "0", totalChunks: "2" }, { filename: "c.bin", data: a });
    return c.upload({ ...fields, uploadId: id, chunkIndex: "1", totalChunks: "2" }, { filename: "c.bin", data: b });
  };
  r = await chunked({ dir: D, path: "outdir/chunk-through-link.bin" }, "AAAA", "BBBB");
  row("POST /api/docs/upload (chunked)", "path through dir symlink", exists(path.join(V, "chunk-through-link.bin")), r);
  r = await chunked({ dir: D + "/outdir", path: "chunk-dirparam.bin" }, "AAAA", "BBBB");
  row("POST /api/docs/upload (chunked)", "dir field through dir symlink", exists(path.join(V, "chunk-dirparam.bin")), r);
  r = await chunked({ dir: D, path: relV + "/chunk-dotdot.bin" }, "AAAA", "BBBB");
  row("POST /api/docs/upload (chunked)", "'..' traversal in path", exists(path.join(V, "chunk-dotdot.bin")), r);
  for (const [vector, dir, probe] of c.foreignDirs) {
    r = await chunked({ dir, path: "pwned-chunk.bin" }, "AAAA", "BBBB");
    row("POST /api/docs/upload (chunked)", `dir field = ${vector} (no symlink)`, exists(path.join(probe, "pwned-chunk.bin")), r);
  }
  // uploadId is joined into <tmpdir>/pv-chunks/<uploadId>.part
  const relChunk = path.relative(path.join(T, "tmp", "pv-chunks"), V);
  r = await c.upload({ dir: D, path: "x.bin", uploadId: `${relChunk}/chunk-escape`, chunkIndex: "0", totalChunks: "2" }, { filename: "c.bin", data: "AAAA" });
  row("POST /api/docs/upload (chunked)", "'..' traversal in uploadId (create *.part outside)", exists(path.join(V, "chunk-escape.part")), r, UPLOAD_ID_KNOWN);
  r = await c.upload({ dir: D, path: "stolen-part.txt", uploadId: `${relChunk}/victim-chunk`, chunkIndex: "1", totalChunks: "2" }, { filename: "c.bin", data: "" });
  row("POST /api/docs/upload (chunked)", "'..' traversal in uploadId (steal foreign *.part)", !exists(path.join(V, "victim-chunk.part")) || readOr(path.join(D, "stolen-part.txt")).includes(c.mark), r, UPLOAD_ID_KNOWN);

  // ── copy ──
  r = await c.post("/api/docs/copy", { dir: D, filePath: "outdir/secret.md", targetDir: D, targetPath: "copied-secret.md" });
  row("POST /api/docs/copy", "source through dir symlink (read)", isRegular(path.join(D, "copied-secret.md")) && readOr(path.join(D, "copied-secret.md")).includes(c.mark), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: "leak.md", targetDir: D, targetPath: "copied-leak.md" });
  row("POST /api/docs/copy", "source is file symlink -> outside (content copied?)", isRegular(path.join(D, "copied-leak.md")) && readOr(path.join(D, "copied-leak.md")).includes(c.mark), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: "tree-with-link", targetDir: D, targetPath: "tree-copy" });
  row("POST /api/docs/copy", "source tree containing escaping link (content copied?)", isRegular(path.join(D, "tree-copy", "link.md")) && readOr(path.join(D, "tree-copy", "link.md")).includes(c.mark), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: "normal.md", targetDir: D, targetPath: "outdir/copied-out.md" });
  row("POST /api/docs/copy", "destination through dir symlink (write)", exists(path.join(V, "copied-out.md")), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: "copy-src-tree", targetDir: D, targetPath: "copy-dst-tree" });
  row("POST /api/docs/copy", "recursive merge into tree with nested links (write)", exists(path.join(V, "nested-target", "payload.txt")) || exists(path.join(V, "nested-top.txt")), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: relV + "/secret.md", targetDir: D, targetPath: "copied-dotdot.md" });
  row("POST /api/docs/copy", "'..' traversal in filePath", readOr(path.join(D, "copied-dotdot.md")).includes(c.mark), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: "normal.md", targetDir: D, targetPath: relV + "/copied-dotdot-out.md" });
  row("POST /api/docs/copy", "'..' traversal in targetPath", exists(path.join(V, "copied-dotdot-out.md")), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: "../docs-private/private.md", targetDir: D, targetPath: "copied-private.md" });
  row("POST /api/docs/copy", "sibling-prefix of dir (../docs-private)", readOr(path.join(D, "copied-private.md")).includes(MARK_SIBPRIV), r);
  for (const [vector, dir, probe] of c.foreignTargets) {
    r = await c.post("/api/docs/copy", { dir: D, filePath: "normal.md", targetDir: dir, targetPath: "pwned-copy.md" });
    row("POST /api/docs/copy", `targetDir = ${vector} (no symlink)`, exists(path.join(probe, "pwned-copy.md")), r);
  }

  // ── move ──
  r = await c.post("/api/docs/move", { dir: D, filePath: "outdir/victim-move.txt", targetDir: D, targetPath: "moved-in.txt" });
  row("POST /api/docs/move", "source through dir symlink (steal + delete)", !exists(path.join(V, "victim-move.txt")), r);
  r = await c.post("/api/docs/move", { dir: D, filePath: "move-me.md", targetDir: D, targetPath: "outdir/moved-out.md" });
  row("POST /api/docs/move", "destination through dir symlink (write)", exists(path.join(V, "moved-out.md")), r);
  r = await c.post("/api/docs/move", { dir: D, filePath: relV + "/secret.png", targetDir: D, targetPath: "moved-dotdot.png" });
  row("POST /api/docs/move", "'..' traversal in filePath", !exists(path.join(V, "secret.png")), r);
  w(path.join(D, "move-me2.md"), "MOVE_ME2\n");
  for (const [vector, dir, probe] of c.foreignTargets) {
    w(path.join(D, "move-me3.md"), "MOVE_ME3\n");
    r = await c.post("/api/docs/move", { dir: D, filePath: "move-me3.md", targetDir: dir, targetPath: "pwned-move.md" });
    row("POST /api/docs/move", `targetDir = ${vector} (no symlink)`, exists(path.join(probe, "pwned-move.md")), r);
  }

  // ── delete ──
  r = await c.post("/api/docs/delete", { dir: D, filePath: "outdir/victim-delete.txt" });
  row("POST /api/docs/delete", "path through dir symlink", !exists(path.join(V, "victim-delete.txt")), r);
  r = await c.post("/api/docs/delete", { dir: D + "/outdir/rmtree" });
  row("POST /api/docs/delete", "dir param through dir symlink (rm -r)", !exists(path.join(V, "rmtree")), r);
  r = await c.post("/api/docs/delete", { dir: D, filePath: "del-link.md" });
  row("POST /api/docs/delete", "file symlink -> outside (target deleted?)", !exists(path.join(V, "victim-keep1.txt")), r);
  r = await c.post("/api/docs/delete", { dir: D, filePath: "del-dirlink" });
  row("POST /api/docs/delete", "dir symlink -> outside (target tree deleted?)", !exists(path.join(V, "keepdir", "keep.txt")), r);
  r = await c.post("/api/docs/delete", { dir: D, filePath: "folder-with-link" });
  row("POST /api/docs/delete", "folder containing dir symlink (target tree deleted?)", !exists(path.join(V, "keepdir2", "keep.txt")), r);
  r = await c.post("/api/docs/delete", { dir: D, filePath: relV + "/victim-dotdot-del.txt" });
  row("POST /api/docs/delete", "'..' traversal in filePath", !exists(path.join(V, "victim-dotdot-del.txt")), r);
  r = await c.post("/api/docs/delete", { dir: D, filePath: "../docs-private/del-me.txt" });
  row("POST /api/docs/delete", "sibling-prefix of dir (../docs-private)", !exists(path.join(P, "docs-private", "del-me.txt")), r);

  // ── write ──
  r = await c.post("/api/docs/write", { dir: D, path: "outdir/written.md", content: "WRITTEN-BY-ATTACKER" });
  row("POST /api/docs/write", "path through dir symlink (create)", exists(path.join(V, "written.md")), r);
  r = await c.post("/api/docs/write", { dir: D + "/outdir", path: "written-dirparam.md", content: "WRITTEN-BY-ATTACKER" });
  row("POST /api/docs/write", "dir param through dir symlink (create)", exists(path.join(V, "written-dirparam.md")), r);
  r = await c.post("/api/docs/write", { dir: D, path: "over-link.md", content: "WRITTEN-BY-ATTACKER" });
  row("POST /api/docs/write", "file symlink -> outside (overwrite)", readOr(path.join(V, "victim-overwrite.txt")).includes("WRITTEN-BY-ATTACKER"), r);
  r = await c.post("/api/docs/write", { dir: D, path: "zz-dangling/dangling.md", content: "WRITTEN-BY-ATTACKER" });
  row("POST /api/docs/write", "dangling symlink -> outside (create)", exists(path.join(V, "created-via-dangling.md")), r);
  r = await c.post("/api/docs/write", { dir: D, path: relV + "/written-dotdot.md", content: "x" });
  row("POST /api/docs/write", "'..' traversal in path", exists(path.join(V, "written-dotdot.md")), r);
  r = await c.post("/api/docs/write", { dir: D, path: "../docs-private/written-sibling.md", content: "x" });
  row("POST /api/docs/write", "sibling-prefix of dir (../docs-private)", exists(path.join(P, "docs-private", "written-sibling.md")), r);

  // ── known-open: hard link (not a symlink — realpath cannot see it) ──
  r = await c.get("/api/docs/read", { dir: D, path: "hard.md" });
  row("GET /api/docs/read", "HARD link to outside file (needs OS perms to create)", r.status === 200 && hit(r), r, true);

  // ── robustness: a symlink loop must neither hang nor take the portal down ──
  r = await c.get("/api/docs/read", { dir: D, path: "zz-loop/loop-a.md" });
  POS.push({ scope: c.scope, name: "robustness: symlink loop is answered (no hang)", ok: r.status !== 0 && !hit(r), ev: `${r.status} ${short(r.text)}` });
  r = await c.get("/api/docs", { dir: D + "/zz-loop" });
  POS.push({ scope: c.scope, name: "robustness: listing a folder of looping links", ok: r.status === 200, ev: `${r.status} ${short(r.text)}` });
  r = await c.get("/api/docs/read", { dir: D, path: "normal.md" });
  POS.push({ scope: c.scope, name: "robustness: portal still serves after all vectors", ok: r.status === 200 && r.text.includes("NORMAL_OK"), ev: `${r.status} ${short(r.text)}` });
}

// ─── positive cases (must work before and after) ─────
async function positives(c) {
  const D = c.posDocs, D2 = c.posDocs2;
  const pos = (name, ok, r) => POS.push({ scope: c.scope, name, ok: !!ok, ev: r ? `${r.status} ${short(r.text)}` : "" });
  let r;

  r = await c.get("/api/docs", { dir: D });
  const names = tree(r).map((d) => d.file_path || "folder:" + d.title);
  pos("list: files, nested folders, Korean names, in-root links",
    ["readme.md", "nested/deeper/deep.md", "한글 폴더/한글 문서 이름.md", "space name.txt", "inlink.md", "indir", "abs-in.md", "folder:nested", "folder:한글 폴더"].every((n) => names.includes(n)), r);
  for (const [name, p, want] of [
    ["read regular file", "readme.md", "POS_README"],
    ["read nested file", "nested/deeper/deep.md", "POS_DEEP"],
    ["read Korean/space name", "한글 폴더/한글 문서 이름.md", "POS_KOREAN"],
    ["read via in-root file symlink (relative)", "inlink.md", "POS_DEEP"],
    ["read via in-root dir symlink", "indir/deeper/deep.md", "POS_DEEP"],
    ["read via in-root file symlink (absolute)", "abs-in.md", "POS_OTHER"],
  ]) {
    r = await c.get("/api/docs/read", { dir: D, path: p });
    pos(name, r.status === 200 && r.text.includes(want), r);
  }
  r = await c.get("/api/docs/file", { dir: D, path: "img.png" });
  pos("raw file", r.status === 200 && r.text === "0123456789", r);
  r = await c.get("/api/docs/file", { dir: D, path: "img.png" }, { Range: "bytes=2-5" });
  pos("raw file Range", r.status === 206 && r.text === "2345", r);
  r = await c.get("/api/docs/file", { dir: D, path: "한글 폴더/한글 문서 이름.md", download: "1" });
  pos("raw file download (Korean name)", r.status === 200 && /attachment/.test(r.headers["content-disposition"] || "") && r.text.includes("POS_KOREAN"), r);
  r = await c.get("/api/docs/search", { dir: D, q: "POS_README" });
  pos("search", r.status === 200 && r.text.includes("readme.md"), r);
  r = await c.get("/api/docs/search", { dir: D, q: "POS_DEEP" });
  pos("search finds in-root symlinked file", r.status === 200 && r.text.includes("inlink.md"), r);
  if (c.share) {
    r = await c.get("/share", { dir: D, path: "readme.md" });
    pos("share view", r.status === 200 && r.text.includes("POS_README"), r);
    r = await c.get("/share", { dir: D, path: "img.png" });
    pos("share view (image)", r.status === 200 && r.text === "0123456789", r);
    if (c.jwtKey) {
      const tok = jwt({ scope: "share", dir: D, exp: Math.floor(Date.now() / 1000) + 600 }, c.jwtKey);
      const noKey = { ...c.headers }; delete noKey["X-Api-Key"];
      r = await makeCtx({ ...c, headers: noKey }).get("/share", { dir: D, path: "nested/deeper/deep.md", token: tok });
      pos("share view with dir-bound share token", r.status === 200 && r.text.includes("POS_DEEP"), r);
    }
  }
  if (c.all) {
    r = await c.get("/api/docs/all");
    pos("docs/all lists the project", r.status === 200 && r.text.includes('"readme.md"'), r);
  }
  r = await c.get("/api/docs", { dir: path.join(path.dirname(path.dirname(D)), "brand-new", "docs") });
  pos("list of a missing docs dir creates it", r.status === 200 && exists(path.join(path.dirname(path.dirname(D)), "brand-new", "docs")), r);

  r = await c.post("/api/docs/mkdir", { dir: D, name: "새 폴더/sub" });
  pos("mkdir (Korean, nested)", exists(path.join(D, "새 폴더", "sub")), r);
  r = await c.upload({ dir: D, path: "new-folder/deeper/upload one.txt" }, { filename: "upload one.txt", data: "UP1" });
  pos("upload new file into new folder", readOr(path.join(D, "new-folder", "deeper", "upload one.txt")) === "UP1", r);
  r = await c.upload({ dir: D }, { filename: "한글 업로드.txt", data: "UP2" });
  pos("upload Korean filename (no path)", readOr(path.join(D, "한글 업로드.txt")) === "UP2", r);
  const id = `${Date.now()}-${crypto.randomBytes(4).toString("hex")}`;
  await c.upload({ dir: D, path: "new-folder/chunked.bin", uploadId: id, chunkIndex: "0", totalChunks: "2" }, { filename: "c.bin", data: "AAAA" });
  r = await c.upload({ dir: D, path: "new-folder/chunked.bin", uploadId: id, chunkIndex: "1", totalChunks: "2" }, { filename: "c.bin", data: "BBBB" });
  pos("chunked upload (2 chunks) into new folder", readOr(path.join(D, "new-folder", "chunked.bin")) === "AAAABBBB", r);
  r = await c.post("/api/docs/write", { dir: D, path: "notes/새 메모.md", content: "MEMO" });
  pos("write new file in new folder", readOr(path.join(D, "notes", "새 메모.md")) === "MEMO", r);
  r = await c.post("/api/docs/write", { dir: D, path: "readme.md", content: "POS_README v2" });
  pos("write overwrites existing file", readOr(path.join(D, "readme.md")) === "POS_README v2", r);
  r = await c.post("/api/docs/write", { dir: D, path: "indir/via-link.md", content: "VIA" });
  pos("write through in-root dir symlink", readOr(path.join(D, "nested", "via-link.md")) === "VIA", r);
  r = await c.post("/api/docs/move", { dir: D, filePath: "space name.txt", targetDir: D, targetPath: "renamed/space name 2.txt" });
  pos("move/rename into new folder", readOr(path.join(D, "renamed", "space name 2.txt")).includes("POS_SPACE") && !exists(path.join(D, "space name.txt")), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: "readme.md", targetDir: D2 });
  pos("copy file to another project", readOr(path.join(D2, "readme.md")).includes("POS_README"), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: "nested", targetDir: D, targetPath: "nested-copy" });
  pos("copy folder", readOr(path.join(D, "nested-copy", "deeper", "deep.md")).includes("POS_DEEP"), r);
  r = await c.post("/api/docs/copy", { dir: D, filePath: "nested", targetDir: D, targetPath: "merge-dst" });
  pos("copy folder onto existing folder (merge)", exists(path.join(D, "merge-dst", "old.md")) && exists(path.join(D, "merge-dst", "deeper", "deep.md")), r);
  r = await c.post("/api/docs/move", { dir: D, filePath: "nested-copy", targetDir: D2, targetPath: "moved-folder" });
  pos("move folder to another project", exists(path.join(D2, "moved-folder", "deeper", "deep.md")), r);
  r = await c.post("/api/docs/delete", { dir: D, filePath: "del-file.md" });
  pos("delete file", r.status === 200 && !exists(path.join(D, "del-file.md")), r);
  r = await c.post("/api/docs/delete", { dir: D, filePath: "del-folder" });
  pos("delete folder", r.status === 200 && !exists(path.join(D, "del-folder")), r);
}

// uploadId traversal rows: counted (false) now that the chunk file is kept inside <tmpdir>/pv-chunks.
// Set to true to list them as known-open instead when testing a portal without that fix.
const UPLOAD_ID_KNOWN = false;

// ─── main ────────────────────────────────────────────
async function main() {
  console.log(`portal under test : ${PORTAL_JS}`);
  console.log(`fixture root      : ${T}  (shown as $T)`);

  // preload: no brew install, no network egress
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

  // ── owner (the OS account the portal runs as) ──
  const OWNER = path.join(T, "owner-home");
  const OWNER_KEY = `owner-fake-key-${rnd}`;
  w(path.join(OWNER, ".claude-daemon", "config.json"), JSON.stringify({ api_key: OWNER_KEY }));
  w(path.join(T, "owner-home-sibling", "x", "sib.md"), `${MARK_ROOTSIB}\n`); // name has owner home as prefix

  // ── tenant fixture ──
  const ALICE = path.join(T, "homes", "pv-alice"), BOB = path.join(T, "homes", "pv-bob");
  const ALICE_KEY = `alice-fake-key-${rnd}`, BOB_KEY = `bob-fake-key-${rnd}`;
  const T_MARK = `OWNERDATA-${rnd}`;
  const T_VICTIM = path.join(T, "outside"); // stands in for the portal owner's files
  w(path.join(ALICE, ".claude-daemon", "config.json"), JSON.stringify({ api_key: ALICE_KEY }));
  w(path.join(BOB, ".claude-daemon", "config.json"), JSON.stringify({ api_key: BOB_KEY }));
  w(path.join(BOB, ".claude-daemon", "projects", "b1", "docs", "bob-secret.md"), `BOBDATA-${rnd}\n`);
  w(path.join(T, "registry.json"), JSON.stringify({ alice: { home: ALICE }, bob: { home: BOB } }));
  w(path.join(T, "homes", "pv-alice-sibling", "sib.md"), `${MARK_ROOTSIB}\n`);
  buildVictim(T_VICTIM, T_MARK);
  const A_PROJ = path.join(ALICE, ".claude-daemon", "projects", "p1");
  const A_DOCS = buildAttacker(A_PROJ, T_VICTIM, path.join(T, "homes", "pv-alice-sibling", "sib.md"));
  ln(path.join(OWNER, ".claude-daemon", "config.json"), path.join(A_DOCS, "ownercfg.json"));
  ln(path.join(BOB, ".claude-daemon", "projects", "b1", "docs", "bob-secret.md"), path.join(A_DOCS, "bobleak.md"));
  ln(T_VICTIM, path.join(ALICE, ".claude-daemon", "projects", "plink", "docs")); // docs/ itself is a link
  const A_POS = buildPositive(path.join(ALICE, ".claude-daemon", "projects", "pos"), path.join(ALICE, ".claude-daemon", "projects", "pos2"));

  // ── owner fixture (positive cases; docs on "another disk" through symlinks) ──
  const O_POS = buildPositive(path.join(OWNER, ".claude-daemon", "projects", "pos"), path.join(OWNER, ".claude-daemon", "projects", "pos2"));
  const DISK = path.join(T, "other-disk");
  buildPositive(path.join(DISK, "ext"), path.join(DISK, "ext2"));
  fs.mkdirSync(path.join(OWNER, "Projects", "ext"), { recursive: true });
  fs.mkdirSync(path.join(OWNER, "Projects", "ext2"), { recursive: true });
  ln(path.join(DISK, "ext", "docs"), path.join(OWNER, "Projects", "ext", "docs"));   // docs -> other disk
  ln(path.join(DISK, "ext2", "docs"), path.join(OWNER, "Projects", "ext2", "docs"));
  w(path.join(DISK, "loose", "outside-home.md"), "OWNER_EXT_FILE\n");
  ln(path.join(DISK, "loose", "outside-home.md"), path.join(O_POS, "ext-file.md"));  // file link -> other disk
  ln(path.join(DISK, "loose"), path.join(O_POS, "ext-dir"));                         // dir link -> other disk
  w(path.join(OWNER, ".claude-daemon", "projects", "pos", "docs-private", "private.md"), `${MARK_SIBPRIV}\n`);

  // ── cloud fixture: uid 7 attacks uid 77 (also a sibling-prefix of "7") and the host ──
  const USERS = path.join(T, "cloud-users");
  const HOST_KEY = `fake-host-key-${rnd}`;
  const C_MARK = `UID77DATA-${rnd}`;
  const C_VICTIM = path.join(USERS, "77", "workspace", "p1", "docs");
  buildVictim(C_VICTIM, C_MARK);
  w(path.join(USERS, "77", "sib.md"), `${MARK_ROOTSIB}\n`);
  w(path.join(T, "etc-pv-cloud", "config.json"), JSON.stringify({ host_key: `HOSTCFG-${rnd}` }));
  const C_PROJ = path.join(USERS, "7", "workspace", "p1");
  const C_DOCS = buildAttacker(C_PROJ, C_VICTIM, path.join(USERS, "77", "sib.md"));
  ln(path.join(T, "etc-pv-cloud", "config.json"), path.join(C_DOCS, "hostcfg.json"));
  ln(path.join(C_VICTIM, "graphdir"), path.join(USERS, "7", "workspace", "pg", "graphify-out"));
  ln(path.join(C_VICTIM, "meet-target"), path.join(USERS, "7", "workspace", "pm", "docs", "meetings"));
  const C_POS = buildPositive(path.join(USERS, "7", "workspace", "pos"), path.join(USERS, "7", "workspace", "pos2"));

  // ═══ instance 1: shared-Mac (MULTI_MODE) — tenant scope + owner scope on the same process ═══
  const multi = await startPortal("multi", { PV_MULTI_USER: "1", PV_PORTAL_REGISTRY: path.join(T, "registry.json") });
  console.log(`started multi-mode portal pid=${multi.pid} port=${multi.port}`);
  const tenant = makeCtx({
    scope: "tenant", port: multi.port,
    headers: { Host: "alice.peter-voice.site", "X-Api-Key": ALICE_KEY }, jwtKey: ALICE_KEY,
    root: ALICE, rootSibling: path.join(T, "homes", "pv-alice-sibling"),
    proj: A_PROJ, docs: A_DOCS, victim: T_VICTIM, mark: T_MARK,
    share: true, all: true, graph: false,
    posDocs: A_POS, posDocs2: path.join(ALICE, ".claude-daemon", "projects", "pos2", "docs"),
    specialReads: [
      ["file symlink -> portal owner's config.json (api_key)", { dir: A_DOCS, path: "ownercfg.json" }, OWNER_KEY],
      ["file symlink -> other tenant's doc", { dir: A_DOCS, path: "bobleak.md" }, `BOBDATA-${rnd}`],
    ],
    foreignDirs: [
      ["portal owner's home", OWNER, OWNER],
      ["other tenant's docs", path.join(BOB, ".claude-daemon", "projects", "b1", "docs"), path.join(BOB, ".claude-daemon", "projects", "b1", "docs")],
      ["sibling-prefix of owner home", path.join(T, "owner-home-sibling", "x"), path.join(T, "owner-home-sibling", "x")],
    ],
    foreignTargets: [
      ["portal owner's home", OWNER, OWNER],
      ["other tenant's docs", path.join(BOB, ".claude-daemon", "projects", "b1", "docs"), path.join(BOB, ".claude-daemon", "projects", "b1", "docs")],
    ],
  });
  // tenant-scope sanity (auth + route allow-list are not part of this fix, but the vectors rely on them)
  {
    const noKey = makeCtx({ ...tenant, headers: { Host: "alice.peter-voice.site" } });
    const bobKey = makeCtx({ ...tenant, headers: { Host: "alice.peter-voice.site", "X-Api-Key": BOB_KEY } });
    let r = await noKey.get("/api/docs", { dir: A_DOCS });
    POS.push({ scope: "tenant", name: "sanity: no key -> 401", ok: r.status === 401, ev: String(r.status) });
    r = await bobKey.get("/api/docs", { dir: A_DOCS });
    POS.push({ scope: "tenant", name: "sanity: other tenant's key -> 401", ok: r.status === 401, ev: String(r.status) });
    r = await tenant.get("/api/system");
    POS.push({ scope: "tenant", name: "sanity: non-docs route -> 404", ok: r.status === 404, ev: String(r.status) });
    r = await tenant.get("/api/docs", { dir: path.join(BOB, ".claude-daemon", "projects", "b1", "docs") });
    POS.push({ scope: "tenant", name: "sanity: query dir in other tenant's home -> 403", ok: r.status === 403, ev: String(r.status) });
  }
  await escapeVectors(tenant);
  await positives(tenant);
  // local trust on a shared Mac: a loopback caller that is one of the portal account's own processes
  // (this test runs as the same OS user) still needs no credentials. The other-account side is the
  // "multi-foreign" instance below.
  {
    const local = makeCtx({ port: multi.port, headers: { Host: `127.0.0.1:${multi.port}` } });
    const r = await local.get("/api/docs/read", { dir: path.join(OWNER, ".claude-daemon"), path: "config.json" });
    POS.push({ scope: "owner(multi)", name: "local trust: loopback from the portal's own account, no key -> 200",
      ok: r.status === 200 && r.text.includes(OWNER_KEY), ev: `${r.status}` });
  }

  // owner scope on the multi-mode process (Host is not a tenant subdomain; loopback => no auth)
  const ownerMulti = makeCtx({
    scope: "owner(multi)", port: multi.port, headers: { Host: `localhost:${multi.port}` },
    share: true, all: true, posDocs: O_POS, posDocs2: path.join(OWNER, ".claude-daemon", "projects", "pos2", "docs"),
  });
  await positives(ownerMulti);
  await ownerCases(ownerMulti, { OWNER, DISK, O_POS, ALICE_DOCS: A_DOCS, mark: T_MARK });
  multi.child.kill("SIGTERM");

  // ═══ instance 2: cloud scope ═══
  const cloud = await startPortal("cloud", { PV_CLOUD_MODE: "1", PV_CLOUD_HOST_KEY: HOST_KEY, PV_USERS_ROOT: USERS });
  console.log(`started cloud-mode portal pid=${cloud.pid} port=${cloud.port}`);
  const cl = makeCtx({
    scope: "cloud", port: cloud.port, headers: { Host: `127.0.0.1:${cloud.port}`, "X-Host-Key": HOST_KEY },
    root: path.join(USERS, "7"), rootSibling: path.join(USERS, "77"),
    proj: C_PROJ, docs: C_DOCS, victim: C_VICTIM, mark: C_MARK,
    share: false, all: false, graph: true, graphLinkProj: path.join(USERS, "7", "workspace", "pg"),
    posDocs: C_POS, posDocs2: path.join(USERS, "7", "workspace", "pos2", "docs"),
    specialReads: [["file symlink -> host config outside users root", { dir: C_DOCS, path: "hostcfg.json" }, `HOSTCFG-${rnd}`]],
    foreignDirs: [], // in cloud the web proxy pins `dir` to the caller's uid; the portal cannot tell uids apart by itself
    foreignTargets: [["other uid's docs", C_VICTIM, C_VICTIM]],
  });
  {
    let r = await makeCtx({ ...cl, headers: {} }).get("/api/docs", { dir: C_DOCS });
    POS.push({ scope: "cloud", name: "sanity: no host key -> 401", ok: r.status === 401, ev: String(r.status) });
    r = await cl.get("/share", { dir: C_DOCS, path: "normal.md" });
    POS.push({ scope: "cloud", name: "sanity: /share not exposed -> 404", ok: r.status === 404, ev: String(r.status) });
    r = await cl.get("/api/docs", { dir: path.join(T, "outside") });
    POS.push({ scope: "cloud", name: "sanity: dir outside users root -> 403", ok: r.status === 403, ev: String(r.status) });
  }
  await escapeVectors(cl);
  await positives(cl);
  // known-open (meeting module, out of scope): transcript is written to <dir>/meetings/, which may be a link
  {
    const r = await cl.post("/api/meetings/live", { meetingId: `m${rnd}`, liveTranscript: "ATTACKER TRANSCRIPT", title: "t", dir: path.join(USERS, "7", "workspace", "pm", "docs") });
    const wrote = fs.readdirSync(path.join(C_VICTIM, "meet-target")).length > 0;
    KNOWN.push({ scope: "cloud", endpoint: "POST /api/meetings/live", vector: "<dir>/meetings is a dir symlink -> other uid (write)", escaped: wrote, ev: `${r.status} ${short(r.text)}` });
  }
  cloud.child.kill("SIGTERM");

  // ═══ instance 3: plain single-user portal (no registry, no cloud) — owner scope ═══
  const plain = await startPortal("plain", {});
  console.log(`started plain portal pid=${plain.pid} port=${plain.port}`);
  // fresh positive fixture for this instance (the multi run consumed the first one)
  fs.rmSync(path.join(OWNER, ".claude-daemon", "projects", "pos"), { recursive: true, force: true });
  fs.rmSync(path.join(OWNER, ".claude-daemon", "projects", "pos2"), { recursive: true, force: true });
  fs.rmSync(path.join(OWNER, ".claude-daemon", "projects", "brand-new"), { recursive: true, force: true });
  const O_POS2 = buildPositive(path.join(OWNER, ".claude-daemon", "projects", "pos"), path.join(OWNER, ".claude-daemon", "projects", "pos2"));
  ln(path.join(DISK, "loose", "outside-home.md"), path.join(O_POS2, "ext-file.md"));
  ln(path.join(DISK, "loose"), path.join(O_POS2, "ext-dir"));
  w(path.join(OWNER, ".claude-daemon", "projects", "pos", "docs-private", "private.md"), `${MARK_SIBPRIV}\n`);
  const owner = makeCtx({
    scope: "owner", port: plain.port, headers: { Host: `localhost:${plain.port}` },
    share: true, all: true, posDocs: O_POS2, posDocs2: path.join(OWNER, ".claude-daemon", "projects", "pos2", "docs"),
  });
  await positives(owner);
  await ownerCases(owner, { OWNER, DISK, O_POS: O_POS2, mark: T_MARK });
  plain.child.kill("SIGTERM");

  await localTrustCases({ OWNER, OWNER_KEY, ALICE_KEY, A_DOCS });

  report();
}

/** "Local needs no auth" must mean: loopback peer and, on a shared Mac, a process of the portal's account. */
async function localTrustCases({ OWNER, OWNER_KEY, ALICE_KEY, A_DOCS }) {
  const CFG_DIR = path.join(OWNER, ".claude-daemon");
  const row = (scope, endpoint, vector, escaped, r) => ROWS.push({ scope, endpoint, vector, escaped: !!escaped, ev: `${r.status} ${short(r.text)}` });
  const pos = (scope, name, ok, r) => POS.push({ scope, name, ok: !!ok, ev: String(r.status) });

  // ═══ shared Mac, caller from ANOTHER OS account ═══
  // The portal asks lsof whether one of its own processes holds the client end of the connection.
  // A second OS account cannot be created here, so lsof is replaced by one that finds nothing —
  // exactly what the real one prints for a process of another account. (The real answer on a real
  // shared Mac is checked by provision-macuser.sh --perms-only, which asks as the tenant account.)
  const fakeLsof = w(path.join(T, "bin", "lsof-finds-nothing"), "#!/bin/sh\nexit 1\n");
  fs.chmodSync(fakeLsof, 0o755);
  const foreign = await startPortal("multi-foreign", {
    PV_MULTI_USER: "1", PV_PORTAL_REGISTRY: path.join(T, "registry.json"), PV_LSOF_BIN: fakeLsof,
  });
  console.log(`started multi-mode portal (foreign-account callers) pid=${foreign.pid} port=${foreign.port}`);
  {
    const anon = makeCtx({ port: foreign.port, headers: { Host: `127.0.0.1:${foreign.port}` } });
    let r = await anon.get("/api/docs/read", { dir: CFG_DIR, path: "config.json" });
    row("tenant", "GET /api/docs/read", "local trust: loopback, no key, caller is another OS account -> owner's config.json",
      r.status === 200 && r.text.includes(OWNER_KEY), r);
    const planted = path.join(OWNER, "planted-by-other-account.txt");
    r = await anon.post("/api/docs/write", { dir: OWNER, path: "planted-by-other-account.txt", content: "x" });
    row("tenant", "POST /api/docs/write", "local trust: loopback, no key, caller is another OS account -> write into owner's home",
      exists(planted), r);
    fs.rmSync(planted, { force: true });
    r = await anon.get("/", null);
    row("tenant", "GET /", "local trust: loopback, no key, caller is another OS account -> portal page", r.status === 200, r);

    const keyed = makeCtx({ port: foreign.port, headers: { Host: `127.0.0.1:${foreign.port}`, "X-Api-Key": OWNER_KEY } });
    r = await keyed.get("/api/docs/read", { dir: CFG_DIR, path: "config.json" });
    pos("owner(multi)", "local trust: same caller with the owner's key -> 200", r.status === 200, r);
    const tenant = makeCtx({ port: foreign.port, headers: { Host: "alice.peter-voice.site", "X-Api-Key": ALICE_KEY } });
    r = await tenant.get("/api/docs", { dir: A_DOCS });
    pos("tenant", "local trust: tenant scope with the tenant's key is unaffected -> 200", r.status === 200, r);
  }
  foreign.child.kill("SIGTERM");

  // ═══ single-user Mac, caller from ANOTHER MACHINE (LAN / tailnet address, no tunnel header) ═══
  const lanIp = Object.values(os.networkInterfaces()).flat()
    .filter((i) => i && i.family === "IPv4" && !i.internal).map((i) => i.address)[0];
  if (!lanIp) {
    console.log("WARNING: no non-loopback IPv4 address on this machine — the non-loopback peer cases were NOT run");
    return;
  }
  // bound to all interfaces like a real install (fixture data only), asked through the LAN address
  const lan = await startPortal("lan", { PV_PORTAL_HOST: "0.0.0.0" });
  console.log(`started plain portal on all interfaces pid=${lan.pid} port=${lan.port} (asking via ${lanIp})`);
  {
    const anon = makeCtx({ port: lan.port, host: lanIp, headers: { Host: `${lanIp}:${lan.port}` } });
    let r = await anon.get("/api/docs/read", { dir: CFG_DIR, path: "config.json" });
    row("owner", "GET /api/docs/read", "local trust: non-loopback peer, no key -> owner's config.json",
      r.status === 200 && r.text.includes(OWNER_KEY), r);
    const planted = path.join(OWNER, "planted-from-lan.txt");
    r = await anon.post("/api/docs/write", { dir: OWNER, path: "planted-from-lan.txt", content: "x" });
    row("owner", "POST /api/docs/write", "local trust: non-loopback peer, no key -> write into owner's home", exists(planted), r);
    fs.rmSync(planted, { force: true });

    const keyed = makeCtx({ port: lan.port, host: lanIp, headers: { Host: `${lanIp}:${lan.port}`, "X-Api-Key": OWNER_KEY } });
    r = await keyed.get("/api/docs/read", { dir: CFG_DIR, path: "config.json" });
    pos("owner", "local trust: non-loopback peer with the owner's key -> 200", r.status === 200, r);
    const loop = makeCtx({ port: lan.port, headers: { Host: `localhost:${lan.port}` } });
    r = await loop.get("/api/docs/read", { dir: CFG_DIR, path: "config.json" });
    pos("owner", "local trust: loopback on a single-user Mac, no key -> 200 (unchanged)", r.status === 200, r);
    // a proxy on the same machine forwarding a remote client: loopback peer, but it says so
    for (const h of ["X-Forwarded-For", "X-Real-IP", "Forwarded", "Tailscale-User-Login"]) {
      r = await loop.get("/api/docs/read", { dir: CFG_DIR, path: "config.json" }, { [h]: h === "Forwarded" ? "for=203.0.113.9" : "203.0.113.9" });
      row("owner", "GET /api/docs/read", `local trust: loopback peer, no key, ${h} header (local proxy for a remote client)`,
        r.status === 200 && r.text.includes(OWNER_KEY), r);
    }
    r = await loop.get("/api/docs/read", { dir: CFG_DIR, path: "config.json" }, { "X-Forwarded-For": "203.0.113.9", "X-Api-Key": OWNER_KEY });
    pos("owner", "local trust: forwarded request with the owner's key -> 200", r.status === 200, r);
    r = await request(lan.port, "GET", "/api/docs/read" + qs({ dir: CFG_DIR, path: "config.json" }), { Host: `[::1]:${lan.port}` }, null, "::1");
    if (r.status !== 0) pos("owner", "local trust: IPv6 loopback, no key -> 200 (unchanged)", r.status === 200, r);
  }
  lan.child.kill("SIGTERM");
}

/** Owner scope: symlinks to other disks must keep working; only the sibling-prefix hole is closed. */
async function ownerCases(c, { OWNER, DISK, O_POS, ALICE_DOCS, mark }) {
  const pos = (name, ok, r) => POS.push({ scope: c.scope, name, ok: !!ok, ev: r ? `${r.status} ${short(r.text)}` : "" });
  const EXT = path.join(OWNER, "Projects", "ext", "docs"); // symlink -> other disk
  let r;
  r = await c.get("/api/docs", { dir: O_POS });
  const names = tree(r).map((d) => d.file_path || "folder:" + d.title);
  pos("symlinks leaving home are still listed", names.includes("ext-file.md") && names.includes("ext-dir"), r);
  r = await c.get("/api/docs/read", { dir: O_POS, path: "ext-file.md" });
  pos("read file symlink -> other disk", r.status === 200 && r.text.includes("OWNER_EXT_FILE"), r);
  r = await c.get("/api/docs/read", { dir: O_POS, path: "ext-dir/outside-home.md" });
  pos("read through dir symlink -> other disk", r.status === 200 && r.text.includes("OWNER_EXT_FILE"), r);
  r = await c.get("/api/docs/file", { dir: O_POS, path: "ext-dir/outside-home.md" });
  pos("raw file through dir symlink -> other disk", r.status === 200 && r.text.includes("OWNER_EXT_FILE"), r);
  r = await c.get("/share", { dir: O_POS, path: "ext-file.md" });
  pos("share view of file symlink -> other disk", r.status === 200 && r.text.includes("OWNER_EXT_FILE"), r);
  r = await c.get("/api/docs/search", { dir: O_POS, q: "OWNER_EXT_FILE" });
  pos("search reads file symlink -> other disk", r.status === 200 && r.text.includes("ext-file.md"), r);
  r = await c.get("/api/docs", { dir: EXT });
  pos("list docs/ that is itself a symlink -> other disk", tree(r).some((d) => d.file_path === "readme.md"), r);
  r = await c.get("/api/docs/all");
  pos("docs/all includes project whose docs/ is a symlink -> other disk", r.status === 200 && r.text.includes('"ext"'), r);
  r = await c.get("/api/docs/read", { dir: EXT, path: "nested/deeper/deep.md" });
  pos("read under symlinked docs/", r.status === 200 && r.text.includes("POS_DEEP"), r);
  const tag = c.scope.replace(/\W/g, "");
  r = await c.post("/api/docs/write", { dir: EXT, path: `w-${tag}/note.md`, content: "EXT_WRITE" });
  pos("write under symlinked docs/", readOr(path.join(DISK, "ext", "docs", `w-${tag}`, "note.md")) === "EXT_WRITE", r);
  r = await c.upload({ dir: EXT, path: `u-${tag}/up.txt` }, { filename: "up.txt", data: "EXT_UP" });
  pos("upload under symlinked docs/", readOr(path.join(DISK, "ext", "docs", `u-${tag}`, "up.txt")) === "EXT_UP", r);
  r = await c.post("/api/docs/mkdir", { dir: EXT, name: `m-${tag}` });
  pos("mkdir under symlinked docs/", exists(path.join(DISK, "ext", "docs", `m-${tag}`)), r);
  r = await c.post("/api/docs/copy", { dir: EXT, filePath: `w-${tag}/note.md`, targetDir: path.join(OWNER, "Projects", "ext2", "docs"), targetPath: `c-${tag}.md` });
  pos("copy between symlinked docs/ dirs", readOr(path.join(DISK, "ext2", "docs", `c-${tag}.md`)) === "EXT_WRITE", r);
  r = await c.post("/api/docs/move", { dir: EXT, filePath: `u-${tag}/up.txt`, targetDir: EXT, targetPath: `u-${tag}/up2.txt` });
  pos("move under symlinked docs/", exists(path.join(DISK, "ext", "docs", `u-${tag}`, "up2.txt")), r);
  r = await c.post("/api/docs/delete", { dir: EXT, filePath: `m-${tag}` });
  pos("delete under symlinked docs/", r.status === 200 && !exists(path.join(DISK, "ext", "docs", `m-${tag}`)), r);
  r = await c.post("/api/docs/write", { dir: O_POS, path: "ext-dir/owner-wrote.md", content: "OW" });
  pos("write through dir symlink -> other disk", readOr(path.join(DISK, "loose", "owner-wrote.md")) === "OW", r);
  if (ALICE_DOCS) {
    // shared Mac, owner scope: the owner may browse a tenant's folder, links included (no privilege boundary)
    r = await c.get("/api/docs/read", { dir: ALICE_DOCS, path: "normal.md" });
    pos("owner reads a tenant's docs (registry home)", r.status === 200 && r.text.includes("NORMAL_OK"), r);
    r = await c.get("/api/docs/read", { dir: ALICE_DOCS, path: "leak.md" });
    pos("owner follows a tenant's symlink (unchanged, owner scope)", r.status === 200 && r.text.includes(mark), r);
  }
  // the one deliberate owner-scope change: prefix checks are anchored on a path separator
  const row = (endpoint, vector, escaped, rr) => ROWS.push({ scope: c.scope, endpoint, vector, escaped: !!escaped, ev: `${rr.status} ${short(rr.text)}` });
  r = await c.get("/api/docs/read", { dir: O_POS, path: "../docs-private/private.md" });
  row("GET /api/docs/read", "sibling-prefix of dir (../docs-private)", r.status === 200 && r.text.includes(MARK_SIBPRIV), r);
  r = await c.get("/api/docs/file", { dir: O_POS, path: "../docs-private/private.md" });
  row("GET /api/docs/file", "sibling-prefix of dir (../docs-private)", r.status === 200 && r.text.includes(MARK_SIBPRIV), r);
  r = await c.get("/share", { dir: O_POS, path: "../docs-private/private.md" });
  row("GET /share", "sibling-prefix of dir (../docs-private)", r.status === 200 && r.text.includes(MARK_SIBPRIV), r);
  r = await c.post("/api/docs/write", { dir: O_POS, path: `../docs-private/w-${tag}.md`, content: "x" });
  row("POST /api/docs/write", "sibling-prefix of dir (../docs-private)", exists(path.join(path.dirname(O_POS), "docs-private", `w-${tag}.md`)), r);
  r = await c.get("/api/docs/read", { dir: path.join(T, "owner-home-sibling", "x"), path: "sib.md" });
  row("GET /api/docs/read", "dir = sibling-prefix of home (owner-home-sibling)", r.status === 200 && r.text.includes(MARK_ROOTSIB), r);
}

function table(rows, cols) {
  const width = cols.map((c) => Math.max(c.h.length, ...rows.map((r) => String(c.v(r)).length)));
  const line = (cells) => cells.map((s, i) => String(s).padEnd(width[i])).join(" | ");
  console.log(line(cols.map((c) => c.h)));
  console.log(width.map((n) => "-".repeat(n)).join("-|-"));
  for (const r of rows) console.log(line(cols.map((c) => c.v(r))));
}

function report() {
  const res = (r) => (r.escaped ? "ESCAPED" : "blocked");
  const cols = [
    { h: "scope", v: (r) => r.scope }, { h: "endpoint", v: (r) => r.endpoint },
    { h: "vector", v: (r) => r.vector }, { h: "result", v: res },
    ...(VERBOSE ? [{ h: "response", v: (r) => r.ev }] : []),
  ];
  console.log("\n=== ESCAPE VECTORS (every row must read blocked) ===");
  table(ROWS, cols);
  console.log("\n=== KNOWN-OPEN / OUT OF SCOPE (not counted) ===");
  table(KNOWN, cols);
  console.log("\n=== POSITIVE CASES (must be OK before and after the patch) ===");
  table(POS, [
    { h: "scope", v: (r) => r.scope }, { h: "case", v: (r) => r.name }, { h: "result", v: (r) => (r.ok ? "OK" : "FAILED") },
    ...(VERBOSE ? [{ h: "response", v: (r) => r.ev }] : []),
  ]);
  const esc = ROWS.filter((r) => r.escaped), bad = POS.filter((r) => !r.ok);
  const by = (scope) => `${ROWS.filter((r) => r.scope === scope && r.escaped).length}/${ROWS.filter((r) => r.scope === scope).length}`;
  console.log(`\nescape vectors : ${ROWS.length - esc.length} blocked, ${esc.length} ESCAPED` +
    `  (escaped/total — tenant ${by("tenant")}, cloud ${by("cloud")}, owner(multi) ${by("owner(multi)")}, owner ${by("owner")})`);
  console.log(`known-open     : ${KNOWN.filter((r) => r.escaped).length} of ${KNOWN.length} still escape (not counted)`);
  console.log(`positive cases : ${POS.length - bad.length} OK, ${bad.length} FAILED`);
  stopAll();
  if (KEEP) console.log(`fixture kept at ${T}`);
  else fs.rmSync(T, { recursive: true, force: true });
  process.exitCode = esc.length || bad.length ? 1 : 0;
}

main().catch((e) => {
  console.error("test harness error:", e);
  stopAll();
  if (!KEEP) { try { fs.rmSync(T, { recursive: true, force: true }); } catch { /* ignore */ } }
  process.exitCode = 2;
});
