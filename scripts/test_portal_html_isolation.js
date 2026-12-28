#!/usr/bin/env node
/**
 * 「웹에서 보기」: on a Mac where company staff have written (<config-dir>/staff_seen), an HTML document must not act as the
 * owner on the portal's origin, and ordinary pages (scripts, browser storage, Korean text) must still work.
 * Without that file nothing changes.
 *
 *   node scripts/test_portal_html_isolation.js        (headless Chrome; no network needed)
 */
"use strict";
const fs = require("fs"), os = require("os"), path = require("path"), net = require("net");
const { spawn } = require("child_process");
const PORTAL_JS = path.resolve(process.env.PV_TEST_PORTAL_JS || path.join(__dirname, "home-portal.js"));
const CHROME = process.env.PV_TEST_CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const T = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "pv-iso-")));
const w = (f, d) => { fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, d); };
const children = [];
let fails = 0, n = 0;
const check = (name, ok, detail = "") => { console.log(ok ? "PASS" : "FAIL", name, ok ? "" : String(detail).slice(0, 500)); if (!ok) fails++; };
const freePort = () => new Promise((r) => { const s = net.createServer(); s.listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => r(p)); }); });
const dump = (url) => new Promise((resolve) => {
  const c = spawn(CHROME, ["--headless=new", "--disable-gpu", "--no-first-run", `--user-data-dir=${path.join(T, "chrome" + n++)}`, "--virtual-time-budget=4000", "--timeout=20000", "--dump-dom", url], { stdio: ["ignore", "pipe", "ignore"] });
  let out = "";
  const t = setTimeout(() => c.kill("SIGKILL"), 30000);
  c.stdout.on("data", (d) => { out += d; });
  c.on("exit", () => { clearTimeout(t); resolve(out); });
});
const page = (docs) => `<!DOCTYPE html>
<!-- <head> in a comment -->
<html lang="ko"><head><meta charset="UTF-8"><title>목업</title></head><body><p>한글 본문</p><pre id="o"></pre><script>
(async () => {
  const r = {};
  r.mode = document.compatMode;
  try { localStorage.setItem("a", "1"); localStorage.b = "2"; r.store = localStorage.getItem("a") + localStorage.b + localStorage.length + (localStorage.getItem("none") === null) + Object.keys(localStorage).join(""); localStorage.removeItem("a"); delete localStorage.b; r.store += localStorage.length; } catch (e) { r.store = "threw " + e.name; }
  try { document.cookie = "x=1"; r.cookie = document.cookie; } catch (e) { r.cookie = "threw"; }
  try { const x = await fetch("/api/docs/read?dir=" + encodeURIComponent(${JSON.stringify(docs)}) + "&path=secret.md"); r.read = await x.text(); } catch (e) { r.read = "refused"; }
  document.getElementById("o").textContent = "RESULT " + JSON.stringify(r) + " END";
})();
</script></body></html>`;

async function portal(name, seen) {
  const home = path.join(T, name), cfg = path.join(home, ".claude-daemon"), docs = path.join(cfg, "projects", "p1", "docs");
  w(path.join(cfg, "config.json"), JSON.stringify({ api_key: "k-" + name, allow_shell_mode: false }));
  w(path.join(docs, "page.html"), page(docs));
  w(path.join(docs, "bare.html"), "<b>plain</b><script>document.title='ran'</script>");
  w(path.join(docs, "secret.md"), "OWNER-ONLY");
  if (seen) w(path.join(cfg, "staff_seen"), "");
  const port = await freePort();
  children.push(spawn(process.execPath, [PORTAL_JS, "--port", String(port), "--config-dir", cfg], { cwd: T, stdio: "ignore",
    env: { PATH: process.env.PATH, LANG: "en_US.UTF-8", HOME: home, TMPDIR: path.join(T, "tmp"), PV_PORTAL_HOST: "127.0.0.1", PV_API_URL: "http://127.0.0.1:9",
      PV_CLOUD_CONFIG: path.join(T, "none.json"), PV_PORTAL_REGISTRY: path.join(T, "none2.json"), NODE_PATH: path.join(__dirname, "node_modules") } }));
  for (let i = 0; i < 100; i++) {
    if (await new Promise((r) => { const s = net.connect(port, "127.0.0.1"); s.on("connect", () => { s.destroy(); r(true); }); s.on("error", () => r(false)); })) break;
    await new Promise((r) => setTimeout(r, 100));
  }
  const url = (f, more = "") => `http://127.0.0.1:${port}/api/docs/file?dir=${encodeURIComponent(docs)}&path=${f}${more}`;
  return { docs, url };
}
const result = (html) => { try { return JSON.parse(((/RESULT (\{.*?\}) END/s.exec(html.split('id="o"')[1] || "") || [])[1] || "null").replace(/&quot;/g, '"').replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&")); } catch { return null; } };

(async () => {
  if (!fs.existsSync(CHROME)) { console.log("SKIP: Chrome not found"); return; }
  fs.mkdirSync(path.join(T, "tmp"));
  const [staff, plain] = await Promise.all([portal("staff", true), portal("plain", false)]);
  const [s, p, bare] = await Promise.all([dump(staff.url("page.html")), dump(plain.url("page.html")), dump(staff.url("bare.html"))]);
  const rs = result(s), rp = result(p);
  // the plain Mac shows that the page really can act as the owner, so the refusal on the other one means something
  check("without staff the page works as before", rp && rp.read.includes("OWNER-ONLY") && rp.store === "122trueab0", JSON.stringify(rp));
  check("with staff the page cannot read the owner's documents", rs && rs.read === "refused", JSON.stringify(rs));
  check("no cookies for that page", rs && rs.cookie === "threw", JSON.stringify(rs));
  check("browser storage still answers", rs && rs.store === "122trueab0", JSON.stringify(rs));
  check("drawn the same way, Korean intact", rs && rs.mode === "CSS1Compat" && s.includes("한글 본문") && s.includes("<title>목업</title>"), s.slice(0, 400));
  check("a page without head still runs", bare.includes("<title>ran</title>"), bare.slice(-300));
  const file = fs.readFileSync(path.join(staff.docs, "page.html"));
  const [down, same, md] = await Promise.all([fetch(staff.url("page.html", "&download=1")), fetch(plain.url("page.html")), fetch(staff.url("secret.md"))]);
  check("a download is the file itself", Buffer.from(await down.arrayBuffer()).equals(file));
  check("without staff the bytes and headers are untouched", Buffer.from(await same.arrayBuffer()).equals(fs.readFileSync(path.join(plain.docs, "page.html"))) && !same.headers.get("content-security-policy"));
  check("other files are untouched", (await md.text()) === "OWNER-ONLY" && !md.headers.get("content-security-policy"));
})().catch((e) => { console.error(e); fails++; }).finally(() => {
  for (const c of children) c.kill();
  setTimeout(() => { fs.rmSync(T, { recursive: true, force: true }); console.log(fails ? `FAILED ${fails}` : "ALL PASS"); process.exit(fails ? 1 : 0); }, 500);
});
