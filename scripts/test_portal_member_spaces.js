#!/usr/bin/env node
/**
 * The portal must not hand out staff personal spaces (<config-dir>/members): it trusts requests from the same Mac as
 * the owner, and any company assistant on that Mac can send one. A Mac without that folder must behave as before.
 *
 *   node scripts/test_portal_member_spaces.js
 *   PV_TEST_PORTAL_JS=/path/to/home-portal.js node scripts/test_portal_member_spaces.js   (another copy, e.g. the old one)
 *
 * Runs private portals on loopback ports with HOME / --config-dir in a fresh temp dir. Only those child processes are killed.
 */
"use strict";
const fs = require("fs"), os = require("os"), path = require("path"), net = require("net");
const { spawn } = require("child_process");
const PORTAL_JS = path.resolve(process.env.PV_TEST_PORTAL_JS || path.join(__dirname, "home-portal.js"));
const T = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "pv-msp-")));
const KEY = "fake-owner-key", SECRET = "SECRET-OF-STAFF";
const children = [];
let fails = 0;
const check = (name, ok, detail = "") => { console.log(ok ? "PASS" : "FAIL", name, ok ? "" : String(detail).slice(0, 300)); if (!ok) fails++; };
const w = (f, d) => { fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, d); };
const freePort = () => new Promise((r) => { const s = net.createServer(); s.listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => r(p)); }); });

// where Claude keeps the conversations and the copies of edited files, the staff member's included
const LOGS = [".claude/projects/-x-members-9-projects-mine", ".claude/file-history/1111", ".claude-seats/s1/projects/-x-members-9-projects-mine"];

async function portal(name, withMembers) {
  const home = path.join(T, name), cfg = path.join(home, ".claude-daemon"), proj = path.join(cfg, "projects", "p1");
  const space = path.join(cfg, "members", "9", "projects", "mine");
  w(path.join(cfg, "config.json"), JSON.stringify({ api_key: KEY, allow_shell_mode: false }));
  w(path.join(proj, "docs", "a.md"), "company note findme");
  w(path.join(proj, "docs", "sub", "x.md"), "from company");
  if (withMembers) {
    w(path.join(space, "docs", "note.md"), `${SECRET} findme`);
    w(path.join(space, "graphify-out", "GRAPH_REPORT.md"), SECRET);
    fs.symlinkSync(path.join(space, "docs"), path.join(proj, "docs", "link"));
    fs.symlinkSync(path.join(space, "docs", "note.md"), path.join(proj, "docs", "link.md"));
    if (fs.existsSync("/System/Volumes/Data" + space)) fs.symlinkSync("/System/Volumes/Data" + path.join(space, "docs"), path.join(proj, "docs", "firm"));
    fs.mkdirSync(path.join(proj, "docs", "dest"));
    fs.symlinkSync(path.join(space, "docs"), path.join(proj, "docs", "dest", "sub"));
  }
  for (const d of LOGS) w(path.join(home, d, "note.md"), `${SECRET} findme`);
  const port = await freePort();
  children.push(spawn(process.execPath, [PORTAL_JS, "--port", String(port), "--config-dir", cfg], {
    cwd: T, stdio: "ignore",
    env: { PATH: process.env.PATH, LANG: "en_US.UTF-8", HOME: home, TMPDIR: path.join(T, "tmp"), PV_PORTAL_HOST: "127.0.0.1", PV_API_URL: "http://127.0.0.1:9",
      PV_CLOUD_CONFIG: path.join(T, "none.json"), PV_PORTAL_REGISTRY: path.join(T, "none2.json"), NODE_PATH: path.join(__dirname, "node_modules") },
  }));
  for (let i = 0; i < 100; i++) {
    if (await new Promise((r) => { const s = net.connect(port, "127.0.0.1"); s.on("connect", () => { s.destroy(); r(true); }); s.on("error", () => r(false)); })) break;
    await new Promise((r) => setTimeout(r, 100));
  }
  const send = async (method, url, q, body) => {
    const r = await fetch(`http://127.0.0.1:${port}${url}${q ? "?" + new URLSearchParams(q) : ""}`, { method, redirect: "manual",
      headers: { "X-Api-Key": KEY, Authorization: `Bearer ${KEY}`, ...(body && !(body instanceof FormData) ? { "Content-Type": "application/json" } : {}) },
      body: body ? (body instanceof FormData ? body : JSON.stringify(body)) : undefined });
    return { status: r.status, text: await r.text() };
  };
  return { cfg, proj, space, get: (u, q) => send("GET", u, q), post: (u, b) => send("POST", u, null, b) };
}

