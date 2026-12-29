#!/usr/bin/env node
/**
 * /share viewer: a document written by someone other than the owner must not run script on the portal's origin
 * (that origin holds the owner's session cookie), and ordinary documents must still render.
 *
 *   node scripts/test_portal_share_page.js
 *   PV_TEST_PORTAL_JS=/path/to/home-portal.js node scripts/test_portal_share_page.js   (another copy, e.g. the old one)
 *
 * Runs a private portal on a loopback port with HOME / --config-dir in a fresh temp dir and reads the page with
 * headless Chrome. Needs network for the CDN scripts. Only the child processes started here are killed.
 */
"use strict";
const fs = require("fs"), os = require("os"), path = require("path"), net = require("net"), crypto = require("crypto");
const { spawn } = require("child_process");
const PORTAL_JS = path.resolve(process.env.PV_TEST_PORTAL_JS || path.join(__dirname, "home-portal.js"));
const CHROME = process.env.PV_TEST_CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const T = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "pv-share-")));
const HOME = path.join(T, "home"), KEY = "fake-key-" + crypto.randomBytes(4).toString("hex");
const DOCS = path.join(HOME, ".claude-daemon", "projects", "p1", "docs");
const w = (f, d) => { fs.mkdirSync(path.dirname(f), { recursive: true }); fs.writeFileSync(f, d); };
let fails = 0, child;
const check = (name, ok, detail = "") => { console.log(ok ? "PASS" : "FAIL", name, ok ? "" : detail); if (!ok) fails++; };
const jwt = (p) => {
  const b = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  const head = `${b({ alg: "HS256", typ: "JWT" })}.${b(p)}`;
  return `${head}.${crypto.createHmac("sha256", KEY).update(head).digest("base64url")}`;
};
const freePort = () => new Promise((r) => { const s = net.createServer(); s.listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => r(p)); }); });
const dump = (url, n) => new Promise((resolve) => {
  const c = spawn(CHROME, ["--headless=new", "--disable-gpu", "--no-first-run", `--user-data-dir=${path.join(T, "chrome" + n)}`,
    "--virtual-time-budget=8000", "--timeout=25000", "--dump-dom", url], { stdio: ["ignore", "pipe", "ignore"] });
  let out = "";
  const t = setTimeout(() => c.kill("SIGKILL"), 40000);
  c.stdout.on("data", (d) => { out += d; });
  c.on("exit", () => { clearTimeout(t); resolve(out); });
});

const EVIL = `# 제목 살아 있음

<script>document.title='PWNED'</script>
<img src="x" onerror="document.title='PWNED'">
<svg onload="document.title='PWNED'"></svg>
<iframe srcdoc="<script>parent.document.title='PWNED'</script>"></iframe>
<a id="js" href="javascript:document.title='PWNED'">누르지 마세요</a>
<form action="/api/docs/delete" method="post"><button>go</button></form>
<img id="csrf" src="/api/auth/sessions/clear?x=1">
<style>body{display:none}</style>

\`\`\`mermaid
graph TD; A["<img src=x onerror=document.title='PWNED'>"]-->B
\`\`\`
`;
const GOOD = `# 정산 보고

| 항목 | 금액 |
|---|---|
| 합계 | 1,200원 |

- [x] 끝난 일

**굵게** [다른 문서](other.md) [바깥](https://example.com/)

![그림](pic.png)

\`\`\`js
const a = 1 < 2;
\`\`\`

\`\`\`mermaid
graph TD; 시작-->끝
\`\`\`
`;

