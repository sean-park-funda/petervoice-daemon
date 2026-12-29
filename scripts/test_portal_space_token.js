#!/usr/bin/env node
/**
 * Personal-space tokens (2026-12-28): a staff member opens their own folder on the company Mac, and nothing else.
 *   node scripts/test_portal_space_token.js
 * Runs one private portal on a loopback port with HOME / --config-dir in a fresh temp dir. Only that child process is killed.
 */
"use strict";
const fs = require("fs"), os = require("os"), path = require("path"), net = require("net"), crypto = require("crypto");
const { spawn, execFileSync } = require("child_process");
const T = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "pv-spc-")));
const OWNER_KEY = "fake-owner-key";
let fails = 0, child;
const check = (name, ok, detail = "") => { console.log(ok ? "PASS" : "FAIL", name, ok ? "" : String(detail).slice(0, 400)); if (!ok) fails++; };
const w = (f, d) => { fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, d); };
const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const now = () => Math.floor(Date.now() / 1000);
const sign = (claims, key) => { const h = `${b64({ alg: "HS256", typ: "JWT" })}.${b64(claims)}`; return `${h}.${crypto.createHmac("sha256", key).update(h).digest("base64url")}`; };
const derive = (raw, label = "pv-space-v1") => crypto.createHmac("sha256", raw).update(label).digest("hex");
const token = (sub, raw, claims) => sign({ sub: String(sub), iat: now(), exp: now() + 300, scope: "space", ...claims }, derive(raw));