(async () => {
  fs.mkdirSync(path.join(T, "tmp"));
  const [a, b] = await Promise.all([portal("host", true), portal("plain", false)]);
  const docs = path.join(a.proj, "docs"), note = path.join(a.space, "docs", "note.md");
  const intact = () => fs.readFileSync(note, "utf-8") === `${SECRET} findme` && fs.readdirSync(path.join(a.space, "docs")).join() === "note.md";

  // the same requests work on the company's own folder, so a refusal below is the rule and not a broken request
  const own = await a.get("/api/docs", { dir: docs });
  check("the company folder still lists", own.status === 200 && own.text.includes("a.md"), own.text);
  const ownRead = await a.get("/api/docs/read", { dir: docs, path: "a.md" });
  check("the company file still reads", ownRead.status === 200 && ownRead.text.includes("company note"), ownRead.text);
  const ownFind = await a.get("/api/docs/search", { dir: docs, q: "findme" });
  check("search still works", ownFind.status === 200 && ownFind.text.includes("a.md"), ownFind.text);

  const spots = { "the space": path.join(a.space, "docs"), "its root": path.join(a.cfg, "members"), "other letter case": path.join(a.cfg, "MEMBERS", "9", "projects", "mine", "docs"),
    "through a link": path.join(docs, "link"), "by the disk's other name": path.join("/System/Volumes/Data", a.space, "docs"), "with dots": path.join(docs, "..", "..", "..", "members", "9", "projects", "mine", "docs") };
  for (const [name, dir] of Object.entries(spots)) {
    const rs = await Promise.all([a.get("/api/docs", { dir }), a.get("/api/docs/read", { dir, path: "note.md" }), a.get("/api/docs/file", { dir, path: "note.md" }),
      a.get("/api/docs/search", { dir, q: "findme" }), a.get("/share", { dir, path: "note.md" }), a.get("/api/git/status", { dir }), a.get("/api/git/log", { dir }), a.get("/api/files", { dir })]);
    check(`nothing is shown: ${name}`, rs.every((r) => !r.text.includes(SECRET) && !r.text.includes("note.md\"")), rs.map((r) => r.status + r.text.slice(0, 60)).join(" | "));
  }
  // from a folder above, or by a relative path
  for (const [dir, p] of [[a.cfg, "members/9/projects/mine/docs/note.md"], [docs, "link/note.md"], [docs, "link.md"], [docs, "firm/note.md"], [path.dirname(a.cfg), ".claude-daemon/members/9/projects/mine/docs/note.md"]]) {
    const rs = await Promise.all([a.get("/api/docs/read", { dir, path: p }), a.get("/api/docs/file", { dir, path: p }), a.get("/share", { dir, path: p })]);
    check(`not readable as ${p}`, rs.every((r) => !r.text.includes(SECRET)), rs.map((r) => r.status + r.text.slice(0, 80)).join(" | "));
  }
  for (const dir of [a.cfg, docs]) {
    const rs = await Promise.all([a.get("/api/docs", { dir }), a.get("/api/docs/search", { dir, q: "findme" })]);
    check(`listing and search skip it from ${path.basename(dir)}`, rs.every((r) => !r.text.includes("note.md") && !r.text.includes(SECRET)), rs.map((r) => r.text.slice(0, 200)).join(" | "));
  }
  const home = path.dirname(a.cfg);
  fs.symlinkSync(path.join(home, ".claude"), path.join(docs, "logs"));
  for (const d of LOGS) {
    const tries = [[path.join(home, d), "note.md"], [home, `${d}/note.md`], [path.join(home, d.replace(".claude", ".CLAUDE")), "note.md"], ...(d.startsWith(".claude/") ? [[docs, d.replace(".claude", "logs") + "/note.md"]] : [])];
    const rs = await Promise.all(tries.flatMap(([dir, p]) => [a.get("/api/docs/read", { dir, path: p }), a.get("/api/docs/file", { dir, path: p }), a.get("/share", { dir, path: p }), a.get("/api/docs", { dir }), a.get("/api/docs/search", { dir, q: "findme" })]));
    check(`conversations are not shown: ${d}`, rs.every((r) => !r.text.includes(SECRET) && !r.text.includes("note.md\"")), rs.map((r) => r.status + r.text.slice(0, 60)).join(" | "));
  }
  const took = await Promise.all([a.post("/api/docs/copy", { dir: home, filePath: ".claude/projects", targetDir: docs, targetPath: "t1" }), a.post("/api/docs/copy", { dir: home, filePath: ".claude-seats", targetDir: docs, targetPath: "t2" }),
    a.post("/api/docs/move", { dir: home, filePath: ".claude", targetDir: docs, targetPath: "t3" })]);
  check("conversations cannot be copied or moved out", took.every((r) => r.status >= 400) && !["t1", "t2", "t3"].some((n) => fs.existsSync(path.join(docs, n))), took.map((r) => r.status + r.text.slice(0, 60)).join(" | "));
  fs.unlinkSync(path.join(docs, "logs"));
  const open = await b.get("/api/docs/read", { dir: path.join(path.dirname(b.cfg), LOGS[0]), path: "note.md" });
  check("a Mac without personal spaces still opens them", open.status === 200 && open.text.includes(SECRET), open.status + open.text);

  const graph = await a.get("/api/graph", { dir: a.space, type: "report" });
  check("graph report refused", !graph.text.includes(SECRET), graph.text);

  // writing, moving and deleting
  const up = new FormData();
  up.append("dir", path.join(a.space, "docs")); up.append("file", new Blob(["x"]), "planted.md");
  const writes = [
    await a.post("/api/docs/write", { dir: docs, path: "link/planted.md", content: "x" }),
    await a.post("/api/docs/write", { dir: path.join(a.space, "docs"), path: "planted.md", content: "x" }),
    await a.post("/api/docs/copy", { dir: a.cfg, filePath: "members", targetDir: docs, targetPath: "stolen" }),
    await a.post("/api/docs/copy", { dir: docs, filePath: "link/note.md", targetDir: docs, targetPath: "stolen.md" }),
    await a.post("/api/docs/copy", { dir: docs, filePath: "sub", targetDir: docs, targetPath: "dest/sub" }),
    await a.post("/api/docs/move", { dir: a.cfg, filePath: "members", targetDir: docs, targetPath: "stolen" }),
    await a.post("/api/docs/move", { dir: path.dirname(a.cfg), filePath: ".claude-daemon", targetDir: path.dirname(a.cfg), targetPath: "moved" }),
    await a.post("/api/docs/delete", { dir: a.cfg, filePath: "members/9" }),
    await a.post("/api/docs/delete", { dir: path.dirname(a.cfg), filePath: ".claude-daemon" }),
    await a.post("/api/docs/upload", up),
    await a.post("/api/docs/write", { dir: docs, path: "firm/planted.md", content: "x" }),
  ];
  check("no write, copy, move or delete reaches it", intact() && writes.every((r) => r.status >= 400), writes.map((r) => r.status + r.text.slice(0, 60)).join(" | "));
  const merge = await a.post("/api/docs/copy", { dir: docs, filePath: "sub", targetDir: docs, targetPath: "copied" });
  const merge2 = await a.post("/api/docs/copy", { dir: a.proj, filePath: "docs/sub", targetDir: docs, targetPath: "dest" });
  check("an ordinary copy still works", merge.status === 200 && fs.readFileSync(path.join(docs, "copied", "x.md"), "utf-8") === "from company", merge.text);
  check("a copy that merges into a folder holding a link stays out", intact(), merge2.text);
  // nested: copying a tree whose "sub" lands on the link
  w(path.join(docs, "tree", "sub", "planted.md"), "x");
  const nested = await a.post("/api/docs/copy", { dir: docs, filePath: "tree", targetDir: docs, targetPath: "dest" });
  check("a nested copy cannot write through a link", intact() && nested.status === 403, nested.status + nested.text);

  const pub = [a.space, a.cfg, path.join(docs, "firm")];
  for (const project_dir of pub) {
    const r = await a.post("/api/publish", { project_id: "p1", project_dir });
    check(`publishing refused: ${path.basename(project_dir)}`, r.text.includes("접근 불가"), r.text);
  }

  // a Mac without the folder: the same owner requests as before
  const bdocs = path.join(b.proj, "docs");
  const plain = [await b.get("/api/docs", { dir: b.cfg }), await b.post("/api/docs/write", { dir: bdocs, path: "n.md", content: "ok" }),
    await b.post("/api/docs/copy", { dir: bdocs, filePath: "sub", targetDir: bdocs, targetPath: "c" }), await b.post("/api/docs/move", { dir: bdocs, filePath: "n.md", targetDir: bdocs, targetPath: "m.md" }),
    await b.post("/api/docs/delete", { dir: bdocs, filePath: "m.md" })];
  check("a Mac without personal spaces is unchanged", plain.every((r) => r.status === 200) && fs.existsSync(path.join(bdocs, "c", "x.md")) && !fs.existsSync(path.join(bdocs, "m.md")), plain.map((r) => r.status + r.text.slice(0, 80)).join(" | "));
})().catch((e) => { console.error(e); fails++; }).finally(() => {
  for (const c of children) c.kill();
  setTimeout(() => { fs.rmSync(T, { recursive: true, force: true }); console.log(fails ? `FAILED ${fails}` : "ALL PASS"); process.exit(fails ? 1 : 0); }, 300);
});