(async () => {
  if (!fs.existsSync(CHROME)) { console.log("SKIP: Chrome not found"); return; }
  w(path.join(HOME, ".claude-daemon", "config.json"), JSON.stringify({ api_key: KEY, allow_shell_mode: false }));
  w(path.join(DOCS, "evil.md"), EVIL);
  w(path.join(DOCS, "good.md"), GOOD);
  w(path.join(DOCS, "code.html"), "<b>a & b</b><script>document.title='PWNED'</script>");
  w(path.join(DOCS, "pic.png"), Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==", "base64"));
  fs.mkdirSync(path.join(T, "tmp"));
  const port = await freePort();
  child = spawn(process.execPath, [PORTAL_JS, "--port", String(port), "--config-dir", path.join(HOME, ".claude-daemon")], {
    cwd: T, stdio: "ignore",
    env: { PATH: process.env.PATH, LANG: "en_US.UTF-8", HOME, TMPDIR: path.join(T, "tmp"), PV_PORTAL_HOST: "127.0.0.1", PV_API_URL: "http://127.0.0.1:9",
      PV_CLOUD_CONFIG: path.join(T, "none.json"), PV_PORTAL_REGISTRY: path.join(T, "none2.json"), NODE_PATH: path.join(__dirname, "node_modules") },
  });
  for (let i = 0; i < 100; i++) {
    const ok = await new Promise((r) => { const s = net.connect(port, "127.0.0.1"); s.on("connect", () => { s.destroy(); r(true); }); s.on("error", () => r(false)); });
    if (ok) break;
    await new Promise((r) => setTimeout(r, 100));
  }
  const token = jwt({ sub: "1", scope: "share", dir: DOCS, exp: Math.floor(Date.now() / 1000) + 600 });
  const url = (f) => `http://127.0.0.1:${port}/share?dir=${encodeURIComponent(DOCS)}&path=${f}&token=${token}`;
  const head = await fetch(url("evil.md"));
  check("responds 200 with a script policy", head.status === 200 && /script-src 'nonce-[^']+' 'strict-dynamic'/.test(head.headers.get("content-security-policy") || ""), String(head.status));
  const [evil, good, code] = await Promise.all([dump(url("evil.md"), 1), dump(url("good.md"), 2), dump(url("code.html"), 3)]);
  const titleOf = (h) => (h.match(/<title>([^<]*)/) || [])[1] || "";
  const body = (h) => (h.split('id="md"')[1] || "").split("<script")[0];
  check("the document's script never ran", titleOf(evil).startsWith("evil") && titleOf(code).startsWith("code"), `${titleOf(evil)} / ${titleOf(code)}`);
  check("the rest of that document is still shown", body(evil).includes("제목 살아 있음"), evil.slice(0, 200));
  for (const bad of ["onerror", "onload", "javascript:", "<iframe", "<form", "<button", "/api/auth/sessions/clear", "display:none"]) {
    check(`removed: ${bad}`, body(evil).length > 0 && !body(evil).toLowerCase().includes(bad), body(evil).slice(0, 600));
  }
  const g = body(good);
  check("table, checkbox, bold and code render", /<table>[\s\S]*1,200원/.test(g) && /type="checkbox"/.test(g) && g.includes("<strong>굵게</strong>") && g.includes("1 &lt; 2"), g.slice(0, 600));
  check("the picture still loads from the document folder", /<img[^>]+src="\/api\/docs\/file\?dir=[^"]+pic\.png[^"]*token=/.test(g), g.slice(0, 900));
  check("links to other documents and outside sites stay", /href="\/share\?dir=[^"]+other\.md/.test(g) && g.includes('href="https://example.com/"'), g.slice(0, 900));
  check("the diagram is drawn", /class="mermaid"[\s\S]*<svg/.test(good), g.slice(-400));
  check("source files show characters as written", code.includes("a &amp; b") && !code.includes("&amp;amp;") && !code.includes("&amp;lt;"), code.slice(-900));
})().catch((e) => { console.error(e); fails++; }).finally(() => {
  if (child) child.kill();
  setTimeout(() => { try { fs.rmSync(T, { recursive: true, force: true }); } catch {} console.log(fails ? `${fails} FAILED` : "ALL PASS"); process.exit(fails ? 1 : 0); }, 600);
});