(async () => {
  const cfg = path.join(T, ".claude-daemon"), firm = path.join(cfg, "projects", "firm", "docs");
  const kim = path.join(cfg, "members", "75"), lee = path.join(cfg, "members", "80");
  const kdocs = path.join(kim, "projects", "general", "docs"), ldocs = path.join(lee, "projects", "general", "docs");
  w(path.join(cfg, "config.json"), JSON.stringify({ api_key: OWNER_KEY, allow_shell_mode: false }));
  w(path.join(firm, "firm.md"), "COMPANY findme");
  w(path.join(kim, "files.key"), "k75"); w(path.join(lee, "files.key"), "k80");
  w(path.join(kim, "config.json"), "KEY-OF-KIM");
  w(path.join(kdocs, "메모.md"), "mine findme"); w(path.join(kdocs, "page.html"), "<script>1</script>");
  w(path.join(kim, "projects", "general", "node_modules", "x.js"), "x");
  w(path.join(ldocs, "lee.md"), "LEE findme");
  fs.symlinkSync(firm, path.join(kdocs, "link")); fs.symlinkSync(ldocs, path.join(kdocs, "lee")); fs.symlinkSync(path.join(kim, "config.json"), path.join(kdocs, "conf.md"));
  const port = await new Promise((r) => { const s = net.createServer(); s.listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => r(p)); }); });
  fs.mkdirSync(path.join(T, "tmp"));
  child = spawn(process.execPath, [process.env.PV_TEST_PORTAL || path.join(__dirname, "home-portal.js"), "--port", String(port), "--config-dir", cfg], { cwd: T, stdio: "ignore",
    env: { PATH: process.env.PATH, LANG: "en_US.UTF-8", HOME: T, TMPDIR: path.join(T, "tmp"), PV_PORTAL_HOST: "127.0.0.1", PV_API_URL: "http://127.0.0.1:9",
      PV_CLOUD_CONFIG: path.join(T, "none.json"), PV_PORTAL_REGISTRY: path.join(T, "none2.json"), NODE_PATH: path.join(__dirname, "node_modules") } });
  for (let i = 0; i < 100; i++) {
    if (await new Promise((r) => { const s = net.connect(port, "127.0.0.1"); s.on("connect", () => { s.destroy(); r(true); }); s.on("error", () => r(false)); })) break;
    await new Promise((r) => setTimeout(r, 100));
  }
  // cf-connecting-ip: as if through the tunnel, so "same Mac = owner" does not apply
  const call = async (method, url, tok, { q, body, asLocal, headers } = {}) => {
    const r = await fetch(`http://127.0.0.1:${port}${url}${q ? "?" + new URLSearchParams(q) : ""}`, { method, redirect: "manual", signal: AbortSignal.timeout(8000),
      headers: { ...(asLocal ? {} : { "cf-connecting-ip": "203.0.113.9" }), ...(tok ? { Authorization: `Bearer ${tok}` } : {}), ...(body && !(body instanceof FormData) ? { "Content-Type": "application/json" } : {}), ...headers },
      body: body ? (body instanceof FormData ? body : JSON.stringify(body)) : undefined });
    const raw = Buffer.from(await r.arrayBuffer());
    return { status: r.status, raw, text: raw.toString(), headers: r.headers };
  };
  const W = token(75, "k75", { dir: kdocs, can: "w" }), R = token(75, "k75", { dir: kdocs, can: "r" }), ALL = token(75, "k75", { all: true });
  const list = (tok, dir, o) => call("GET", "/api/docs", tok, { q: { dir }, ...o });
  const read = (tok, dir, p, o) => call("GET", "/api/docs/read", tok, { q: { dir, path: p }, ...o });

  // own folder
  const l = await list(W, kdocs);
  check("lists its own folder, without links that leave it", l.status === 200 && l.text.includes("메모") && !/"title":"(link|lee|conf)/.test(l.text), l.text);
  check("reads its own file", (await read(W, kdocs, "메모.md")).text.includes("mine findme"));
  const s = await call("GET", "/api/docs/search", W, { q: { dir: kdocs, q: "findme" } });
  check("search stays inside", s.status === 200 && s.text.includes("메모.md") && !/COMPANY|LEE/.test(s.text), s.text);
  const wr = await call("POST", "/api/docs/write", W, { body: { dir: kdocs, path: "new.md", content: "hi" } });
  const up = new FormData(); up.append("dir", kdocs); up.append("file", new Blob(["up"]), "up.txt");
  const mk = await call("POST", "/api/docs/mkdir", W, { body: { dir: kdocs, name: "folder" } });
  const upr = await call("POST", "/api/docs/upload", W, { body: up });
  const cp = await call("POST", "/api/docs/copy", W, { body: { dir: kdocs, filePath: "new.md", targetDir: kdocs, targetPath: "folder/copy.md" } });
  const mv = await call("POST", "/api/docs/move", W, { body: { dir: kdocs, filePath: "new.md", targetDir: kdocs, targetPath: "moved.md" } });
  const rm = await call("POST", "/api/docs/delete", W, { body: { dir: kdocs, filePath: "moved.md" } });
  check("write, mkdir, upload, copy, move, delete work there", [wr, mk, upr, cp, mv, rm].every((r) => r.status === 200) && fs.readFileSync(path.join(kdocs, "folder", "copy.md"), "utf-8") === "hi" && fs.existsSync(path.join(kdocs, "up.txt")) && !fs.existsSync(path.join(kdocs, "moved.md")),
    [wr, mk, upr, cp, mv, rm].map((r) => r.status + r.text.slice(0, 60)).join(" | "));
  check("a read-only token does not write", (await call("POST", "/api/docs/write", R, { body: { dir: kdocs, path: "no.md", content: "x" } })).status === 403);
  const fresh = path.join(kim, "projects", "new", "docs");
  check("a folder that does not exist yet opens empty", (await list(token(75, "k75", { dir: fresh, can: "w" }), fresh)).text === '{"documents":[]}');
  const html = await call("GET", "/api/docs/file", null, { q: { dir: kdocs, path: "page.html", token: R } });
  check("its HTML is always isolated", html.status === 200 && /sandbox/.test(html.headers.get("content-security-policy") || "") && !fs.existsSync(path.join(cfg, "staff_seen")), html.headers.get("content-security-policy"));

  // anywhere else
  const no = (r) => r.status >= 400 || (/접근 불가/.test(r.text) && !/COMPANY|LEE|KEY-OF/.test(r.text));
  for (const [name, dir] of [["the company folder", firm], ["another person's folder", ldocs], ["its own space root", kim], ["the daemon folder", cfg], ["the parent of projects by ..", path.join(kdocs, "..", "..", "..")], ["home", T], ["a link out", path.join(kdocs, "link")]]) {
    const t = token(75, "k75", { dir, can: "w" });
    const rs = [await list(t, dir), await read(t, dir, dir === firm ? "firm.md" : dir === ldocs ? "lee.md" : "config.json"), await call("GET", "/api/docs/file", t, { q: { dir, path: "config.json" } }), await call("POST", "/api/docs/write", t, { body: { dir, path: "planted.md", content: "x" } })];
    check(`closed even when the token names it: ${name}`, rs.every(no) && !fs.existsSync(path.join(dir, "planted.md")), rs.map((r) => r.status + r.text.slice(0, 80)).join(" | "));
  }
  const links = [await read(W, kdocs, "link/firm.md"), await read(W, kdocs, "lee/lee.md"), await read(W, kdocs, "conf.md"), await read(W, kdocs, "../../../config.json"), await call("POST", "/api/docs/write", W, { body: { dir: kdocs, path: "link/planted.md", content: "x" } }),
    await call("POST", "/api/docs/copy", W, { body: { dir: kdocs, filePath: "folder", targetDir: firm, targetPath: "x" } }), await list(W, firm), await list(W, path.dirname(kdocs))];
  check("links and .. do not lead out", links.every(no) && !fs.existsSync(path.join(firm, "planted.md")) && !fs.existsSync(path.join(firm, "x")), links.map((r) => r.status + r.text.slice(0, 60)).join(" | "));
  const routes = [["GET", "/"], ["GET", "/api/projects"], ["GET", "/api/system"], ["GET", "/api/sites"], ["POST", "/api/publish"], ["GET", "/share"], ["GET", "/api/git/repos"], ["GET", "/api/meetings/list"], ["GET", "/api/docs/all"], ["GET", "/api/docs/archive"]];
  const rr = await Promise.all(routes.map(([m, u]) => call(m, u, W, m === "POST" ? { body: { dir: kdocs } } : { q: { dir: kdocs } })));
  check("only the document routes", rr.every((r) => r.status === 403), rr.map((r, i) => routes[i][1] + r.status).join(" "));

  // who can make a token
  const bad = { "the company key": sign({ sub: "75", exp: now() + 300, scope: "space", dir: kdocs, can: "w" }, OWNER_KEY), "a key derived from the company key": token(75, OWNER_KEY, { dir: kdocs, can: "w" }), "another person's key": token(75, "k80", { dir: kdocs, can: "w" }),
    expired: token(75, "k75", { dir: kdocs, can: "w", exp: now() - 1 }), "too long": token(75, "k75", { dir: kdocs, can: "w", exp: now() + 7200 }), "no expiry": token(75, "k75", { dir: kdocs, can: "w", exp: undefined }), "scope member": token(75, "k75", { dir: kdocs, can: "w", scope: "member" }),
    "sub with ..": token("../80", "k80", { dir: ldocs, can: "w" }), "unknown person": token(99, "k75", { dir: kdocs, can: "w" }), "no can": token(75, "k75", { dir: kdocs }), "can as a list": token(75, "k75", { dir: kdocs, can: ["w"] }), "all but not true": token(75, "k75", { all: 1, dir: kdocs, can: "w" }) };
  for (const [name, t] of Object.entries(bad)) check(`refused: ${name}`, (await list(t, kdocs)).status === 401);
  const viaOwner = [await list(null, kdocs, { asLocal: true }), await list(OWNER_KEY, kdocs), await read(OWNER_KEY, kdocs, "메모.md"), await call("GET", "/api/docs/archive", OWNER_KEY)];
  check("the company itself still cannot open it", viaOwner.every((r) => no(r) || r.status === 404) && !viaOwner.some((r) => r.text.includes("mine")), viaOwner.map((r) => r.status + r.text.slice(0, 60)).join(" | "));
  check("the owner's own requests are unchanged", (await read(OWNER_KEY, firm, "firm.md")).text.includes("COMPANY") && (await list(null, firm, { asLocal: true })).text.includes("firm"));
  check("a space token narrows even a request from the same Mac", no(await list(W, firm, { asLocal: true })));

  // the company key signs member tokens (invited people) — it must not be able to name a space through one
  const member = (claims) => sign({ sub: "9", iat: now(), exp: now() + 300, scope: "member", dir: kdocs, can: "w", ...claims }, derive(OWNER_KEY, "pv-member-v1"));
  const root = path.join(kim, "projects");
  const forged = [await list(member({ spaceRoot: root }), kdocs), await read(member({ spaceRoot: root }), kdocs, "메모.md"), await read(member({ spaceRoot: root, links: "follow" }), kdocs, "메모.md"), await call("GET", "/api/docs/archive", member({ spaceRoot: root, all: true })),
    await call("GET", "/api/docs/archive", member({ spaceRoot: T, all: true, dir: T })), await call("POST", "/api/docs/write", member({ spaceRoot: root }), { body: { dir: kdocs, path: "forged.md", content: "x" } }),
    await call("GET", "/api/docs/file", null, { q: { token: member({ spaceRoot: root }), dir: kdocs, path: "메모.md" } })];
  check("a member token with space claims slipped in opens no space", forged.every(no) && !forged.some((r) => r.text.includes("mine")) && !fs.existsSync(path.join(kdocs, "forged.md")), forged.map((r) => r.status + r.text.slice(0, 60)).join(" | "));
  check("and still works for the company folder it names", (await read(member({ dir: firm, spaceRoot: root }), firm, "firm.md")).text.includes("COMPANY"));

  // the files are opened by one locked process per person, not by the portal itself
  const kids = () => execFileSync("/bin/ps", ["-axo", "pid=,ppid=,command="], { encoding: "utf-8" }).split("\n").map((x) => x.trim().split(/\s+/)).filter((x) => x[1] === String(child.pid) && x.includes("--config-dir"));
  check("one process for the one person who asked", kids().length === 1, kids().join("\n"));
  const kidPort = execFileSync("/usr/sbin/lsof", ["-nP", "-a", "-p", kids()[0][0], "-iTCP", "-sTCP:LISTEN", "-Fn"], { encoding: "utf-8" }).match(/n127\.0\.0\.1:(\d+)/)?.[1];
  const direct = async (tok, q) => { const r = await fetch(`http://127.0.0.1:${kidPort}/api/docs?${new URLSearchParams(q)}`, { headers: tok ? { Authorization: `Bearer ${tok}` } : {}, signal: AbortSignal.timeout(8000) }); return { status: r.status, text: await r.text() }; };
  const straight = [await direct(null, { dir: kdocs }), await direct(OWNER_KEY, { dir: kdocs }), await direct(member({}), { dir: kdocs }), await direct(token(80, "k80", { dir: ldocs, can: "w" }), { dir: ldocs })];
  check("asked directly on this Mac, that process answers only its person", !!kidPort && straight.every((r) => r.status === 401) && (await direct(W, { dir: kdocs })).status === 200, kidPort + straight.map((r) => r.status).join());

  // the person's assistant swaps a folder for a link to the company's between the check and the open
  const flip = path.join(kdocs, "flip"), a = path.join(kdocs, ".a"), swapper = spawn(process.execPath, ["-e", `
    const fs=require("fs"),[flip,a,firm]=process.argv.slice(1);fs.mkdirSync(a,{recursive:true});fs.writeFileSync(a+"/firm.md","mine");
    const hold=()=>{const t=process.hrtime.bigint()+BigInt(Math.floor(Math.random()*400000));while(process.hrtime.bigint()<t);};
    const end=Date.now()+20000;while(Date.now()<end){try{fs.renameSync(a,flip);hold();fs.renameSync(flip,a);fs.symlinkSync(firm,flip);hold();fs.unlinkSync(flip);}
      catch{try{if(fs.existsSync(a))fs.rmSync(flip,{recursive:true,force:true});else fs.renameSync(flip,a);}catch{}}}`, flip, a, firm], { stdio: "ignore" });
  const seen = { mine: 0, leaked: 0, asked: 0 };
  for (const end = Date.now() + 12_000; Date.now() < end;) {
    const rs = await Promise.all(Array.from({ length: 12 }, (_, i) => i % 3 === 0 ? call("POST", "/api/docs/write", W, { body: { dir: kdocs, path: `flip/planted${i}.md`, content: "x" } }) : i % 3 === 1 ? call("GET", "/api/docs/file", W, { q: { dir: kdocs, path: "flip/firm.md" } }) : read(W, kdocs, "flip/firm.md")).map((x) => x.catch(() => ({ text: "" }))));   // 도중에 파일이 바뀌면 연결이 끊기기도 한다
    for (const r of rs) { seen.asked++; if (r.text.includes("mine")) seen.mine++; if (r.text.includes("COMPANY")) seen.leaked++; }
  }
  swapper.kill();
  const planted = fs.readdirSync(firm).filter((n) => n !== "firm.md");
  check("a folder swapped for a link mid-request never opens the company's", seen.mine > 0 && seen.leaked === 0 && planted.length === 0, JSON.stringify(seen) + planted.join());
  console.log("     swap race:", JSON.stringify(seen));
  await new Promise((r) => setTimeout(r, 300));
  for (const p of [flip, a]) fs.rmSync(p, { recursive: true, force: true });

  // everything as one file
  const z = await call("GET", "/api/docs/archive", null, { q: { token: ALL } });
  const zip = path.join(T, "all.zip"); fs.writeFileSync(zip, z.raw);
  const names = z.status === 200 ? JSON.parse(execFileSync("python3", ["-c", "import zipfile,json,sys\nz=zipfile.ZipFile(sys.argv[1]);assert z.testzip() is None\nprint(json.dumps({i.filename:[bool(i.flag_bits&0x800),z.read(i).decode()] for i in z.infolist()}))", zip])) : {};
  check("the archive holds every project file, Korean names marked UTF-8", names["./general/docs/메모.md"]?.[0] === true && names["./general/docs/메모.md"][1] === "mine findme", Object.keys(names).join());
  check("no node_modules, no key, links stay links", z.status === 200 && !Object.keys(names).some((n) => /node_modules|files\.key|config\.json/.test(n)) && !/COMPANY|LEE findme|KEY-OF/.test(JSON.stringify(names)), JSON.stringify(names));
  check("its name", /filename\*=UTF-8''/.test(z.headers.get("content-disposition") || ""));
  const only = [await list(ALL, kdocs), await read(ALL, kdocs, "메모.md"), await call("GET", "/api/docs/file", null, { q: { token: ALL, dir: kdocs, path: "메모.md" } }), await call("POST", "/api/docs/delete", ALL, { body: { dir: kdocs, filePath: "메모.md" } }), await call("GET", "/api/docs/archive", null, { q: { token: W } }), await call("GET", "/api/docs/archive")];
  check("an archive token opens nothing else, and a folder token no archive", only.every((r) => r.status === 403 || r.status === 401), only.map((r) => r.status).join());
  check("nothing to download", (await call("GET", "/api/docs/archive", null, { q: { token: token(80, "k80", { all: true }) } })).status === 200);
  fs.rmSync(path.join(lee, "projects"), { recursive: true });
  const none = await call("GET", "/api/docs/archive", null, { q: { token: token(80, "k80", { all: true }) } });
  check("says so when there is no file", none.status === 404 && none.text.includes("없습니다"), none.text);
  // the person's assistant swaps its projects folder for a link to the company's
  fs.symlinkSync(path.join(cfg, "projects"), path.join(lee, "projects"));
  const swap = [await call("GET", "/api/docs/archive", null, { q: { token: token(80, "k80", { all: true }) } }), await list(token(80, "k80", { dir: path.join(lee, "projects", "firm", "docs"), can: "w" }), path.join(lee, "projects", "firm", "docs"))];
  check("a projects folder swapped for a link opens nothing", swap.every((r) => r.status === 401), swap.map((r) => r.status + r.text.slice(0, 60)).join(" | "));
})().catch((e) => { console.error(e); fails++; }).finally(() => {
  if (child) child.kill();
  setTimeout(() => { fs.rmSync(T, { recursive: true, force: true }); console.log(fails ? `FAILED ${fails}` : "ALL PASS"); process.exit(fails ? 1 : 0); }, 300);
});
