#!/usr/bin/env node
/**
 * PeterVoice Home Portal — 유저 맥미니 대시보드
 * 경량 웹서버 (순수 Node.js, 외부 의존성 없음)
 *
 * Usage: node home-portal.js [--port 3000] [--config-dir ~/.claude-daemon]
 */

const http = require("http");
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");
const os = require("os");
const { execSync, spawnSync, spawn, execFile } = require("child_process");

// 전역 안전망 — 요청 하나의 미처리 예외가 포탈 전체(멀티테넌트 공용)를 죽이지 않게 한다.
// 2026-09-04 실측: 디렉토리 경로 요청의 ReadStream EISDIR 크래시로 전 유저 문서탭·인라인
// 미디어가 중단됐다. launchd가 되살려도 크래시 창마다 요청이 전멸하므로 생존이 우선.
process.on("uncaughtException", (e) => {
  console.error(`[fatal-survived] ${new Date().toISOString()} uncaughtException:`, e && e.stack || e);
});
process.on("unhandledRejection", (e) => {
  console.error(`[fatal-survived] ${new Date().toISOString()} unhandledRejection:`, e && e.stack || e);
});

// 직원 개인 공간의 문서만 내주는 하위 프로세스인가(값 = 그 사람의 번호). 막이(sandbox-exec) 안에서 돈다 — serveSpace 참고.
// 이때는 문서 말고는 아무것도 켜지 않는다: 회의 · 터미널 · 비밀값 · 세션 · 설치.
const SPACE_ONLY = process.env.PV_SPACE_ONLY || "";

// ─── Meeting mode (modular) ──────────────────────────
let meetingStore = null, processMeeting = null, processLiveMeeting = null, meetingLabel = null, meetingSweep = null, meetingAutoMinutes = null;
if (!SPACE_ONLY) try {
  const MDIR = path.join(path.dirname(__filename), "meeting");
  meetingStore = require(path.join(MDIR, "meeting-store"));
  ({ processMeeting, processLiveMeeting, labelMeeting: meetingLabel, sweepStuckMeetings: meetingSweep,
    autoTriggerPendingMinutes: meetingAutoMinutes } = require(path.join(MDIR, "processor")));
} catch (e) {
  console.warn("[meeting] module not available:", e.message);
}

// ─── Terminal (WebSocket + node-pty) ─────────────────
let ptyModule = null;
let WebSocketServer = null;
let WSClient = null; // CDP 브라우저 인계용 WebSocket 클라이언트
// node-pty(네이티브, 터미널용)와 ws(순수 JS)는 따로 로드한다 —
// 한 블록에 묶으면 node-pty 빌드 실패가 ws(브라우저 인계)까지 죽인다 (뉴넥스에서 실측)
if (!SPACE_ONLY) try {
  ptyModule = require(path.join(path.dirname(__filename), "node_modules/@homebridge/node-pty-prebuilt-multiarch"));
} catch (e) {
  console.warn("[terminal] node-pty not available:", e.message);
}
if (!SPACE_ONLY) try {
  const wsMod = require(path.join(path.dirname(__filename), "node_modules/ws"));
  WebSocketServer = wsMod.WebSocketServer;
  WSClient = wsMod.WebSocket;
} catch (e) {
  console.warn("[terminal] ws not available:", e.message);
}

// ─── Config ──────────────────────────────────────────
const args = process.argv.slice(2);
const PORT = parseInt(getArg("--port") || "3000");
const CONFIG_DIR = getArg("--config-dir") || path.join(os.homedir(), ".claude-daemon");
const SITES_FILE = path.join(os.homedir(), ".petervoice-sites", "sites.json");
// 프로젝트 디렉토리: 두 곳 모두 탐색 (기존 ~/Projects + 신규 ~/.claude-daemon/projects/)
const PROJECTS_DIRS = [
  path.join(os.homedir(), "Projects"),
  path.join(CONFIG_DIR, "projects"),
].filter(d => fs.existsSync(d));

function getArg(name) {
  const idx = args.indexOf(name);
  return idx !== -1 && args[idx + 1] ? args[idx + 1] : null;
}

// ─── Load synced secrets (~/.claude-daemon/.env.secrets) into process.env ───
// The daemon syncs Supabase secrets to this file, but the home-portal launchd
// process only inherits PATH. Load them so features like meeting-mode STT work.
function loadSecretsEnv() {
  const secretsFile = path.join(CONFIG_DIR, ".env.secrets");
  try {
    const text = fs.readFileSync(secretsFile, "utf-8");
    for (const line of text.split("\n")) {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith("#")) continue;
      const eq = trimmed.indexOf("=");
      if (eq <= 0) continue;
      const key = trimmed.slice(0, eq).trim();
      let val = trimmed.slice(eq + 1).trim();
      if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
        val = val.slice(1, -1);
      }
      if (!(key in process.env)) process.env[key] = val;
    }
  } catch { /* file may not exist yet */ }
}
if (!SPACE_ONLY) loadSecretsEnv();

// ─── Ensure ffmpeg (meeting mode: container remux so Soniox gets a duration) ───
// Non-blocking: installs in the background via brew if ffmpeg is missing.
function ensureFfmpeg() {
  const paths = ["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"];
  if (paths.some((p) => { try { return fs.existsSync(p); } catch { return false; } })) return;
  try {
    const which = spawnSync("which", ["ffmpeg"], { encoding: "utf-8" });
    if (which.status === 0 && which.stdout.trim()) return;
  } catch { /* ignore */ }
  const brew = ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"].find((b) => {
    try { return fs.existsSync(b); } catch { return false; }
  });
  if (!brew) { console.warn("[ffmpeg] missing and brew not found — meeting transcription may fail"); return; }
  console.log("[ffmpeg] not found — installing via brew in background...");
  const child = spawn(brew, ["install", "ffmpeg"], {
    env: { ...process.env, HOMEBREW_NO_AUTO_UPDATE: "1" },
    detached: true, stdio: "ignore",
  });
  child.on("exit", (code) => console.log(`[ffmpeg] brew install exited ${code}`));
  child.unref();
}
if (!SPACE_ONLY) try { ensureFfmpeg(); } catch (e) { console.warn("[ffmpeg] ensure failed:", e.message); }

function loadConfig() {
  try {
    return JSON.parse(fs.readFileSync(path.join(CONFIG_DIR, "config.json"), "utf-8"));
  } catch { return {}; }
}

// ─── Stuck-meeting sweep ─────────────────────────────
// A restart of this process (AutoUpdater does it whenever meeting code changes)
// kills in-flight transcriptions, leaving meetings stuck in "processing".
// Sweep shortly after boot and periodically to retry or fall back.
// 중단된 업로드가 남긴 임시 청크(.part/.state) 청소 — 24h 지난 것만
function cleanStaleMeetingParts() {
  try {
    const dir = path.join(os.tmpdir(), "pv-meeting-chunks");
    if (!fs.existsSync(dir)) return;
    const cutoff = Date.now() - 24 * 60 * 60 * 1000;
    for (const f of fs.readdirSync(dir)) {
      const p = path.join(dir, f);
      try { if (fs.statSync(p).mtimeMs < cutoff) fs.unlinkSync(p); } catch { /* ignore */ }
    }
  } catch { /* ignore */ }
}

// 스윕/자동회의록 공통 실행기: 셀프호스트는 CONFIG_DIR 1건, 클라우드는 유저별
// (<usersRoot>/<uid>) 반복 — 회의록 트리거가 그 유저의 api_key 로 나가야 한다.
async function forEachMeetingBase(fn) {
  for (const t of meetingSweepTargets()) {
    const config = t.uid
      ? { api_url: cloudApiUrl(), api_key: await cloudUserApiKey(t.uid) }
      : loadConfig();
    await Promise.resolve(fn(t.configDir, config))
      .catch((e) => console.warn(`[meeting] base ${t.uid || "local"} failed:`, e.message));
  }
}

if (meetingSweep) {
  const runSweep = () => {
    cleanStaleMeetingParts();
    forEachMeetingBase((configDir, config) => meetingSweep({ configDir, config, log: (m) => console.log(m) }))
      .catch((e) => console.warn("[meeting] sweep failed:", e.message));
  };
  setTimeout(runSweep, 60 * 1000);
  setInterval(runSweep, 6 * 60 * 60 * 1000);
}

// 라벨 미입력 회의 자동 회의록: 전사 후 10분 내 이름 입력이 없으면 화자N으로라도
// 회의록을 트리거한다 — 탭을 닫아버린 회의가 회의록 없이 방치되는 구멍 방지.
if (meetingAutoMinutes) {
  const runAutoMinutes = () => {
    forEachMeetingBase((configDir, config) => meetingAutoMinutes({ configDir, config, log: (m) => console.log(m) }))
      .catch((e) => console.warn("[meeting] auto-minutes failed:", e.message));
  };
  setTimeout(runAutoMinutes, 2 * 60 * 1000);
  setInterval(runAutoMinutes, 5 * 60 * 1000);
}

function loadSites() {
  try {
    return JSON.parse(fs.readFileSync(SITES_FILE, "utf-8"));
  } catch { return {}; }
}

// ─── API Handlers ────────────────────────────────────

function apiSites() {
  const sites = loadSites();
  const result = Object.entries(sites).map(([id, s]) => {
    let running = false;
    try {
      const net = require("net");
      const sock = new net.Socket();
      // sync check not ideal, but simple
      running = s.status === "running";
    } catch {}
    return { id, ...s, running };
  });
  return result;
}

function apiProjects() {
  const sites = loadSites();
  const publishedDirs = new Set(Object.values(sites).map(s => s.project_dir));

  try {
    const results = [];
    const seen = new Set();
    for (const projDir of PROJECTS_DIRS) {
      if (!fs.existsSync(projDir)) continue;
      const entries = fs.readdirSync(projDir, { withFileTypes: true });
      for (const e of entries) {
        if (!e.isDirectory() || e.name.startsWith(".")) continue;
        if (seen.has(e.name)) continue;
        seen.add(e.name);

        const dir = path.join(projDir, e.name);
        let framework = "unknown";
        const pkgPath = path.join(dir, "package.json");
        const indexPath = path.join(dir, "index.html");

        if (fs.existsSync(pkgPath)) {
          try {
            const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf-8"));
            const deps = { ...pkg.dependencies, ...pkg.devDependencies };
            if (deps && deps.next) framework = "nextjs";
            else if (deps && deps.vite) framework = "vite";
            else framework = "node";
          } catch { framework = "node"; }
        } else if (fs.existsSync(indexPath)) {
          framework = "static";
        }

        const published = publishedDirs.has(dir);
        const siteEntry = published
          ? Object.entries(sites).find(([, s]) => s.project_dir === dir)
          : null;

        results.push({
          name: e.name,
          dir,
          framework,
          published,
          url: siteEntry ? siteEntry[1].url : null,
          port: siteEntry ? siteEntry[1].port : null,
        });
      }
    }
    return results;
  } catch { return []; }
}

function apiSystem() {
  const uptime = os.uptime();
  const days = Math.floor(uptime / 86400);
  const hours = Math.floor((uptime % 86400) / 3600);
  const totalMem = (os.totalmem() / 1073741824).toFixed(1);
  const freeMem = (os.freemem() / 1073741824).toFixed(1);
  const usedMem = (totalMem - freeMem).toFixed(1);

  let diskPercent = "?";
  try {
    const df = execSync("df -h / | tail -1", { encoding: "utf-8" });
    const parts = df.trim().split(/\s+/);
    diskPercent = parts[4] || "?";
  } catch {}

  let cloudflared = false;
  try {
    execSync("pgrep -f 'cloudflared.*tunnel.*run'", { encoding: "utf-8" });
    cloudflared = true;
  } catch {}

  let daemon = false;
  try {
    execSync("pgrep -f 'claude_daemon'", { encoding: "utf-8" });
    daemon = true;
  } catch {}

  let nodeVersion = "?";
  try {
    nodeVersion = process.version; // 자기 버전 확인에 프로세스를 띄울 이유가 없다
  } catch {}

  return {
    uptime: `${days}d ${hours}h`,
    disk: diskPercent,
    memory: `${usedMem}/${totalMem}GB`,
    cloudflared,
    daemon,
    nodeVersion,
    hostname: os.hostname(),
  };
}

// ─── Git API Handlers ────────────────────────────────

// ── 직원 개인 공간 = 회사 데몬 폴더의 members/ (데몬 daemon/member_spaces.py · read_guard.py) ──
// 이 포탈은 같은 맥에서 온 요청을 주인으로 믿고, 회사 비서는 누구나 그 요청을 보낼 수 있다. 비서에게 닫아 둔 폴더를
// 여기서 내주면 닫은 것이 아니므로, 회사 쪽에서는 누가 물어도 그 폴더를 읽지도 쓰지도 옮기지도 않는다. 폴더가 없는 맥은 아무것도 달라지지 않는다.
// 여는 길은 하나 — 직원 본인이 웹에서 받은 개인 공간 토큰(verifySpaceJwt)이고, 그것으로는 자기 projects/ 안만 열린다(shutBySpaces).
const MEMBERS_DIR = path.join(CONFIG_DIR, "members");
/**
 * p 가 개인 공간 안인가. around = true 면 개인 공간을 품은 윗폴더도(통째로 복사 · 이동 · 삭제하는 길).
 * 이름이 아니라 폴더의 번호(dev · ino)로 본다 — 맥에서는 같은 폴더를 대소문자 · 자모 분리 · /System/Volumes/Data/… 로도 부를 수 있다.
 */
function inMemberSpaces(p, around = false) {
  const idOf = (f) => { try { const s = fs.statSync(f, { bigint: true }); return `${s.dev}:${s.ino}`; } catch { return null; } };
  if (!idOf(MEMBERS_DIR)) return fs.existsSync(MEMBERS_DIR);   // 있는데 못 읽으면 닫힌 쪽으로
  const uppers = (f) => { const out = [f]; while (path.dirname(f) !== f) out.push(f = path.dirname(f)); return out; };
  const real = realOf(p);
  if (!real) return true;   // 끊긴 바로가기 — 쓰면 어디로 갈지 모른다
  const shut = [MEMBERS_DIR, ...chatLogDirs()];
  const ids = new Set(shut.map(idOf).filter(Boolean));
  if (uppers(real).some((f) => ids.has(idOf(f)))) return true;
  const own = around ? idOf(real) : null;
  return own !== null && shut.some((d) => uppers(realOf(d) || d).some((f) => idOf(f) === own));
}

/** 클로드가 대화 기록 · 고친 파일의 사본 · 임시 파일을 두는 곳. 직원의 대화도 회사 것과 섞여 여기 쌓이고, 세션 번호로 된 이름만으로는
 *  누구 것인지 가를 수 없어 개인 공간이 있는 맥에서는 통째로 닫는다. 스킬 목록 화면은 이 길을 지나지 않는다. */
let chatLogCache = { at: 0, dirs: [] };
function chatLogDirs() {
  if (Date.now() - chatLogCache.at > 5000) {
    const home = os.homedir();
    let names = [];
    try { names = fs.readdirSync(home).filter((n) => /^\.claude(?!-daemon)/.test(n)); } catch { /* 홈을 못 읽으면 기본 자리만 */ }
    chatLogCache = { at: Date.now(), dirs: [...new Set([".claude", ...names])].map((n) => path.join(home, n)).concat(`/private/tmp/claude-${os.userInfo().uid}`) };
  }
  return chatLogCache.dirs;
}

/** 개인 공간 규칙 하나로 묶기 — scope 가 개인 공간 토큰이면 그 사람의 projects/ 안만, 아니면 개인 공간 어디도 안 된다. true = 닫힘 */
function shutBySpaces(p, scope, around = false) {
  if (scope && scope.spaceRoot) return !realInside(scope.spaceRoot, p);
  return inMemberSpaces(p, around);
}

function validateGitDir(dir) {
  // 보안: 허용된 프로젝트 디렉토리 하위만 접근 가능
  const resolved = path.resolve(dir);
  if (inMemberSpaces(resolved)) return null;
  for (const projDir of PROJECTS_DIRS) {
    if (resolved.startsWith(path.resolve(projDir))) return resolved;
  }
  // 홈 디렉토리 하위 허용 (데몬 프로젝트 등)
  if (resolved.startsWith(os.homedir())) return resolved;
  return null;
}

function apiGitRepos(dir) {
  const validated = validateGitDir(dir);
  if (!validated) return { error: "접근 불가 경로" };
  if (!fs.existsSync(validated)) return { error: "경로 없음" };

  // dir 자체가 git repo인지 확인
  if (fs.existsSync(path.join(validated, ".git"))) {
    return { repos: [gitRepoInfo(validated)] };
  }

  // 하위 디렉토리에서 git repo 탐색 (1레벨만)
  const repos = [];
  try {
    const entries = fs.readdirSync(validated, { withFileTypes: true });
    for (const e of entries) {
      if (!e.isDirectory() || e.name.startsWith(".")) continue;
      const sub = path.join(validated, e.name);
      if (fs.existsSync(path.join(sub, ".git"))) {
        repos.push(gitRepoInfo(sub));
      }
    }
  } catch {}
  return { repos };
}

function gitRepoInfo(dir) {
  let remoteUrl = "";
  let defaultBranch = "main";
  try {
    remoteUrl = execSync("git -C " + JSON.stringify(dir) + " remote get-url origin 2>/dev/null", { encoding: "utf-8" }).trim();
  } catch {}
  try {
    // HEAD가 가리키는 브랜치
    defaultBranch = execSync("git -C " + JSON.stringify(dir) + " rev-parse --abbrev-ref HEAD", { encoding: "utf-8" }).trim();
  } catch {}
  return {
    repo_name: path.basename(dir),
    local_path: dir,
    remote_url: remoteUrl || null,
    default_branch: defaultBranch,
  };
}

function apiGitBranches(dir) {
  const validated = validateGitDir(dir);
  if (!validated) return { error: "접근 불가 경로" };
  try {
    const raw = execSync("git -C " + JSON.stringify(validated) + " branch --format='%(refname:short)' 2>/dev/null", { encoding: "utf-8" });
    const branches = raw.trim().split("\n").filter(Boolean);
    let current = "";
    try {
      current = execSync("git -C " + JSON.stringify(validated) + " rev-parse --abbrev-ref HEAD", { encoding: "utf-8" }).trim();
    } catch {}
    return { branches, current };
  } catch (e) {
    return { error: "git 실행 실패: " + e.message };
  }
}

function apiGitCommits(dir, branch, limit) {
  const validated = validateGitDir(dir);
  if (!validated) return { error: "접근 불가 경로" };
  try {
    const format = '{"hash":"%H","short_hash":"%h","message":"%s","author":"%an","date":"%aI"}';
    const raw = execSync(
      `git -C ${JSON.stringify(validated)} log ${JSON.stringify(branch)} --max-count=${limit} --format='${format}' --no-merges 2>/dev/null`,
      { encoding: "utf-8", maxBuffer: 10 * 1024 * 1024 }
    );
    const commits = raw.trim().split("\n").filter(Boolean).map(line => {
      try { return JSON.parse(line); } catch { return null; }
    }).filter(Boolean);

    // 각 커밋에 stat 추가
    for (const c of commits) {
      try {
        const stat = execSync(
          `git -C ${JSON.stringify(validated)} diff-tree --no-commit-id --shortstat ${c.hash} 2>/dev/null`,
          { encoding: "utf-8" }
        ).trim();
        const fm = stat.match(/(\d+) file/);
        const am = stat.match(/(\d+) insertion/);
        const dm = stat.match(/(\d+) deletion/);
        c.files_changed = fm ? parseInt(fm[1]) : 0;
        c.additions = am ? parseInt(am[1]) : 0;
        c.deletions = dm ? parseInt(dm[1]) : 0;
      } catch {
        c.files_changed = 0;
        c.additions = 0;
        c.deletions = 0;
      }
    }
    return { commits };
  } catch (e) {
    return { error: "git 실행 실패: " + e.message };
  }
}

function apiGitDiff(dir, commit) {
  const validated = validateGitDir(dir);
  if (!validated) return { error: "접근 불가 경로" };
  try {
    // 커밋의 변경 파일 목록
    const nameStatus = execSync(
      `git -C ${JSON.stringify(validated)} diff-tree --no-commit-id -r --name-status ${JSON.stringify(commit)} 2>/dev/null`,
      { encoding: "utf-8" }
    ).trim();

    const files = nameStatus.split("\n").filter(Boolean).map(line => {
      const parts = line.split("\t");
      const statusMap = { A: "added", M: "modified", D: "deleted", R: "renamed" };
      return {
        status: statusMap[parts[0]?.[0]] || "modified",
        path: parts[parts.length - 1],
      };
    });

    // 각 파일의 diff
    const fileDiffs = [];
    for (const f of files) {
      try {
        const diff = execSync(
          `git -C ${JSON.stringify(validated)} show ${JSON.stringify(commit)} -- ${JSON.stringify(f.path)} 2>/dev/null`,
          { encoding: "utf-8", maxBuffer: 5 * 1024 * 1024 }
        );
        // diff 부분만 추출 (커밋 메타 제거)
        const diffStart = diff.indexOf("diff --git");
        const diffText = diffStart >= 0 ? diff.slice(diffStart) : diff;
        const am = diffText.match(/^\+[^+]/gm);
        const dm = diffText.match(/^-[^-]/gm);
        fileDiffs.push({
          path: f.path,
          status: f.status,
          diff_text: diffText,
          additions: am ? am.length : 0,
          deletions: dm ? dm.length : 0,
        });
      } catch {
        fileDiffs.push({ path: f.path, status: f.status, diff_text: "", additions: 0, deletions: 0 });
      }
    }
    return { file_diffs: fileDiffs };
  } catch (e) {
    return { error: "git 실행 실패: " + e.message };
  }
}

function apiGitDiffRange(dir, fromCommit, toCommit) {
  const validated = validateGitDir(dir);
  if (!validated) return { error: "접근 불가 경로" };
  try {
    const raw = execSync(
      `git -C ${JSON.stringify(validated)} diff ${JSON.stringify(fromCommit)}..${JSON.stringify(toCommit)} 2>/dev/null`,
      { encoding: "utf-8", maxBuffer: 20 * 1024 * 1024 }
    );

    // 파일별로 분리
    const fileDiffs = [];
    const parts = raw.split(/^(?=diff --git)/m);
    for (const part of parts) {
      if (!part.trim()) continue;
      const pathMatch = part.match(/^diff --git a\/(.*?) b\/(.*)/m);
      if (!pathMatch) continue;
      const filePath = pathMatch[2];
      let status = "modified";
      if (part.includes("new file mode")) status = "added";
      else if (part.includes("deleted file mode")) status = "deleted";
      else if (part.includes("rename from")) status = "renamed";
      const am = part.match(/^\+[^+]/gm);
      const dm = part.match(/^-[^-]/gm);
      fileDiffs.push({
        path: filePath,
        status,
        diff_text: part,
        additions: am ? am.length : 0,
        deletions: dm ? dm.length : 0,
      });
    }
    return { file_diffs: fileDiffs };
  } catch (e) {
    return { error: "git 실행 실패: " + e.message };
  }
}

// ─── File browsing ───────────────────────────────────

function apiBrowse(relDir) {
  // 보안: 허용된 프로젝트 디렉토리 하위만 접근 가능
  let baseDir = null;
  let targetDir = null;

  for (const projDir of PROJECTS_DIRS) {
    const base = path.resolve(projDir);
    const target = path.resolve(base, relDir || "");
    if (target.startsWith(base) && fs.existsSync(target) && fs.statSync(target).isDirectory()) {
      baseDir = base;
      targetDir = target;
      break;
    }
  }

  if (!baseDir || !targetDir || inMemberSpaces(targetDir)) {
    return { error: relDir ? "디렉토리 없음" : "접근 불가 경로" };
  }

  try {
    const entries = fs.readdirSync(targetDir, { withFileTypes: true });
    const items = entries
      .filter(e => !e.name.startsWith("."))
      .map(e => {
        const fullPath = path.join(targetDir, e.name);
        const isDir = e.isDirectory();
        const relPath = path.relative(baseDir, fullPath);
        let size = null;
        if (!isDir) {
          try { size = fs.statSync(fullPath).size; } catch {}
        }
        return {
          name: e.name,
          type: isDir ? "dir" : "file",
          path: relPath,
          size,
        };
      })
      .sort((a, b) => {
        // 폴더 먼저, 그 다음 이름순
        if (a.type !== b.type) return a.type === "dir" ? -1 : 1;
        return a.name.localeCompare(b.name);
      });

    return {
      dir: path.relative(baseDir, targetDir) || "",
      items,
    };
  } catch {
    return { error: "읽기 실패" };
  }
}

function apiLogs(projectId) {
  const logsDir = path.join(os.homedir(), ".petervoice-sites", projectId, "logs");
  const result = {};
  for (const name of ["stdout.log", "stderr.log"]) {
    const p = path.join(logsDir, name);
    try {
      const content = fs.readFileSync(p, "utf-8");
      const lines = content.split("\n");
      result[name] = lines.slice(-50).join("\n");
    } catch {
      result[name] = "";
    }
  }
  return result;
}

// ─── HTML ────────────────────────────────────────────

function renderHTML(req) {
  const config = loadConfig();
  // 타이틀용 이름: Host 헤더에서 추출 (sean.peter-voice.site → sean), 없으면 OS 유저명
  const host = req && req.headers && req.headers.host;
  const username = (host && host.includes("."))
    ? host.split(".")[0]
    : os.userInfo().username;

  return `<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>PeterVoice Home</title>
  <style>
    * { margin: 0; padding: 0; box-sizing: border-box; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
      background: #0f0f17;
      color: #e0e0e0;
      min-height: 100vh;
    }
    .container { max-width: 900px; margin: 0 auto; padding: 24px 16px; }
    h1 {
      font-size: 24px;
      font-weight: 600;
      margin-bottom: 8px;
      color: #fff;
    }
    .subtitle { color: #888; font-size: 14px; margin-bottom: 32px; }
    .section {
      background: #1a1a2e;
      border-radius: 12px;
      padding: 20px;
      margin-bottom: 20px;
    }
    .section-title {
      font-size: 14px;
      font-weight: 600;
      color: #888;
      text-transform: uppercase;
      letter-spacing: 1px;
      margin-bottom: 16px;
    }
    .site-row {
      display: flex;
      align-items: center;
      padding: 12px 0;
      border-bottom: 1px solid #2a2a3e;
    }
    .site-row:last-child { border-bottom: none; }
    .site-name { flex: 1; font-weight: 500; }
    .site-status {
      width: 8px; height: 8px;
      border-radius: 50%;
      margin-right: 12px;
    }
    .status-running { background: #4ade80; box-shadow: 0 0 6px #4ade8066; }
    .status-stopped { background: #666; }
    .site-port { color: #888; font-size: 13px; margin-right: 16px; font-family: monospace; }
    .site-link {
      color: #60a5fa;
      text-decoration: none;
      font-size: 13px;
    }
    .site-link:hover { text-decoration: underline; }
    .btn {
      padding: 6px 14px;
      border-radius: 6px;
      border: none;
      cursor: pointer;
      font-size: 12px;
      font-weight: 500;
      margin-left: 8px;
    }
    .btn-rebuild { background: #2563eb; color: #fff; }
    .btn-rebuild:hover { background: #3b82f6; }
    .btn-stop { background: #dc2626; color: #fff; }
    .btn-stop:hover { background: #ef4444; }
    .btn-publish { background: #16a34a; color: #fff; }
    .btn-publish:hover { background: #22c55e; }
    .project-row {
      display: flex;
      align-items: center;
      padding: 10px 0;
      border-bottom: 1px solid #2a2a3e;
    }
    .project-row:last-child { border-bottom: none; }
    .project-name { flex: 1; }
    .project-fw {
      background: #2a2a3e;
      color: #aaa;
      padding: 2px 8px;
      border-radius: 4px;
      font-size: 11px;
      margin-right: 12px;
    }
    .fw-nextjs { color: #fff; background: #000; }
    .fw-vite { color: #bd34fe; background: #1a1a2e; border: 1px solid #bd34fe44; }
    .fw-static { color: #f59e0b; background: #1a1a2e; border: 1px solid #f59e0b44; }
    .sys-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
      gap: 12px;
    }
    .sys-item {
      background: #12121e;
      border-radius: 8px;
      padding: 14px;
      text-align: center;
    }
    .sys-value { font-size: 20px; font-weight: 600; color: #fff; }
    .sys-label { font-size: 11px; color: #888; margin-top: 4px; }
    .indicator {
      display: inline-block;
      width: 8px; height: 8px;
      border-radius: 50%;
      margin-right: 6px;
    }
    .ind-on { background: #4ade80; }
    .ind-off { background: #ef4444; }
    .empty { color: #666; font-size: 14px; padding: 16px 0; text-align: center; }
    .logs-area {
      background: #12121e;
      border-radius: 8px;
      padding: 12px;
      font-family: monospace;
      font-size: 12px;
      max-height: 200px;
      overflow-y: auto;
      white-space: pre-wrap;
      color: #aaa;
      margin-top: 8px;
      display: none;
    }
    @media (max-width: 600px) {
      .site-port { display: none; }
      .sys-grid { grid-template-columns: repeat(2, 1fr); }
    }
  </style>
</head>
<body>
  <div class="container">
    <h1>${username}'s Mac Mini</h1>
    <div class="subtitle">PeterVoice Home Portal</div>

    <div class="section">
      <div class="section-title">Published Sites</div>
      <div id="sites-list"><div class="empty">Loading...</div></div>
    </div>

    <div class="section">
      <div class="section-title">Projects</div>
      <div id="breadcrumb" style="margin-bottom:12px;font-size:13px;"></div>
      <div id="projects-list"><div class="empty">Loading...</div></div>
    </div>

    <div class="section">
      <div class="section-title">System</div>
      <div id="system-info" class="sys-grid"><div class="empty">Loading...</div></div>
    </div>
  </div>

  <script>
    async function load() {
      // Sites
      try {
        const sites = await (await fetch("/api/sites")).json();
        const el = document.getElementById("sites-list");
        if (!sites.length) {
          el.innerHTML = '<div class="empty">No published sites</div>';
        } else {
          el.innerHTML = sites.map(s => \`
            <div class="site-row">
              <div class="site-status \${s.status === 'running' ? 'status-running' : 'status-stopped'}"></div>
              <div class="site-name">\${s.id}</div>
              <div class="site-port">:\${s.port}</div>
              \${s.url ? \`<a class="site-link" href="\${s.url}" target="_blank">\${s.hostname || s.url}</a>\` : ''}
              <button class="btn btn-rebuild" onclick="rebuild('\${s.id}')">Rebuild</button>
              <button class="btn btn-stop" onclick="unpublish('\${s.id}')">Stop</button>
            </div>
          \`).join("");
        }
      } catch {}

      // Projects — load root
      await browse("");

      // System
      try {
        const sys = await (await fetch("/api/system")).json();
        document.getElementById("system-info").innerHTML = \`
          <div class="sys-item"><div class="sys-value">\${sys.uptime}</div><div class="sys-label">Uptime</div></div>
          <div class="sys-item"><div class="sys-value">\${sys.disk}</div><div class="sys-label">Disk</div></div>
          <div class="sys-item"><div class="sys-value">\${sys.memory}</div><div class="sys-label">Memory</div></div>
          <div class="sys-item"><div class="sys-value"><span class="indicator \${sys.cloudflared ? 'ind-on' : 'ind-off'}"></span>\${sys.cloudflared ? 'ON' : 'OFF'}</div><div class="sys-label">cloudflared</div></div>
          <div class="sys-item"><div class="sys-value"><span class="indicator \${sys.daemon ? 'ind-on' : 'ind-off'}"></span>\${sys.daemon ? 'ON' : 'OFF'}</div><div class="sys-label">Daemon</div></div>
          <div class="sys-item"><div class="sys-value">\${sys.nodeVersion}</div><div class="sys-label">Node.js</div></div>
        \`;
      } catch {}
    }

    let currentBrowseDir = "";

    async function browse(dir) {
      currentBrowseDir = dir;
      try {
        const data = await (await fetch("/api/browse?dir=" + encodeURIComponent(dir))).json();
        if (data.error) { document.getElementById("projects-list").innerHTML = '<div class="empty">' + data.error + '</div>'; return; }

        // Breadcrumb
        const bc = document.getElementById("breadcrumb");
        const parts = data.dir ? data.dir.split("/") : [];
        let bcHTML = '<a href="#" onclick="browse(\\'\\');return false" style="color:#60a5fa;text-decoration:none">~/Projects</a>';
        let accum = "";
        parts.forEach(p => {
          accum = accum ? accum + "/" + p : p;
          const escaped = accum.replace(/'/g, "\\\\'");
          bcHTML += ' / <a href="#" onclick="browse(\\'' + escaped + '\\');return false" style="color:#60a5fa;text-decoration:none">' + p + '</a>';
        });
        bc.innerHTML = bcHTML;

        // List
        const el = document.getElementById("projects-list");
        if (!data.items.length) {
          el.innerHTML = '<div class="empty">빈 폴더</div>';
          return;
        }

        // 퍼블리시 정보 (루트만)
        let publishedMap = {};
        if (!dir) {
          try {
            const projects = await (await fetch("/api/projects")).json();
            projects.forEach(p => { publishedMap[p.name] = p; });
          } catch {}
        }

        el.innerHTML = data.items.map(item => {
          if (item.type === "dir") {
            const escaped = item.path.replace(/'/g, "\\\\'");
            const proj = publishedMap[item.name];
            const fwBadge = proj && proj.framework !== 'unknown'
              ? '<span class="project-fw fw-' + proj.framework + '">' + proj.framework + '</span>'
              : '';
            const pubInfo = proj
              ? (proj.published
                ? '<a class="site-link" href="' + proj.url + '" target="_blank">Published</a>'
                : proj.framework !== 'unknown'
                  ? '<button class="btn btn-publish" onclick="event.stopPropagation();publish(\\'' + item.name.replace(/'/g, "\\\\'") + '\\', \\'' + proj.dir.replace(/'/g, "\\\\'") + '\\')">Publish</button>'
                  : '')
              : '';
            return '<div class="project-row" style="cursor:pointer" onclick="browse(\\'' + escaped + '\\')">' +
              '<div class="project-name" style="display:flex;align-items:center;gap:6px"><span style="opacity:0.5">📁</span> ' + item.name + '</div>' +
              fwBadge + pubInfo +
              '</div>';
          } else {
            const sizeStr = item.size != null ? formatSize(item.size) : '';
            return '<div class="project-row">' +
              '<div class="project-name" style="display:flex;align-items:center;gap:6px"><span style="opacity:0.3">📄</span> ' + item.name + '</div>' +
              '<span style="color:#666;font-size:12px;font-family:monospace">' + sizeStr + '</span>' +
              '</div>';
          }
        }).join("");
      } catch { document.getElementById("projects-list").innerHTML = '<div class="empty">로딩 실패</div>'; }
    }

    function formatSize(bytes) {
      if (bytes < 1024) return bytes + ' B';
      if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
      if (bytes < 1073741824) return (bytes / 1048576).toFixed(1) + ' MB';
      return (bytes / 1073741824).toFixed(1) + ' GB';
    }

    async function rebuild(id) {
      if (!confirm(\`\${id} 재빌드할까요?\`)) return;
      const r = await fetch("/api/rebuild", { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify({project_id: id}) });
      const res = await r.json();
      alert(res.ok ? "재빌드 완료! 새로고침하세요." : "오류: " + (res.error || "unknown"));
      load();
    }

    async function unpublish(id) {
      if (!confirm(\`\${id} 사이트를 중지할까요?\`)) return;
      const r = await fetch("/api/unpublish", { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify({project_id: id}) });
      const res = await r.json();
      alert(res.ok ? "중지 완료" : "오류: " + (res.error || "unknown"));
      load();
    }

    async function publish(name, dir) {
      if (!confirm(\`\${name} 퍼블리시할까요?\`)) return;
      const r = await fetch("/api/publish", { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify({project_id: name, project_dir: dir}) });
      const res = await r.json();
      alert(res.url ? "퍼블리시 완료: " + res.url : "오류: " + (res.error || "unknown"));
      load();
    }

    load();
    setInterval(load, 30000);
  </script>
</body>
</html>`;
}

// ─── Action handlers ─────────────────────────────────

// publish.py 는 빌드까지 돌려 수 분이 걸린다. execSync 로 돌리면 node 가 단일 스레드라 그동안
// 포털의 모든 요청(문서탭·터미널 포함)이 멈춘다 → 비동기 실행. (2026-09-21)
// 인자는 배열로 넘겨 셸을 거치지 않는다(따옴표 든 project_id·경로로 명령이 깨지지 않게).
const publishInFlight = new Set();

function runPublishPy(lockKey, args, timeoutMs) {
  // 예전엔 execSync 가 요청을 줄 세워 같은 프로젝트의 동시 빌드가 구조적으로 불가능했다 — 그 보장을 유지
  if (publishInFlight.has(lockKey)) return Promise.resolve({ error: "이미 진행 중인 작업이 있습니다" });
  publishInFlight.add(lockKey);
  return new Promise((resolve) => {
    const script = path.join(__dirname, "publish.py");
    execFile("python3", [script, ...args],
      { encoding: "utf-8", timeout: timeoutMs, maxBuffer: 10 * 1024 * 1024 },
      (err, stdout, stderr) => {
        publishInFlight.delete(lockKey);
        if (err) {
          if (stderr) console.error("[publish] stderr:", String(stderr).slice(-2000));
          return resolve({ error: String(err.message || err).slice(0, 500) });
        }
        try { resolve(JSON.parse(String(stdout).trim())); }
        catch (e) { resolve({ error: ("publish.py 출력 파싱 실패: " + e.message).slice(0, 500) }); }
      });
  });
}

function publishUsername() {
  const config = loadConfig();
  return config.tunnel_url
    ? new URL(config.tunnel_url).hostname.split(".")[0]
    : (config.username || "user").toLowerCase().replace(/\s/g, "-");
}

function execPublish(body) {
  const { project_id, project_dir } = body;
  if (!project_id || !project_dir) return { error: "project_id, project_dir 필수" };
  if (inMemberSpaces(String(project_dir), true)) return { error: "접근 불가 경로" };
  return runPublishPy(String(project_id),
    ["publish", String(project_id), String(project_dir), "--username", publishUsername()], 600000);
}

function execRebuild(body) {
  const { project_id } = body;
  if (!project_id) return { error: "project_id 필수" };
  return runPublishPy(String(project_id), ["rebuild", String(project_id)], 600000);
}

function execUnpublish(body) {
  const { project_id } = body;
  if (!project_id) return { error: "project_id 필수" };
  return runPublishPy(String(project_id),
    ["unpublish", String(project_id), "--username", publishUsername()], 60000);
}

// ─── Docs API ───────────────────────────────────────

// ── Scope containment (real-path check) ──
// Lexical checks (path.resolve + startsWith) follow whatever symlink a tenant / cloud user plants in
// their own tree, and the portal then reads or writes the target with ITS OS identity. So in tenant
// scope (shared Mac) and cloud scope the REAL path must stay inside the real scope root:
// the tenant's home, or <CLOUD_USERS_ROOT>/<uid>.
// Owner scope has no scope root (null) and is not checked at all: the portal serves its own OS user
// there (no privilege boundary), and owners legitimately symlink docs folders to other disks.
// NOTE: this is check-then-use, not a sandbox. It stops planted links; a process that can write
// inside the tree can still swap a link in between the check and the open, and wins that race
// easily. A real boundary needs the file I/O to run as the tenant / inside the user's container.
const withSep = (p) => (p.endsWith(path.sep) ? p : p + path.sep);

// dir: an already validated (resolved) docs dir. tenant: tenantFromReq(req) or null.
function docsScopeRoot(dir, tenant) {
  if (CLOUD_MODE) {
    const root = path.resolve(CLOUD_USERS_ROOT);
    return path.join(root, path.relative(root, dir).split(path.sep)[0]);
  }
  return tenant && tenant.home ? path.resolve(tenant.home) : null;
}

// member 요청의 폴더 뿌리(실경로 검사용). tenant 자리에는 tenantFromReq(req) 결과가 오거나, member 요청이면
// 거기에 memberRoot 를 더한 것(요청 진입부의 docScope)이 온다 — 홈이 없는 주인 범위의 member 는 { memberRoot } 뿐이다.
// 있으면 폴더 안의 바로가기(심볼릭 링크)가 그 폴더 밖을 가리킬 때 읽지도 쓰지도 않는다. 테넌트 홈 검사에 더해지는 것이지 대신하지 않는다.
function memberRootOf(tenant) {
  return tenant && tenant.memberRoot ? tenant.memberRoot : null;
}

// Real path of p. For a path that does not exist yet (upload / mkdir targets) the deepest existing
// ancestor is resolved and the missing tail re-appended. null = cannot be resolved safely.
// (Plain fs.realpathSync, not .native: it walks the path with lstat/readlink, which needs only
// search permission on the parent directories — all the portal's account has on a tenant home.)
function realOf(p) {
  let cur = path.resolve(p), rest = "";
  for (;;) {
    try { return path.join(fs.realpathSync(cur), rest); } catch (e) {
      // ENOENT although the entry itself exists = dangling symlink; a write would follow it
      if (e.code !== "ENOENT" || fs.lstatSync(cur, { throwIfNoEntry: false })) return null;
      const parent = path.dirname(cur);
      if (parent === cur) return null;
      rest = path.join(path.basename(cur), rest);
      cur = parent;
    }
  }
}

function realInside(root, target) {
  if (!root) return true; // owner scope
  try {
    const r = realOf(root), t = realOf(target);
    return !!r && !!t && (t === r || t.startsWith(withSep(r)));
  } catch { return false; }
}

// base: validateDocsDir() result. full must be base or below it ("/x/docs" must not match
// "/x/docs-other") and, in tenant/cloud scope, really inside the scope root.
function docsPathOk(base, full, tenant) {
  if (full !== base && !full.startsWith(withSep(base))) return false;
  if (shutBySpaces(full, tenant, true)) return false;
  return realInside(docsScopeRoot(base, tenant), full) && realInside(memberRootOf(tenant), full);
}

// fs.cpSync(recursive) merges into an existing destination and follows symlinks nested in it,
// so every path the copy will write is checked, not only the top one.
function copyDestOk(root, src, dst, scope) {
  if (!root && !fs.existsSync(MEMBERS_DIR)) return true; // owner scope
  if (shutBySpaces(dst, scope) || (root && !realInside(root, dst))) return false;
  let st;
  try { st = fs.lstatSync(src); } catch { return true; }
  if (!st.isDirectory()) return true;
  return fs.readdirSync(src).every((n) => copyDestOk(root, path.join(src, n), path.join(dst, n), scope));
}

function validateDocsDir(dir, tenant) {
  const resolved = path.resolve(dir);
  if (shutBySpaces(resolved, tenant)) return null;
  if (CLOUD_MODE) {
    // 클라우드: 유저 워크스페이스 루트 하위만 허용.
    // 유저별 바인딩(본인 uid 폴더 강제)은 웹 프록시가 세션 기준으로 수행 — 여긴 2차 방어.
    if (!resolved.startsWith(path.resolve(CLOUD_USERS_ROOT) + path.sep)) return null;
    return realInside(docsScopeRoot(resolved), resolved) ? resolved : null;
  }
  // 테넌트 요청: 그 유저 홈 하위(실경로)만 — multipart dir / targetDir 는 진입부 초크포인트를 거치지 않는다
  if (tenant && tenant.home) return realInside(docsScopeRoot(resolved, tenant), resolved) ? resolved : null;
  // path traversal 방지: 홈 디렉토리 하위만 허용
  // (공유 맥 모드에선 레지스트리의 테넌트 홈도 허용 — 테넌트별 격리는 서버 진입부
  // 초크포인트가 강제하고, 여긴 머신 경계 방어)
  const homeDir = os.homedir();
  if (resolved === homeDir || resolved.startsWith(withSep(homeDir))) return resolved;
  for (const u of Object.values(multiUsers())) {
    if (u.home && resolved.startsWith(path.resolve(u.home) + path.sep)) return resolved;
  }
  return null;
}

function apiDocsAll(baseConfigDir, baseHome, tenant) {
  const projectsMap = {};
  const daemonProjects = path.join(baseConfigDir || CONFIG_DIR, "projects");
  if (fs.existsSync(daemonProjects)) {
    for (const e of fs.readdirSync(daemonProjects, { withFileTypes: true })) {
      if (!e.isDirectory() || e.name.startsWith(".")) continue;
      projectsMap[e.name] = { name: e.name, dir: path.join(daemonProjects, e.name) };
    }
  }
  const homeProjects = path.join(baseHome || os.homedir(), "Projects");
  if (fs.existsSync(homeProjects)) {
    for (const e of fs.readdirSync(homeProjects, { withFileTypes: true })) {
      if (!e.isDirectory() || e.name.startsWith(".")) continue;
      const docsDir = path.join(homeProjects, e.name, "docs");
      if (fs.existsSync(docsDir) && !projectsMap[e.name]) {
        projectsMap[e.name] = { name: e.name, dir: path.join(homeProjects, e.name) };
      }
    }
  }
  const result = [];
  for (const [id, info] of Object.entries(projectsMap)) {
    const docsDir = path.join(info.dir, "docs");
    if (!fs.existsSync(docsDir)) continue;
    const tree = apiDocsList(docsDir, tenant);
    if (!tree.documents || tree.documents.length === 0) continue;
    result.push({ id, name: id, docsDir, documents: tree.documents });
  }
  result.sort((a, b) => a.name.localeCompare(b.name));
  return { projects: result };
}

function apiDocsList(docsDir, tenant) {
  const validated = validateDocsDir(docsDir, tenant);
  if (!validated) return { error: "접근 불가 경로" };
  if (!fs.existsSync(validated)) {
    try { fs.mkdirSync(validated, { recursive: true }); } catch {}
    return { documents: [] };
  }

  // 계층 구조로 반환 (DocumentsPanel Doc 인터페이스 호환)
  const foldersMap = {}; // relPath → folder doc
  const rootDocs = [];
  const scopeRoot = docsScopeRoot(validated, tenant);
  const memberRoot = memberRootOf(tenant);

  function scan(dir, prefix, parentId) {
    try {
      const entries = fs.readdirSync(dir, { withFileTypes: true });
      const sorted = entries
        .filter(e => !e.name.startsWith("."))
        .sort((a, b) => {
          if (a.isDirectory() !== b.isDirectory()) return a.isDirectory() ? -1 : 1;
          return a.name.localeCompare(b.name);
        });

      let sortOrder = 0;
      for (const entry of sorted) {
        const fullPath = path.join(dir, entry.name);
        const relPath = prefix ? `${prefix}/${entry.name}` : entry.name;
        // tenant/cloud/member: a link that leaves the scope root is not listed (never stat it, never descend)
        if ((scopeRoot || memberRoot) && entry.isSymbolicLink() && !(realInside(scopeRoot, fullPath) && realInside(memberRoot, fullPath))) continue;
        if (!entry.isFile() && shutBySpaces(fullPath, tenant)) continue;

        if (entry.isDirectory()) {
          const folder = {
            id: `folder:${relPath}`,
            title: entry.name,
            content: "",
            type: "folder",
            parent_id: parentId,
            file_path: null,
            pinned: false,
            sort_order: sortOrder++,
            created_at: new Date().toISOString(),
            updated_at: new Date().toISOString(),
            children: [],
          };
          foldersMap[relPath] = folder;
          if (parentId && foldersMap[prefix]) {
            foldersMap[prefix].children.push(folder);
          } else {
            rootDocs.push(folder);
          }
          scan(fullPath, relPath, `folder:${relPath}`);
        } else {
          const stat = fs.statSync(fullPath);
          const ext = path.extname(entry.name).toLowerCase();
          const IMAGE_EXTS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"]);
          const CODE_EXTS = new Set([".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".html", ".xml", ".sh", ".bash", ".sql", ".rs", ".go", ".java", ".c", ".cpp", ".h", ".rb", ".php", ".swift", ".kt", ".r", ".lua", ".pl", ".ex", ".exs"]);
          const TEXT_EXTS = new Set([".txt", ".csv", ".json", ".yaml", ".yml", ".toml", ".env", ".ini", ".cfg"]);
          const VIDEO_EXTS = new Set([".mp4", ".webm", ".mov", ".avi"]);
          const AUDIO_EXTS = new Set([".mp3", ".wav", ".ogg", ".m4a", ".flac"]);
          const PDF_EXT = ".pdf";
          let fileType = "file";
          if (ext === ".md") fileType = "doc";
          else if (IMAGE_EXTS.has(ext)) fileType = "image";
          else if (CODE_EXTS.has(ext)) fileType = "code";
          else if (TEXT_EXTS.has(ext)) fileType = "text";
          else if (VIDEO_EXTS.has(ext)) fileType = "video";
          else if (AUDIO_EXTS.has(ext)) fileType = "audio";
          else if (ext === PDF_EXT) fileType = "pdf";

          const doc = {
            id: `${fileType}:${relPath}`,
            title: ext === ".md" ? entry.name.replace(/\.md$/, "") : entry.name,
            content: "",
            type: fileType,
            parent_id: parentId,
            file_path: relPath,
            pinned: false,
            sort_order: sortOrder++,
            size: stat.size,
            created_at: stat.birthtime.toISOString(),
            updated_at: stat.mtime.toISOString(),
          };
          if (parentId && foldersMap[prefix]) {
            foldersMap[prefix].children.push(doc);
          } else {
            rootDocs.push(doc);
          }
        }
      }
    } catch {}
  }
  scan(validated, "", null);
  return { documents: rootDocs };
}

function apiDocsRead(docsDir, docPath, tenant) {
  const validated = validateDocsDir(docsDir, tenant);
  if (!validated) return { error: "접근 불가 경로" };

  const filePath = path.resolve(validated, docPath);

  // path traversal 방지
  if (!docsPathOk(validated, filePath, tenant)) return { error: "접근 불가 경로" };
  if (!fs.existsSync(filePath)) return { error: "파일 없음" };

  // 텍스트로 읽을 수 있는 확장자만 허용
  const TEXT_EXTS = new Set([
    ".md", ".txt", ".csv", ".json", ".yaml", ".yml", ".toml",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".html", ".xml",
    ".sh", ".bash", ".zsh", ".sql", ".env", ".ini", ".cfg",
    ".rs", ".go", ".java", ".c", ".cpp", ".h", ".rb", ".php",
    ".swift", ".kt", ".r", ".lua", ".pl", ".ex", ".exs",
  ]);
  const ext = path.extname(filePath).toLowerCase();
  if (!TEXT_EXTS.has(ext)) return { error: "텍스트 파일만 지원" };

  try {
    const content = fs.readFileSync(filePath, "utf-8");
    const stat = fs.statSync(filePath);
    return {
      path: docPath,
      title: path.basename(docPath, ext),
      content,
      size: stat.size,
      modified: stat.mtime.toISOString(),
    };
  } catch {
    return { error: "읽기 실패" };
  }
}

const MIME_TYPES = {
  ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
  ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
  ".bmp": "image/bmp", ".pdf": "application/pdf", ".mp4": "video/mp4",
  ".webm": "video/webm", ".mp3": "audio/mpeg", ".wav": "audio/wav",
  ".json": "application/json", ".txt": "text/plain", ".csv": "text/csv",
  ".py": "text/plain", ".js": "text/plain", ".ts": "text/plain",
  ".html": "text/html", ".htm": "text/html",
};

// 브라우저가 포탈 주소에서 문서로 열어 스크립트를 돌리는 형식 — 올리기만 되는 member 토큰(can "u")은 못 올린다.
const MEMBER_ACTIVE_EXTS = new Set([
  ...Object.entries(MIME_TYPES).filter(([, t]) => /html|svg|xml/.test(t)).map(([e]) => e),
  ".xhtml", ".xht", ".shtml", ".svgz", ".xml", ".xsl", ".xslt", ".mht", ".mhtml",
]);

// ── 직원이 일하는 맥에서는 HTML 문서를 주인의 로그인과 떼어 놓고 연다 (2026-12-28 기업용 3턴째) ──
// 직원이 비서에게 시켜 만든 HTML 을 주인이 「웹에서 보기」 로 열면 안의 스크립트가 이 주소에서 주인으로 돈다.
// 데몬이 직원의 글을 처음 받은 맥에만 staff_seen 을 남긴다(daemon/member_gate.py). 없는 맥은 전과 똑같이 연다.
// sandbox 에 allow-same-origin 이 없어 쿠키 · 다른 문서에 닿지 못한다. 그 대신 브라우저 저장소가 막히므로(쓰면 화면이 멈춘다)
// 열려 있는 동안만 기억하는 대역을 넣는다. 유튜브 · 지도처럼 안에 끼운 바깥 화면은 안 나올 수 있다.
const STAFF_SEEN = path.join(CONFIG_DIR, "staff_seen");
const HTML_SANDBOX = "sandbox allow-scripts allow-forms allow-modals allow-popups allow-popups-to-escape-sandbox allow-downloads allow-pointer-lock";
const STORAGE_STAND_IN = `<script>(function(){function S(){var m=new Map(),t={getItem:function(k){k=String(k);return m.has(k)?m.get(k):null},setItem:function(k,v){m.set(String(k),String(v))},removeItem:function(k){m.delete(String(k))},clear:function(){m.clear()},key:function(i){return Array.from(m.keys())[i]||null}};return new Proxy(t,{get:function(o,k){return k==="length"?m.size:k in o?o[k]:typeof k==="string"&&m.has(k)?m.get(k):undefined},set:function(o,k,v){m.set(String(k),String(v));return true},deleteProperty:function(o,k){m.delete(String(k));return true},has:function(o,k){return k in o||m.has(String(k))},ownKeys:function(){return Array.from(m.keys())},getOwnPropertyDescriptor:function(o,k){return m.has(String(k))?{value:m.get(String(k)),writable:true,enumerable:true,configurable:true}:undefined}})}["localStorage","sessionStorage"].forEach(function(n){try{window[n].length}catch(e){try{Object.defineProperty(window,n,{value:S(),configurable:true})}catch(e2){}}})})()</script>`;
/** 문서가 적어 둔 글자 방식. 대역을 앞에 넣으면 <meta charset> 이 브라우저가 찾는 앞 1,024바이트 밖으로 밀리므로 머리말로 옮긴다 */
const htmlCharset = (buf) => (/<meta[^>]+charset\s*=\s*["']?\s*([\w-]+)/i.exec(buf.subarray(0, 4096).toString("latin1")) || [])[1];
/** 대역을 <head>(없으면 <html> · doctype) 바로 뒤에 넣는다. 맨 앞에 넣으면 옛 방식(quirks)으로 그려진다 */
function withStorageStandIn(buf) {
  const head = buf.subarray(0, 65536).toString("latin1").replace(/<!--[\s\S]*?-->/g, (c) => " ".repeat(c.length));
  const m = /<head(\s[^>]*)?>/i.exec(head) || /<html(\s[^>]*)?>/i.exec(head) || /<!doctype[^>]*>/i.exec(head);
  const at = m ? m.index + m[0].length : 0;
  return Buffer.concat([buf.subarray(0, at), Buffer.from(STORAGE_STAND_IN), buf.subarray(at)]);
}

// opts.range: 요청의 Range 헤더 (부분 전송 → PDF 첫 페이지·비디오 시크가 즉시 뜬다)
// opts.download: true 면 Content-Disposition: attachment (브라우저가 곧장 디스크로 저장)
// opts.tenant: 테넌트 요청이면 tenantFromReq(req) — 스코프 루트(실경로) 검사에 쓴다
function serveDocsFile(res, docsDir, filePath, opts = {}) {
  const validated = validateDocsDir(docsDir, opts.tenant);
  if (!validated) { res.writeHead(403); res.end("Forbidden"); return; }

  const fullPath = path.resolve(validated, filePath);
  if (!docsPathOk(validated, fullPath, opts.tenant)) { res.writeHead(403); res.end("Forbidden"); return; }
  if (!fs.existsSync(fullPath)) { res.writeHead(404); res.end("Not found"); return; }

  try {
    const ext = path.extname(fullPath).toLowerCase();
    const mime = MIME_TYPES[ext] || "application/octet-stream";
    const stat = fs.statSync(fullPath);
    // 디렉토리에 createReadStream을 걸면 비동기 EISDIR로 프로세스가 죽는다 (2026-09-04 실측)
    if (!stat.isFile()) { res.writeHead(404); res.end("Not found"); return; }

    const headers = {
      "Content-Type": mime,
      "Cache-Control": "private, max-age=300",
      "Accept-Ranges": "bytes",
    };
    // SVG 는 주소로 바로 열면 안의 스크립트가 이 주소(주인의 로그인 쿠키가 있는 곳)에서 돈다. 그림으로 쓰는 데는 영향이 없다 (2026-12-28)
    if (/svg|xml/.test(mime)) headers["Content-Security-Policy"] = "script-src 'none'; sandbox";
    if (opts.download) {
      // 한글 파일명: ASCII 폴백 + RFC 5987 filename* 병기
      const name = path.basename(fullPath);
      const ascii = name.replace(/[^\x20-\x7e]/g, "_").replace(/["\\]/g, "_");
      headers["Content-Disposition"] = `attachment; filename="${ascii}"; filename*=UTF-8''${encodeURIComponent(name)}`;
    }

    // 개인 공간의 HTML 은 늘 떼어 놓는다 — 직원이 그 주소를 회사 주인에게 보내면 주인의 로그인이 있는 자리에서 열린다
    if (/html/.test(mime) && !opts.download && ((opts.tenant && opts.tenant.spaceRoot) || fs.existsSync(STAFF_SEEN))) {
      headers["Content-Security-Policy"] = HTML_SANDBOX;
      headers["Cache-Control"] = "private, no-store"; // 표시가 생기기 전에 받아 둔 사본을 다시 쓰지 않게
      if (stat.size <= 20 * 1024 * 1024) {
        const raw = fs.readFileSync(fullPath), charset = htmlCharset(raw), page = withStorageStandIn(raw);
        if (charset) headers["Content-Type"] = `${mime}; charset=${charset}`;
        delete headers["Accept-Ranges"];
        res.writeHead(200, { ...headers, "Content-Length": page.length });
        res.end(page);
        return;
      }
    }

    const pipeRange = (start, end) => {
      const stream = fs.createReadStream(fullPath, { start, end });
      stream.on("error", (e) => {
        console.error(`[docs-file] stream error ${fullPath}:`, e.message);
        res.destroy();
      });
      // pipe() 는 클라이언트가 중간에 끊어도 읽기 스트림을 닫지 않는다 — 비디오 시크·PDF 미리보기는
      // 매번 끊으므로 그때마다 파일 핸들이 하나씩 영구히 샌다 (2026-09-21 실측: 접속 0인 포털이 미디어 32개 보유)
      res.on("close", () => stream.destroy());
      stream.pipe(res);
    };

    // Range 요청 (bytes=start-end / bytes=start- / bytes=-suffix)
    const m = /^bytes=(\d*)-(\d*)$/.exec(String(opts.range || "").trim());
    if (m && stat.size > 0 && (m[1] || m[2])) {
      let start, end;
      if (m[1] === "") { // 마지막 N 바이트
        const suffix = parseInt(m[2], 10);
        start = Math.max(0, stat.size - suffix);
        end = stat.size - 1;
      } else {
        start = parseInt(m[1], 10);
        end = m[2] === "" ? stat.size - 1 : Math.min(parseInt(m[2], 10), stat.size - 1);
      }
      if (!Number.isFinite(start) || !Number.isFinite(end) || start > end || start >= stat.size) {
        res.writeHead(416, { "Content-Range": `bytes */${stat.size}`, "Accept-Ranges": "bytes" });
        res.end();
        return;
      }
      res.writeHead(206, {
        ...headers,
        "Content-Range": `bytes ${start}-${end}/${stat.size}`,
        "Content-Length": end - start + 1,
      });
      pipeRange(start, end);
      return;
    }

    res.writeHead(200, { ...headers, "Content-Length": stat.size });
    pipeRange(0, undefined);
  } catch {
    res.writeHead(500); res.end("Read error");
  }
}

function apiDocsMkdir(docsDir, name, tenant) {
  const validated = validateDocsDir(docsDir, tenant);
  if (!validated) return { error: "접근 불가 경로" };
  if (!name || !/^[a-zA-Z0-9가-힣_\-. /]+$/.test(name)) return { error: "잘못된 폴더명" };
  if (name.includes("..")) return { error: "잘못된 폴더명" };

  const target = path.join(validated, name);
  if (!docsPathOk(validated, target, tenant)) return { error: "접근 불가 경로" };
  if (fs.existsSync(target)) return { error: "이미 존재" };

  try {
    fs.mkdirSync(target, { recursive: true });
    return { ok: true, path: name };
  } catch {
    return { error: "폴더 생성 실패" };
  }
}

function parseMultipart(req) {
  return new Promise((resolve, reject) => {
    const contentType = req.headers["content-type"] || "";
    const match = contentType.match(/boundary=(.+)/);
    if (!match) return reject(new Error("No boundary"));
    const boundaryBuf = Buffer.from("--" + match[1]);
    const CRLF2 = Buffer.from("\r\n\r\n");
    const CRLF = Buffer.from("\r\n");

    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      const buf = Buffer.concat(chunks);
      const parts = {};

      let pos = 0;
      while (pos < buf.length) {
        const bStart = buf.indexOf(boundaryBuf, pos);
        if (bStart === -1) break;
        const afterBoundary = bStart + boundaryBuf.length;
        // Check for closing boundary (--)
        if (buf[afterBoundary] === 0x2D && buf[afterBoundary + 1] === 0x2D) break;
        const headerStart = afterBoundary + 2; // skip \r\n after boundary
        const headerEnd = buf.indexOf(CRLF2, headerStart);
        if (headerEnd === -1) break;
        const headerStr = buf.slice(headerStart, headerEnd).toString("utf-8");
        const bodyStart = headerEnd + 4;
        const nextBoundary = buf.indexOf(boundaryBuf, bodyStart);
        const bodyEnd = nextBoundary !== -1 ? nextBoundary - 2 : buf.length; // -2 for \r\n before boundary
        const bodyBuf = buf.slice(bodyStart, bodyEnd);

        const nameMatch = headerStr.match(/name="([^"]+)"/);
        if (!nameMatch) { pos = nextBoundary !== -1 ? nextBoundary : buf.length; continue; }
        const name = nameMatch[1];
        const fileMatch = headerStr.match(/filename="([^"]*)"/) || headerStr.match(/filename\*=UTF-8''(.+)/);
        if (fileMatch) {
          let filename = fileMatch[1];
          // RFC 5987 decoding
          if (headerStr.includes("filename*=")) filename = decodeURIComponent(filename);
          parts[name] = { filename, data: bodyBuf };
        } else {
          parts[name] = bodyBuf.toString("utf-8");
        }
        pos = nextBoundary !== -1 ? nextBoundary : buf.length;
      }
      resolve(parts);
    });
    req.on("error", reject);
  });
}

function parseMultipartStreaming(req, maxFileSize) {
  return new Promise((resolve, reject) => {
    const contentType = req.headers["content-type"] || "";
    const bMatch = contentType.match(/boundary=(?:"([^"]+)"|([^\s;]+))/);
    if (!bMatch) return reject(new Error("No boundary"));
    const boundary = (bMatch[1] || bMatch[2]).trim();
    const boundaryBuf = Buffer.from("--" + boundary);
    const DELIM = Buffer.from("\r\n--" + boundary);
    const HEADER_END = Buffer.from("\r\n\r\n");
    const HOLD_BACK = DELIM.length + 4;

    const fields = {};
    let fileFilename = null;
    let fileSize = 0;
    let tempPath = null;
    let writeStream = null;
    let fileStarted = false;
    let done = false;
    let buf = Buffer.alloc(0);
    let held = Buffer.alloc(0);

    function cleanup() {
      if (writeStream) { try { writeStream.destroy(); } catch {} writeStream = null; }
      if (tempPath) { try { fs.unlinkSync(tempPath); } catch {} tempPath = null; }
    }
    function fail(msg) {
      if (done) return;
      done = true; cleanup(); reject(new Error(msg));
      try { req.destroy(); } catch {}
    }
    function flushToFile(data) {
      if (done || !writeStream) return;
      fileSize += data.length;
      if (fileSize > maxFileSize) { fail(`${Math.round(maxFileSize / (1024 * 1024))}MB 초과`); return; }
      writeStream.write(data);
    }
    function parseFieldParts(segment) {
      let pos = 0;
      while (pos < segment.length) {
        const bStart = segment.indexOf(boundaryBuf, pos);
        if (bStart === -1) break;
        const afterB = bStart + boundaryBuf.length;
        if (afterB >= segment.length) break;
        if (segment[afterB] === 0x2D && segment[afterB + 1] === 0x2D) break;
        const hStart = afterB + 2;
        const hEnd = segment.indexOf(HEADER_END, hStart);
        if (hEnd === -1) break;
        const header = segment.slice(hStart, hEnd).toString("utf-8");
        if (header.includes("filename")) { pos = segment.indexOf(boundaryBuf, hEnd); if (pos === -1) break; continue; }
        const bdy = hEnd + 4;
        const nextB = segment.indexOf(boundaryBuf, bdy);
        const bdyEnd = nextB !== -1 ? nextB - 2 : segment.length;
        const nm = header.match(/name="([^"]+)"/);
        if (nm) fields[nm[1]] = segment.slice(bdy, bdyEnd).toString("utf-8");
        pos = nextB !== -1 ? nextB : segment.length;
      }
    }

    req.on("data", (chunk) => {
      if (done) return;
      if (!fileStarted) {
        buf = Buffer.concat([buf, chunk]);
        if (buf.length > 2 * 1024 * 1024) { fail("요청 헤더가 너무 큼"); return; }
        const fnIdx = buf.indexOf(Buffer.from("filename"));
        if (fnIdx === -1) return;
        const hEnd = buf.indexOf(HEADER_END, fnIdx);
        if (hEnd === -1) return;
        const hdr = buf.slice(fnIdx, hEnd).toString("utf-8");
        const m1 = hdr.match(/filename\*=UTF-8''([^\s;\r]+)/);
        const m2 = hdr.match(/filename="([^"]*)"/);
        fileFilename = m1 ? decodeURIComponent(m1[1]) : (m2 ? m2[1] : "unknown");
        parseFieldParts(buf.slice(0, hEnd + 4));
        tempPath = path.join(os.tmpdir(), `pv-upload-${Date.now()}-${Math.random().toString(36).slice(2)}`);
        writeStream = fs.createWriteStream(tempPath);
        writeStream.on("error", (e) => fail("디스크 쓰기 실패: " + e.message));
        fileStarted = true;
        held = buf.slice(hEnd + 4);
        buf = null;
        if (held.length > HOLD_BACK) { flushToFile(held.slice(0, held.length - HOLD_BACK)); held = held.slice(held.length - HOLD_BACK); }
        return;
      }
      held = Buffer.concat([held, chunk]);
      if (held.length > HOLD_BACK) { flushToFile(held.slice(0, held.length - HOLD_BACK)); held = held.slice(held.length - HOLD_BACK); }
    });

    req.on("end", () => {
      if (done) return;
      if (!fileStarted) { parseFieldParts(buf); resolve({ fields, file: null }); return; }
      const dIdx = held.indexOf(DELIM);
      if (dIdx > 0) flushToFile(held.slice(0, dIdx));
      else if (dIdx === -1 && held.length > 0) flushToFile(held);
      if (done) return;
      writeStream.end(() => { resolve({ fields, file: { filename: fileFilename, tempPath, size: fileSize } }); });
    });
    req.on("error", (e) => fail("네트워크 오류: " + e.message));
  });
}

// ─── Auth ────────────────────────────────────────────

// 세션 스토어 (파일 영속 — 재시작 후에도 유지)
const SESSION_FILE = path.join(CONFIG_DIR, "portal-sessions.json");
const SESSION_MAX_AGE = 86400 * 7; // 7일
const sessions = new Map();

function loadSessions() {
  try {
    const raw = JSON.parse(fs.readFileSync(SESSION_FILE, "utf-8"));
    const now = Date.now();
    for (const [k, v] of Object.entries(raw)) {
      if (v.expiresAt > now) sessions.set(k, v);
    }
  } catch {}
}
function saveSessions() {
  try {
    const obj = {};
    for (const [k, v] of sessions) obj[k] = v;
    fs.writeFileSync(SESSION_FILE, JSON.stringify(obj), { mode: 0o600 });
  } catch {}
}
if (!SPACE_ONLY) loadSessions();

function generateSessionToken() {
  return crypto.randomBytes(32).toString("hex");
}

function base64url(data) {
  const buf = typeof data === "string" ? Buffer.from(data) : data;
  return buf.toString("base64url");
}

function base64urlDecode(str) {
  return Buffer.from(str, "base64url").toString("utf-8");
}

function verifyJwt(token, secret) {
  const parts = token.split(".");
  if (parts.length !== 3) return null;
  const [header, payload, signature] = parts;
  const expected = base64url(
    crypto.createHmac("sha256", secret).update(`${header}.${payload}`).digest()
  );
  if (signature.length !== expected.length) return null;
  if (!crypto.timingSafeEqual(Buffer.from(signature), Buffer.from(expected))) return null;
  try {
    const decoded = JSON.parse(base64urlDecode(payload));
    const now = Math.floor(Date.now() / 1000);
    if (decoded.exp < now) return null;
    return decoded;
  } catch { return null; }
}

function parseCookies(req) {
  const header = req.headers.cookie || "";
  const cookies = {};
  header.split(";").forEach(pair => {
    const [k, ...v] = pair.trim().split("=");
    if (k) cookies[k] = v.join("=");
  });
  return cookies;
}

function isTunnelRequest(req) {
  return !!req.headers["cf-connecting-ip"];
}

// ── Local trust ("로컬 요청은 인증 불필요") ──
// "Local" used to mean "no cf-connecting-ip header". That is true for everything that does not come
// through the tunnel: other machines on the LAN / tailnet (the portal listens on all interfaces)
// and, on a shared Mac, the other OS accounts. Both got owner scope without credentials — files,
// config.json with the api_key, the lot.
// Local now means: the TCP peer is this machine (loopback), nothing on the way says the request was
// forwarded for someone else, and, on a shared Mac, the process at the other end belongs to the
// portal's own OS account. Everyone else authenticates like a tunnel request (session cookie /
// X-Api-Key / JWT), so nothing is closed to a caller that has credentials.
function isLoopbackPeer(req) {
  const a = (req.socket && req.socket.remoteAddress) || "";
  return a === "127.0.0.1" || a === "::1" || a === "::ffff:127.0.0.1";
}

// A proxy on this machine (Tailscale Serve/Funnel, ngrok, Caddy, another tunnel) connects over
// loopback on behalf of a remote client. These headers only ever REMOVE trust.
const FORWARDED_HEADERS = ["x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded", "tailscale-user-login"];
function isForwarded(req) {
  return isTunnelRequest(req) || FORWARDED_HEADERS.some((h) => req.headers[h] !== undefined);
}

// Shared Mac: is the client end of this loopback connection held by one of OUR processes?
// lsof is asked for sockets of the portal's own uid only (-u), so a match for the exact
// "client -> portal" socket name means the caller runs as the portal's account. No match, lsof
// missing, timeout, over budget, anything unexpected = not ours (the caller has to authenticate).
// The answer is kept per connection. lsof is synchronous (~40 ms), so it is rationed: a flood of
// credential-less local connections cannot stall the portal, it only loses its own free pass.
const LSOF_BIN = process.env.PV_LSOF_BIN || "/usr/sbin/lsof";
const ownPeerCache = new WeakMap();
const lsofBudget = { tokens: 20, at: Date.now() }; // burst 20, refill 8 per second
function peerIsOwnProcess(req) {
  const sock = req.socket;
  if (!sock || !sock.remotePort || !sock.localPort) return false;
  if (ownPeerCache.has(sock)) return ownPeerCache.get(sock);
  const now = Date.now();
  lsofBudget.tokens = Math.min(20, lsofBudget.tokens + ((now - lsofBudget.at) / 1000) * 8);
  lsofBudget.at = now;
  if (lsofBudget.tokens < 1) return false; // not cached: the same connection may ask again later
  lsofBudget.tokens -= 1;
  try {
    const lo = sock.remoteAddress === "::1" ? "[::1]" : "127.0.0.1";
    const want = `n${lo}:${sock.remotePort}->${lo}:${sock.localPort}`;
    // no TCP state filter: a client that already half-closed its side is still the same socket
    const r = spawnSync(LSOF_BIN, ["-nP", "-a", "-u", String(process.getuid()), `-iTCP:${sock.remotePort}`, "-Fn"],
      { timeout: 3000, encoding: "utf-8" });
    if (r.error || r.signal || typeof r.stdout !== "string") return false; // lsof itself failed: do not cache
    const own = r.stdout.split("\n").includes(want);
    ownPeerCache.set(sock, own);
    return own;
  } catch { return false; }
}

function isTrustedLocal(req) {
  if (isForwarded(req) || !isLoopbackPeer(req)) return false;
  return !MULTI_MODE || peerIsOwnProcess(req);
}

// ── 클라우드 모드 (공용 클라우드 데몬 호스트 전용) ──
// PV_CLOUD_MODE=1 로 실행될 때만 활성. 고객 맥미니에선 env 가 없어 완전 무변화.
const CLOUD_MODE = process.env.PV_CLOUD_MODE === "1";
const CLOUD_HOST_KEY = process.env.PV_CLOUD_HOST_KEY || "";
const CLOUD_USERS_ROOT = process.env.PV_USERS_ROOT || "/srv/pv/users";

// ── 공유 맥 멀티유저 모드 (한 머신에 여러 셀프호스트 유저) ──
// PV_MULTI_USER=1 + 레지스트리 파일이 있을 때만 활성. 기존 1맥 1유저 설치는 완전 무변화.
// 유저 판별: Host 서브도메인(beak.peter-voice.site → beak). 레지스트리에 없으면 소유자 스코프(기존 동작).
// 테넌트 요청은 localhost 라도 인증 필수 — 같은 머신의 타 OS 계정 프로세스 접근 차단 (클라우드와 동일 원칙).
const MULTI_REGISTRY = process.env.PV_PORTAL_REGISTRY || "/Users/Shared/petervoice/portal-users.json";
// env 없이도 레지스트리 파일이 있으면 활성 — 소유자 데몬이 띄우는 기존 plist 를 안 고쳐도 됨.
// 일반 고객 맥엔 이 파일이 없어 완전 무변화.
const MULTI_MODE = process.env.PV_MULTI_USER === "1" || fs.existsSync(MULTI_REGISTRY);
let multiRegistryCache = { at: 0, users: {} };
function multiUsers() {
  if (!MULTI_MODE) return {};
  if (Date.now() - multiRegistryCache.at > 30000) {
    try {
      multiRegistryCache = { at: Date.now(), users: JSON.parse(fs.readFileSync(MULTI_REGISTRY, "utf-8")) };
    } catch { multiRegistryCache = { at: Date.now(), users: {} }; }
  }
  return multiRegistryCache.users;
}
function tenantFromReq(req) {
  if (!MULTI_MODE) return null;
  const host = (req.headers.host || "").split(":")[0];
  const sub = host.endsWith(".peter-voice.site") ? host.split(".")[0] : null;
  const users = multiUsers();
  if (sub && users[sub] && users[sub].home) {
    return {
      name: sub,
      home: users[sub].home,
      configDir: users[sub].config_dir || path.join(users[sub].home, ".claude-daemon"),
    };
  }
  return null;
}
function tenantApiKey(tenant) {
  try {
    return JSON.parse(fs.readFileSync(path.join(tenant.configDir, "config.json"), "utf-8")).api_key || null;
  } catch { return null; }
}

// ── 클라우드 회의 지원 ──
// 회의 데이터(오디오/메타)는 유저별로 <usersRoot>/<uid>/meetings 에 격리 저장하고,
// 회의록 트리거(봇 호출)는 로스터에서 받은 그 유저의 api_key 로 나간다.
// 유저 식별은 프록시가 검증한 dir(본인 워크스페이스 강제)에서 uid 를 파싱 — 별도
// 헤더 없이 기존 프록시 보안 모델에 편승한다.

function cloudApiUrl() {
  if (process.env.PV_API_URL) return process.env.PV_API_URL;
  try {
    const c = JSON.parse(fs.readFileSync(process.env.PV_CLOUD_CONFIG || "/etc/pv-cloud/config.json", "utf-8"));
    if (c.api_url) return c.api_url;
  } catch { /* fall through */ }
  return "https://www.peter-voice.site";
}

// 로스터(userId→apiKey) 인메모리 캐시. 5분 TTL + 미스 시 갱신.
let meetingRoster = { at: 0, users: new Map() };
async function cloudUserApiKey(uid) {
  if (!CLOUD_MODE || !CLOUD_HOST_KEY) return null;
  const key = String(uid);
  const stale = Date.now() - meetingRoster.at > 5 * 60 * 1000;
  if (stale || !meetingRoster.users.has(key)) {
    try {
      const res = await fetch(`${cloudApiUrl()}/api/cloud/roster`, { headers: { "X-Host-Key": CLOUD_HOST_KEY } });
      if (res.ok) {
        const d = await res.json();
        const m = new Map();
        for (const u of d.users || []) if (u.userId != null && u.apiKey) m.set(String(u.userId), u.apiKey);
        meetingRoster = { at: Date.now(), users: m };
      }
    } catch { /* 로스터 일시 장애 — 기존(스테일) 캐시 유지 */ }
  }
  return meetingRoster.users.get(key) || null;
}

/** 검증된 dir(유저 워크스페이스 하위)에서 uid 추출. 클라우드 모드 전용. */
function cloudUidFromDir(validatedDir) {
  const root = path.resolve(CLOUD_USERS_ROOT);
  const rel = path.relative(root, path.resolve(validatedDir));
  const uid = rel.split(path.sep)[0];
  return uid && uid !== ".." && !uid.startsWith(".") ? uid : null;
}

/**
 * 회의 엔드포인트용 컨텍스트: 회의 저장 베이스(configDir)와 봇 호출용 config.
 * 셀프호스트: 기존 그대로 (CONFIG_DIR + config.json).
 * 클라우드: dir 필수 → uid 파싱 → <usersRoot>/<uid> 베이스 + 유저 api_key.
 * 실패 시 { error } 반환.
 */
async function meetingCtx(dirField) {
  if (!CLOUD_MODE) {
    return { configDir: CONFIG_DIR, config: loadConfig(), uid: null, docsDir: dirField ? validateDocsDir(dirField) : null };
  }
  if (!dirField) return { error: "dir 필요 (클라우드 회의는 프로젝트 경로 필수)" };
  const validated = validateDocsDir(dirField);
  if (!validated) return { error: "접근 불가 경로" };
  const uid = cloudUidFromDir(validated);
  if (!uid) return { error: "접근 불가 경로" };
  const apiKey = await cloudUserApiKey(uid);
  return {
    configDir: path.join(path.resolve(CLOUD_USERS_ROOT), uid),
    config: { api_url: cloudApiUrl(), api_key: apiKey },
    uid,
    docsDir: validated,
  };
}

/** 스윕/자동회의록 대상: 셀프호스트 1건 or 클라우드 유저별(meetings 폴더 있는 것만). */
function meetingSweepTargets() {
  if (!CLOUD_MODE) return [{ configDir: CONFIG_DIR, uid: null }];
  const root = path.resolve(CLOUD_USERS_ROOT);
  try {
    return fs.readdirSync(root, { withFileTypes: true })
      .filter((e) => e.isDirectory() && !e.name.startsWith("."))
      .filter((e) => fs.existsSync(path.join(root, e.name, "meetings")))
      .map((e) => ({ configDir: path.join(root, e.name), uid: e.name }));
  } catch { return []; }
}

// ── 브라우저 세션 인계 (CDP 브리지) ──
// 유저 브라우저(chromium)의 CDP 에 붙어 화면 프레임과 입력을 중계한다.
// 클라우드: 컨테이너 CDP 가 호스트 127.0.0.1:(19000+uid) 로 퍼블리시됨. 셀프호스팅: 9222.
// 자격증명 위생: 입력 이벤트 내용과 프레임은 절대 로깅하지 않는다.
const CDP_PORT_BASE = 19000;
const cdpSessions = new Map(); // port -> session

function cdpPortForDir(dir) {
  if (CLOUD_MODE) {
    if (!dir) return null;
    const root = path.resolve(CLOUD_USERS_ROOT);
    const resolved = path.resolve(dir);
    if (!resolved.startsWith(root + path.sep)) return null;
    const uid = parseInt(resolved.slice(root.length + 1).split(path.sep)[0], 10);
    if (!Number.isInteger(uid) || uid <= 0 || uid > 100000) return null;
    return CDP_PORT_BASE + uid;
  }
  // 공유 맥(MULTI_MODE): 테넌트 홈 아래 dir 는 그 OS 계정의 포트(19000+uid) — 테넌트 데몬이 PV_CDP_PORT 로
  // 같은 수를 주입한다(limits.cdp_port_for_daemon). 전에는 비클라우드면 무조건 9222 라 테넌트의 로그인 인계가
  // 소유자 계정 크롬에 붙어 그 안에서 끝났다(2026-11-22 실사고, KI-122). uid 를 못 읽으면 소유자 포트로
  // 떨어뜨리지 않고 거절한다.
  if (MULTI_MODE && dir) {
    const resolved = path.resolve(dir);
    for (const u of Object.values(multiUsers())) {
      if (!u || !u.home) continue;
      const home = path.resolve(u.home);
      if (resolved !== home && !resolved.startsWith(home + path.sep)) continue;
      try {
        const uid = fs.statSync(home).uid;
        if (Number.isInteger(uid) && uid > 0) return CDP_PORT_BASE + uid;
      } catch {}
      return null;
    }
  }
  return 9222;
}

// 테넌트 요청(호스트 <tenant>.peter-voice.site)의 브라우저 인계 포트 — 요청이 준 dir 이 아니라 그 테넌트 홈의
// uid 로만 정한다(19000+uid, 테넌트 데몬의 PV_CDP_PORT 와 같은 수). 설치형 웹은 인계 dir 을 보내지 않아(null)
// cdpPortForDir 가 소유자 포트 9222 로 떨어지므로 테넌트에게는 쓰지 않는다. uid 를 못 읽으면 null(거절).
// (2026-12-14 지원#255: 테넌트 인계 화면이 검은 채 「서버 브라우저를 다시 시작하는 중」)
function cdpPortForTenant(tenant) {
  try {
    const uid = fs.statSync(path.resolve(tenant.home)).uid;
    if (Number.isInteger(uid) && uid > 0) return CDP_PORT_BASE + uid;
  } catch {}
  return null;
}

function cdpHttpJson(port, pathName) {
  return new Promise((resolve, reject) => {
    const r = http.get({ host: "127.0.0.1", port, path: pathName, timeout: 3000 }, (resp) => {
      let b = "";
      resp.on("data", c => b += c);
      resp.on("end", () => { try { resolve(JSON.parse(b)); } catch (e) { reject(e); } });
    });
    r.on("timeout", () => r.destroy(new Error("cdp timeout")));
    r.on("error", reject);
  });
}

function cdpHostOf(u) {
  try { return new URL(u).host; } catch { return ""; }
}

// CDP 다운 시 브라우저 셀프힐 — 9222(맥 설치형/컨테이너 내부)에서만.
// 클라우드 호스트 포탈(19000+uid)은 컨테이너 안에서 떠야 하므로 여기서 스폰하면 안 된다
// (그쪽은 데몬 HandoffThread 가 keep-alive 담당).
const browserStartAttempts = new Map(); // port → 마지막 시도 ts (30초 스로틀)
function maybeStartBrowser(port) {
  if (port !== 9222) return false;
  const now = Date.now();
  if (now - (browserStartAttempts.get(port) || 0) < 30000) return true; // 이미 기동 중
  browserStartAttempts.set(port, now);
  const script = [
    path.join(os.homedir(), ".claude", "skills", "browser-handoff", "scripts", "start-browser.sh"),
    "/srv/pv/shared/skills/browser-handoff/scripts/start-browser.sh",
  ].find(p => { try { return fs.existsSync(p); } catch { return false; } });
  if (!script) return false;
  try {
    const child = spawn("bash", [script], {
      env: { ...process.env, PV_CDP_PORT: String(port) },
      detached: true,
      stdio: "ignore",
    });
    child.unref();
    console.log(`[browser] CDP ${port} down — start-browser.sh spawned for self-heal`);
    return true;
  } catch {
    return false;
  }
}

async function cdpConnect(port, matchUrl) {
  // matchUrl(인계의 대상 URL)이 있으면 같은 호스트의 탭을 우선 선택 — 여러 탭 중
  // 엉뚱한 탭을 스트리밍하던 문제의 수정 (2026-07-30 포트원 가입 인계에서 실측)
  const wantHost = matchUrl ? cdpHostOf(matchUrl) : "";
  const existing = cdpSessions.get(port);
  if (existing && existing.ws.readyState === 1 && !wantHost) {
    existing.lastUsed = Date.now();
    return existing;
  }
  if (!WSClient) throw new Error("ws module not available");
  const targets = await cdpHttpJson(port, "/json/list");
  const pages = (targets || []).filter(t => t.type === "page" && !/^(devtools|chrome-extension):/.test(t.url || ""));
  if (!pages.length) throw new Error("no page target");
  let target = wantHost ? pages.find(t => cdpHostOf(t.url) === wantHost) : null;
  if (!target && existing && existing.ws.readyState === 1) {
    // 매칭 탭이 없으면(예: 작업 중 다른 호스트로 리다이렉트) 붙어 있던 탭을 유지 — 탭 점프 방지
    existing.lastUsed = Date.now();
    return existing;
  }
  // chrome://newtab 등 chrome:// 탭은 캡처가 끝나지 않는다(2026-09-23 실측) — 후순위
  if (!target) target = pages.find(t => !/^chrome:/.test(t.url || "")) || pages[0];
  if (existing && existing.ws.readyState === 1) {
    if (existing.targetId === target.id) {
      existing.lastUsed = Date.now();
      return existing;
    }
    try { existing.ws.close(); } catch {}
    cdpSessions.delete(port);
  } else if (existing) {
    cdpSessions.delete(port);
  }
  const session = await new Promise((resolve, reject) => {
    const ws = new WSClient(target.webSocketDebuggerUrl, { perMessageDeflate: false });
    const s = { ws, port, targetId: target.id, nextId: 1, pending: new Map(), lastUsed: Date.now() };
    const to = setTimeout(() => { ws.terminate(); reject(new Error("cdp ws timeout")); }, 5000);
    ws.on("open", () => { clearTimeout(to); resolve(s); });
    ws.on("error", (e) => { clearTimeout(to); reject(e); });
    ws.on("message", (raw) => {
      let msg;
      try { msg = JSON.parse(raw); } catch { return; }
      if (msg.id && s.pending.has(msg.id)) {
        const p = s.pending.get(msg.id);
        s.pending.delete(msg.id);
        clearTimeout(p.timer);
        if (msg.error) p.rej(new Error(msg.error.message || "cdp error"));
        else p.res(msg.result);
      }
    });
    ws.on("close", () => {
      for (const p of s.pending.values()) { clearTimeout(p.timer); p.rej(new Error("cdp closed")); }
      s.pending.clear();
      if (cdpSessions.get(port) === s) cdpSessions.delete(port);
    });
  });
  // 헤드리스 크롬은 스스로를 "포커스 없는 창"으로 여겨 일부 사이트가 입력을 무시한다
  // (네이버 로그인에서 실측) — 포커스 에뮬레이션을 켠다. 실패해도 치명적이지 않음.
  try { await cdpSend(session, "Emulation.setFocusEmulationEnabled", { enabled: true }); } catch {}
  cdpSessions.set(port, session);
  return session;
}

function cdpSend(session, method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = session.nextId++;
    const timer = setTimeout(() => {
      session.pending.delete(id);
      reject(new Error("cdp call timeout: " + method));
    }, 8000);
    session.pending.set(id, { res: resolve, rej: reject, timer });
    session.lastUsed = Date.now();
    try { session.ws.send(JSON.stringify({ id, method, params })); }
    catch (e) { clearTimeout(timer); session.pending.delete(id); reject(e); }
  });
}

// 유휴 CDP 연결 정리 (5분 미사용 시 닫음)
setInterval(() => {
  const now = Date.now();
  for (const [port, s] of cdpSessions) {
    if (now - s.lastUsed > 5 * 60 * 1000) {
      try { s.ws.close(); } catch {}
      cdpSessions.delete(port);
    }
  }
}, 60 * 1000);

const CDP_KEY_MAP = {
  Enter: { windowsVirtualKeyCode: 13, code: "Enter", key: "Enter", text: "\r" },
  Tab: { windowsVirtualKeyCode: 9, code: "Tab", key: "Tab" },
  Backspace: { windowsVirtualKeyCode: 8, code: "Backspace", key: "Backspace" },
  Escape: { windowsVirtualKeyCode: 27, code: "Escape", key: "Escape" },
  Delete: { windowsVirtualKeyCode: 46, code: "Delete", key: "Delete" },
  ArrowLeft: { windowsVirtualKeyCode: 37, code: "ArrowLeft", key: "ArrowLeft" },
  ArrowUp: { windowsVirtualKeyCode: 38, code: "ArrowUp", key: "ArrowUp" },
  ArrowRight: { windowsVirtualKeyCode: 39, code: "ArrowRight", key: "ArrowRight" },
  ArrowDown: { windowsVirtualKeyCode: 40, code: "ArrowDown", key: "ArrowDown" },
};

async function cdpDispatchEvent(session, ev) {
  if (!ev || typeof ev !== "object") return;
  const x = Math.round(Number(ev.x) || 0);
  const y = Math.round(Number(ev.y) || 0);
  switch (ev.t) {
    case "click": {
      const count = Math.min(3, Math.max(1, parseInt(ev.count) || 1));
      const base = { x, y, button: "left", clickCount: count, pointerType: "mouse" };
      await cdpSend(session, "Input.dispatchMouseEvent", { type: "mousePressed", ...base });
      await cdpSend(session, "Input.dispatchMouseEvent", { type: "mouseReleased", ...base });
      break;
    }
    case "move":
      await cdpSend(session, "Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
      break;
    case "wheel":
      await cdpSend(session, "Input.dispatchMouseEvent", {
        type: "mouseWheel", x, y,
        deltaX: Math.round(Number(ev.dx2) || 0), deltaY: Math.round(Number(ev.dy) || 0),
      });
      break;
    case "text":
      if (typeof ev.text === "string" && ev.text.length > 0 && ev.text.length <= 500) {
        await cdpSend(session, "Input.insertText", { text: ev.text });
      }
      break;
    case "key": {
      const k = CDP_KEY_MAP[ev.key];
      if (!k) break;
      await cdpSend(session, "Input.dispatchKeyEvent", { type: "keyDown", ...k });
      await cdpSend(session, "Input.dispatchKeyEvent", {
        type: "keyUp", windowsVirtualKeyCode: k.windowsVirtualKeyCode, code: k.code, key: k.key,
      });
      break;
    }
    case "nav":
      if (typeof ev.url === "string" && /^https?:\/\//.test(ev.url)) {
        await cdpSend(session, "Page.navigate", { url: ev.url.slice(0, 2000) });
      }
      break;
  }
}

// JWT scope 권한 검사. scope="share"(공유 링크, 7일)는 공유 뷰어 경로 +
// (토큰에 dir 있으면) 그 docs 디렉토리만 허용 — 공유 링크 수신자가 토큰을 뽑아
// 포탈 API 전체(회의 목록·라벨·문서 삭제 등)를 호출하던 구멍 차단.
// scope="portal"(5분) 또는 scope 없음(구버전 토큰)은 전체 허용.
// TODO(2026-08-19 이후): 구버전 공유 링크(7일 TTL)가 전부 만료되면 쿼리 토큰의
// scope 부재를 거부로 전환 (docs/plans/meeting-weakness-fix-plan.md 2-A 3단계).
const SHARE_SCOPE_PATHS = new Set(["/share", "/api/docs/file"]);
// 전체 권한 토큰인가: 범위 없음(구버전) 또는 "portal". 터미널처럼 verifyAuth 밖에서 토큰을 직접 확인하는 자리에서 쓴다 —
// 서명만 보면 공유 링크 토큰(scope="share", 7일, 밖으로 나간다)으로도 터미널이 열린다.
function jwtIsFullScope(payload) {
  return !!payload && (!payload.scope || payload.scope === "portal");
}
function jwtScopeAllows(payload, req) {
  if (!payload) return true;
  // 원 열쇠(api_key)로 서명된 토큰이 가질 수 있는 범위는 없음(구버전) · "portal" · "share" 셋뿐이다.
  // "member" 는 파생 열쇠로만 받는다(verifyMemberJwt). 그 밖의 모르는 범위는 닫힌 쪽으로 — 예전에는
  // 모르는 범위가 전부 통과해서, 좁히려고 만든 새 토큰이 옛 검사에서는 전체 권한이 됐다.
  if (payload.scope && payload.scope !== "portal" && payload.scope !== "share") return false;
  if (payload.scope !== "share") return true;
  const urlObj = new URL(req.url, "http://localhost");
  if (!SHARE_SCOPE_PATHS.has(urlObj.pathname)) return false;
  if (payload.dir) {
    const qDir = urlObj.searchParams.get("dir");
    if (!qDir || path.resolve(qDir) !== path.resolve(payload.dir)) return false;
  }
  return true;
}

// ── member 토큰: 주인의 포탈에 들어오는 다른 사람(팀원 · 조직 멤버 · 방만 초대받은 사람) ──
// 문서 폴더 하나(dir)와 권한(can)에 묶인다. 계획: peter-voice docs/plans/2026-12-14-branch-scoped-invite.md 턴 3.
//  - 서명 열쇠는 api_key 그대로가 아니라 거기서 파생한 값이다. 이 코드가 없는 옛 판 포탈은 서명을
//    확인하지 못해 401 을 낸다 — 포탈 판을 몰라도 닫힌 쪽으로 실패한다(옛 판은 모르는 scope 를 통과시켰다).
//  - 할 수 있는 일은 아래 허용 목록이 전부다. 목록에 없는 경로 · 메서드는 거절한다.
//  - dir 은 토큰의 dir 과 같은 값만(하위 폴더도 dir 로는 못 준다 — 하위는 path 로 간다).
//  - 세션 쿠키로 바꿀 수 없다: ?auth= 는 원 열쇠로만 확인한다(handleAuthCallback).
//  - 폴더 안의 바로가기(심볼릭 링크)가 폴더 밖을 가리키면 따라가지 않는다(links:"follow" 토큰만 지금처럼 따라간다).
//  - can "u" 는 새 파일만: 있는 파일을 덮지 못하고, 브라우저가 실행하는 형식(html · svg)은 못 올린다.
const MEMBER_KEY_LABEL = "pv-member-v1";
const MEMBER_MAX_TTL = 3600; // 웹은 5분짜리를 준다. 남은 수명이 이보다 긴 토큰은 받지 않는다.
const MEMBER_CAN = { r: 1, u: 2, w: 3 }; // r 읽기 · u 읽기+올리기 · w 편집 전부
const MEMBER_ROUTES = {
  "GET /api/docs": "r", "GET /api/docs/read": "r", "GET /api/docs/file": "r", "GET /api/docs/search": "r",
  "POST /api/docs/upload": "u",
  "POST /api/docs/write": "w", "POST /api/docs/mkdir": "w", "POST /api/docs/move": "w",
  "POST /api/docs/copy": "w", "POST /api/docs/delete": "w",
};
function memberKeyOf(apiKey) {
  return crypto.createHmac("sha256", apiKey).update(MEMBER_KEY_LABEL).digest("hex");
}
function verifyMemberJwt(token, apiKey) {
  if (!token || !apiKey || typeof token !== "string") return null;
  const p = verifyJwt(token, memberKeyOf(apiKey));
  if (!p || p.scope !== "member") return null;
  const now = Math.floor(Date.now() / 1000);
  if (typeof p.exp !== "number" || !(p.exp > now) || p.exp - now > MEMBER_MAX_TTL) return null;
  if (typeof p.dir !== "string" || !path.isAbsolute(p.dir)) return null;
  // typeof 먼저: 배열 ["w"] 는 키로 쓰이면 "w" 로 읽힌다
  if (typeof p.can !== "string" || !Object.prototype.hasOwnProperty.call(MEMBER_CAN, p.can)) return null;
  // links: 없으면 폴더 안의 바로가기가 폴더 밖을 가리킬 때 따라가지 않는다(실경로 검사). "follow" 만 예외 —
  // 지금의 팀원처럼 주인이 건 바로가기를 그대로 여는 토큰. 모르는 값은 받지 않는다.
  if (p.links !== undefined && p.links !== "follow") return null;
  // 아는 것만 옮긴다 — 이 열쇠는 회사(주인)의 열쇠에서 나오므로, 토큰에 끼워 넣은 다른 이름이 아래에서 뜻을 갖게 되면 안 된다
  return { sub: p.sub, dir: p.dir, can: p.can, ...(p.links ? { links: p.links } : {}) };
}
// Bearer 로만 받는다. 쿼리 토큰은 주소에 남으므로 파일 서빙(<img> · <video> 는 헤더를 못 붙인다)에만.
function memberFromReq(req, apiKey) {
  const auth = req.headers["authorization"];
  if (auth && auth.startsWith("Bearer ")) {
    const p = verifyMemberJwt(auth.slice(7), apiKey);
    if (p) return p;
  }
  const u = new URL(req.url, "http://localhost");
  if (u.pathname === "/api/docs/file" && req.method === "GET") {
    const p = verifyMemberJwt(u.searchParams.get("token"), apiKey);
    if (p) return p;
  }
  return null;
}
// ── 개인 공간 토큰: 직원 본인이 회사 맥에 있는 자기 폴더를 연다 (2026-12-28 기업용 4턴째) ──
// 웹 lib/jwt.ts createSpaceToken 과 짝. 서명 열쇠는 그 사람의 폴더에만 있는 값(members/<번호>/files.key — 회사 비서에게 닫힌 폴더)에서
// 파생하므로 회사 열쇠로는 만들지 못한다. 할 수 있는 일은 member 토큰과 같은 표(MEMBER_ROUTES)이고, all 토큰은 전부 묶어 받기 하나뿐이다.
const SPACE_KEY_LABEL = "pv-space-v1";
const SPACE_ARCHIVE = "/api/docs/archive";
function verifySpaceJwt(token) {
  if (typeof token !== "string" || !token) return null;
  let sub;
  try { sub = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString()).sub; } catch { return null; }
  if (typeof sub !== "string" || !/^[1-9]\d{0,9}$/.test(sub)) return null;   // 폴더 이름으로 쓴다
  let key;
  try { key = fs.readFileSync(path.join(MEMBERS_DIR, sub, "files.key"), "utf-8").trim(); } catch { return null; }
  if (!key) return null;
  const p = verifyJwt(token, crypto.createHmac("sha256", key).update(SPACE_KEY_LABEL).digest("hex"));
  if (!p || p.scope !== "space") return null;
  const now = Math.floor(Date.now() / 1000);
  if (typeof p.exp !== "number" || !(p.exp > now) || p.exp - now > MEMBER_MAX_TTL) return null;
  const root = path.join(MEMBERS_DIR, sub, "projects");
  // 그 사람의 비서가 projects 를 다른 폴더로 가는 바로가기로 바꿔 놓았으면 그 다른 폴더가 「자기 폴더」가 된다 — 제자리의 폴더일 때만
  if (realOf(root) !== path.join(realOf(MEMBERS_DIR) || "", sub, "projects")) return null;
  if (p.all === true) return { sub, all: true, spaceRoot: root };
  if (p.all !== undefined || typeof p.dir !== "string" || !path.isAbsolute(p.dir) || !["r", "w"].includes(p.can)) return null;
  return { sub, dir: p.dir, can: p.can, spaceRoot: root };
}
/** 주소에 실은 토큰은 파일 하나 열기 · 묶어 받기에만 (memberFromReq 와 같은 까닭) */
function spaceFromReq(req) {
  if (CLOUD_MODE) return null;
  const auth = req.headers["authorization"];
  if (auth && auth.startsWith("Bearer ")) return verifySpaceJwt(auth.slice(7));
  const u = new URL(req.url, "http://localhost");
  return req.method === "GET" && (u.pathname === "/api/docs/file" || u.pathname === SPACE_ARCHIVE) ? verifySpaceJwt(u.searchParams.get("token")) : null;
}
// ── 개인 공간 요청은 사람마다 따로 띄운 막힌 프로세스가 처리한다 ──
// 경로를 검사하고 여는 사이에 그 사람의 비서가 폴더를 회사 폴더로 가는 바로가기로 바꿔치기할 수 있다. 검사를 아무리 해도 그 틈은 남으므로
// 파일을 여는 프로세스가 처음부터 자기 폴더 밖을 열 수 없게 한다(맥의 sandbox-exec — 읽기 막이 daemon/read_guard.py 와 같은 장치).
const SPACE_TAR = realOf("/usr/bin/tar") || "/usr/bin/tar"; // 맥에서는 bsdtar 로 가는 바로가기다 — 막이는 실제 파일을 본다
const SPACE_IDLE_MS = 5 * 60 * 1000;
const spaceProcs = new Map(); // 번호 → { proc, port: Promise<number>, busy, last }
function spaceProfile(id) {
  const q = (p) => JSON.stringify(p); // 큰따옴표 · 역슬래시만 벗어나면 된다
  const real = (p) => realOf(p) || p;
  const mine = path.join(real(MEMBERS_DIR), id); // 여기부터 아래는 바로가기를 풀지 않는다 — 풀면 바꿔치기한 곳이 열린다
  const node = real(process.execPath), self = real(__filename);
  const work = [path.join(mine, "projects"), path.join(mine, "tmp")];
  const reads = [path.join(mine, "files.key"), node, self];
  const libs = [path.join(path.dirname(path.dirname(node)), "lib")];
  const ups = new Set();
  for (const p of [...work, ...reads, ...libs]) for (let d = path.dirname(p); d !== path.dirname(d); d = path.dirname(d)) ups.add(d);
  return ["(version 1)", "(allow default)",
    "(deny network-outbound)", "(deny process-exec*)", `(allow process-exec* (literal ${q(node)}) (literal ${q(SPACE_TAR)}))`,
    `(deny file-read* ${["/Users", "/Volumes", "/private/tmp", "/private/var/folders", real(os.homedir()), real(CONFIG_DIR)].map((p) => `(subpath ${q(p)})`).join(" ")})`,
    "(deny file-write*)", '(allow file-write* (literal "/dev/null"))',
    `(allow file-read-metadata ${[...ups].map((p) => `(literal ${q(p)})`).join(" ")})`,
    `(allow file-read* ${reads.map((p) => `(literal ${q(p)})`).join(" ")} ${libs.map((p) => `(subpath ${q(p)})`).join(" ")})`,
    `(allow file-read* file-write* ${work.map((p) => `(subpath ${q(p)})`).join(" ")})`].join("\n");
}
function spaceProcess(id) {
  const old = spaceProcs.get(id);
  if (old) return old;
  const tmp = path.join(realOf(MEMBERS_DIR) || MEMBERS_DIR, id, "tmp");
  try { fs.mkdirSync(tmp, { mode: 0o700 }); } catch { /* 이미 있다 */ }
  const proc = spawn("/usr/bin/sandbox-exec", ["-p", spaceProfile(id), realOf(process.execPath) || process.execPath, realOf(__filename) || __filename, "--port", "0", "--config-dir", CONFIG_DIR],
    { cwd: "/", stdio: ["pipe", "pipe", "ignore"], env: { PATH: "/usr/bin:/bin", LANG: "en_US.UTF-8", HOME: os.homedir(), TMPDIR: tmp, PV_PORTAL_HOST: "127.0.0.1", PV_SPACE_ONLY: id } });
  const entry = { proc, busy: 0, last: Date.now() };
  entry.port = new Promise((resolve, reject) => {
    let out = "";
    const timer = setTimeout(() => { proc.kill(); reject(new Error("no answer in 10s")); }, 10_000);
    proc.stdout.on("data", (c) => {
      out = (out + c).slice(-4000);
      const m = out.match(/PV_SPACE_PORT (\d+)\n/);
      if (m) { clearTimeout(timer); resolve(Number(m[1])); }
    });
    proc.on("error", (e) => { clearTimeout(timer); reject(e); });
    proc.on("exit", (code) => { clearTimeout(timer); if (spaceProcs.get(id) === entry) spaceProcs.delete(id); reject(new Error(`exited (${code})`)); });
  });
  entry.port.catch((e) => { if (spaceProcs.get(id) === entry) spaceProcs.delete(id); console.error(`[space] ${id}: ${e.message}`); });
  proc.stdin.on("error", () => {});
  spaceProcs.set(id, entry);
  return entry;
}
async function serveSpace(req, res, id) {
  const fail = (status, error) => { if (res.headersSent) return res.destroy(); res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify({ error })); };
  if (process.platform !== "darwin") return fail(501, "개인 공간의 파일은 맥에서만 열 수 있습니다");
  const entry = spaceProcess(id);
  entry.busy++;
  let left = false;
  const leave = () => { if (!left) { left = true; entry.busy--; entry.last = Date.now(); } };
  res.on("close", leave);
  let port;
  try { port = await entry.port; } catch { return fail(503, "파일을 열 준비를 하지 못했습니다. 잠시 뒤 다시 해 주세요."); }
  const headers = { ...req.headers };
  delete headers.cookie; delete headers["x-api-key"]; // 회사 주인의 자격은 넘기지 않는다
  const up = http.request({ host: "127.0.0.1", port, method: req.method, path: req.url, headers }, (r) => {
    if (res.destroyed) return r.destroy();
    res.writeHead(r.statusCode, r.headers);
    r.pipe(res);
    r.on("error", () => res.destroy());
    r.on("aborted", () => res.destroy());
  });
  up.on("error", (e) => { console.error(`[space] ${id}: ${e.message}`); fail(502, "파일을 여는 중에 끊겼습니다. 다시 해 주세요."); });
  res.on("close", () => up.destroy());
  req.pipe(up);
}
if (!SPACE_ONLY) setInterval(() => {
  for (const [id, e] of spaceProcs) if (!e.busy && Date.now() - e.last > SPACE_IDLE_MS) { spaceProcs.delete(id); e.proc.kill(); }
}, 60_000).unref();

/** 개인 공간의 파일 전부를 zip 으로 흘려보낸다. 바로가기는 따라가지 않고 바로가기 그대로 넣는다. */
function serveSpaceArchive(req, res, root) {
  const plain = (status, text) => { res.writeHead(status, { "Content-Type": "text/plain; charset=utf-8" }); res.end(text); };
  let some = false;
  try { some = fs.readdirSync(root).length > 0; } catch { /* 아직 아무것도 만들지 않았다 */ }
  if (!some) return plain(404, "내려받을 파일이 없습니다.");
  // 맥의 tar 는 zip 도 만든다. 한글 이름이 윈도우에서 깨지지 않으려면 UTF-8 로케일이 있어야 한다(이름에 UTF-8 표시가 붙는다)
  let proc;
  try {
    proc = spawn(SPACE_TAR, ["--format", "zip", "--no-mac-metadata", "--exclude", "node_modules", "-cf", "-", "."],
      { cwd: root, env: { PATH: "/usr/bin:/bin", LC_ALL: "en_US.UTF-8" }, stdio: ["ignore", "pipe", "ignore"] });
  } catch { return plain(500, "파일을 묶지 못했습니다."); }
  proc.on("error", (e) => { console.error("[space] archive failed:", e.message); if (!res.headersSent) plain(500, "파일을 묶지 못했습니다."); else res.destroy(); });
  proc.once("spawn", () => {
    const day = new Date(Date.now() + 9 * 3600_000).toISOString().slice(0, 10);
    res.writeHead(200, { "Content-Type": "application/zip", "Cache-Control": "no-store",
      "Content-Disposition": `attachment; filename="files-${day}.zip"; filename*=UTF-8''${encodeURIComponent(`내 파일 ${day}.zip`)}` });
    proc.stdout.pipe(res);
  });
  res.on("close", () => { if (proc.exitCode === null) proc.kill(); });   // 받다가 끊으면 묶기도 멈춘다
}

function memberDirIs(member, d) {
  return typeof d === "string" && d !== "" && path.resolve(d) === path.resolve(member.dir);
}

function verifyAuth(req) {
  if (SPACE_ONLY) {   // 하위 프로세스: 그 사람의 토큰 말고는 아무것도 받지 않는다(같은 맥의 다른 프로그램이 이 포트에 곧바로 와도)
    const own = spaceFromReq(req);
    if (!own || own.sub !== SPACE_ONLY) return false;
    req.pvSpace = own;
    return true;
  }
  if (CLOUD_MODE) {
    // 클라우드: host_key 헤더만 인정 (웹 프록시 전용).
    // 로컬호스트 바이패스 금지 — 호스트 위 pv유저 프로세스의 타 유저 접근 차단.
    return !!CLOUD_HOST_KEY && req.headers["x-host-key"] === CLOUD_HOST_KEY;
  }
  // 공유 맥 모드 테넌트 스코프: localhost 바이패스 없음, 그 유저의 api_key 로만 인증
  const tenant = tenantFromReq(req);
  if (tenant) {
    const tKey = tenantApiKey(tenant);
    if (!tKey) return false;
    const tCookies = parseCookies(req);
    const tSession = tCookies["pv_session"];
    if (tSession && sessions.has(tSession)) {
      const s = sessions.get(tSession);
      if (s.expiresAt > Date.now() && s.tenant === tenant.name) {
        s.expiresAt = Date.now() + SESSION_MAX_AGE * 1000;
        saveSessions();
        return true;
      }
    }
    const tHeaderKey = req.headers["x-api-key"];
    if (tHeaderKey && tHeaderKey === tKey) return true;
    const tAuth = req.headers["authorization"];
    if (tAuth && tAuth.startsWith("Bearer ")) {
      const jwt = tAuth.slice(7);
      if (jwt === tKey) return true;
      const p = verifyJwt(jwt, tKey);
      if (p && jwtScopeAllows(p, req)) return true;
    }
    const tUrl = new URL(req.url, "http://localhost");
    const tToken = tUrl.searchParams.get("token");
    const tPayload = tToken ? verifyJwt(tToken, tKey) : null;
    if (tPayload && jwtScopeAllows(tPayload, req)) return true;
    // member 토큰(이 테넌트의 파생 열쇠) — 맨 끝에서만 본다. 범위는 요청 진입부가 좁힌다(req.pvMember).
    const tMember = memberFromReq(req, tKey);
    if (tMember) { req.pvMember = tMember; return true; }
    return false;
  }

  // 개인 공간 토큰 — 맨 앞에서 본다: 회사 주인의 로그인이 있는 브라우저로 왔어도 그 토큰의 범위로 좁힌다(주인의 자격으로는 어차피 닫혀 있다)
  const space = spaceFromReq(req);
  if (space) { req.pvSpace = space; return true; }

  // 로컬 요청은 인증 불필요 — 로컬 = 이 머신의 루프백 + (공유 맥이면) 포탈 계정의 프로세스. isTrustedLocal 참고.
  // 공유 맥에서는 그 판정(lsof)이 비싸므로 자격증명을 먼저 보고, 아무것도 없을 때 맨 끝에서만 묻는다.
  if (!MULTI_MODE && isTrustedLocal(req)) return true;

  const config = loadConfig();
  const apiKey = config.api_key;
  if (!apiKey) return MULTI_MODE && isTrustedLocal(req);

  // 1. 세션 쿠키 인증 (접속 시마다 만료 연장)
  const cookies = parseCookies(req);
  const sessionToken = cookies["pv_session"];
  if (sessionToken && sessions.has(sessionToken)) {
    const session = sessions.get(sessionToken);
    // 테넌트 세션은 소유자 스코프에서 무효 (공유 맥 크로스유저 차단) — 삭제하지 않고 무시만
    if (!session.tenant) {
      if (session.expiresAt > Date.now()) {
        session.expiresAt = Date.now() + SESSION_MAX_AGE * 1000;
        saveSessions();
        return true;
      }
      sessions.delete(sessionToken); // 만료된 세션 정리
    }
  }

  // 2. X-Api-Key 헤더 (데몬 호출용)
  const xApiKey = req.headers["x-api-key"];
  if (xApiKey && xApiKey === apiKey) return true;

  // 3. Authorization: Bearer JWT (브라우저 직접 통신용)
  const authHeader = req.headers["authorization"];
  if (authHeader && authHeader.startsWith("Bearer ")) {
    const jwt = authHeader.slice(7);
    // raw api_key 일치도 허용 (하위 호환)
    if (jwt === apiKey) return true;
    // JWT 검증 + scope 권한 (share 토큰은 공유 뷰어 경로만)
    const bearerPayload = verifyJwt(jwt, apiKey);
    if (bearerPayload && jwtScopeAllows(bearerPayload, req)) return true;
  }

  // 4. Query parameter token (공유 링크용)
  const urlObj = new URL(req.url, `http://localhost`);
  const queryToken = urlObj.searchParams.get("token");
  const queryPayload = queryToken ? verifyJwt(queryToken, apiKey) : null;
  if (queryPayload && jwtScopeAllows(queryPayload, req)) return true;

  // 5. member 토큰(파생 열쇠) — 다른 자격이 하나도 없을 때만. 범위는 요청 진입부가 좁힌다(req.pvMember).
  const member = memberFromReq(req, apiKey);
  if (member) { req.pvMember = member; return true; }

  return MULTI_MODE && isTrustedLocal(req);
}

// JWT auth → 세션 쿠키 발급, 302 redirect
function handleAuthCallback(req, res, url) {
  const authToken = url.searchParams.get("auth");
  if (!authToken) return false;

  // 공유 맥 모드: 테넌트 호스트면 그 유저의 api_key 로 검증하고 테넌트 세션 발급
  const cbTenant = tenantFromReq(req);
  const apiKey = cbTenant ? tenantApiKey(cbTenant) : loadConfig().api_key;
  if (!apiKey) {
    res.writeHead(401, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: "API key not configured" }));
    return true;
  }

  const payload = verifyJwt(authToken, apiKey);
  if (!payload) {
    res.writeHead(401, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: "유효하지 않거나 만료된 토큰" }));
    return true;
  }

  // 세션 쿠키(7일 · 전체 권한)는 포탈 진입 토큰으로만 만든다. 공유 링크 토큰(scope="share")이나
  // 앞으로 생길 좁은 scope 토큰이 ?auth= 로 전체 세션이 되면 scope 제한이 통째로 무력해진다.
  // scope 없음은 구버전 포탈 진입 토큰(웹이 api_key 로만 만든다)이라 그대로 받는다.
  if (payload.scope && payload.scope !== "portal") {
    res.writeHead(403, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: "이 토큰으로는 로그인할 수 없습니다" }));
    return true;
  }

  // 세션 생성 (테넌트 세션은 tenant 표시 — 소유자/타 테넌트 스코프에서 무효)
  const sessionToken = generateSessionToken();
  sessions.set(sessionToken, {
    createdAt: Date.now(),
    expiresAt: Date.now() + SESSION_MAX_AGE * 1000,
    ...(cbTenant ? { tenant: cbTenant.name } : {}),
  });
  saveSessions();

  // 쿠키 세팅 + 깨끗한 URL로 리다이렉트
  const redirectUrl = url.pathname || "/";
  res.writeHead(302, {
    Location: redirectUrl,
    "Set-Cookie": `pv_session=${sessionToken}; HttpOnly; Secure; SameSite=Lax; Max-Age=${SESSION_MAX_AGE}; Path=/`,
  });
  res.end();
  return true;
}

// 만료 세션 정리 (1시간마다)
setInterval(() => {
  const now = Date.now();
  let changed = false;
  for (const [token, session] of sessions) {
    if (session.expiresAt <= now) { sessions.delete(token); changed = true; }
  }
  if (changed) saveSessions();
}, 3600000);

// ─── Docs Search ────────────────────────────────────

function apiDocsSearch(docsDir, query, tenant) {
  const validated = validateDocsDir(docsDir, tenant);
  if (!validated) return { error: "접근 불가 경로" };
  if (!fs.existsSync(validated)) return { results: [], total: 0 };
  if (!query || !query.trim()) return { results: [], total: 0 };

  const q = query.trim().toLowerCase();
  const TEXT_EXTS = new Set([
    ".md", ".txt", ".csv", ".json", ".yaml", ".yml", ".toml",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".html", ".xml",
    ".sh", ".bash", ".zsh", ".sql", ".env", ".ini", ".cfg",
    ".rs", ".go", ".java", ".c", ".cpp", ".h", ".rb", ".php",
    ".swift", ".kt", ".r", ".lua", ".pl", ".ex", ".exs",
  ]);
  const MAX_FILE_SIZE = 1024 * 1024;
  const MAX_RESULTS = 100;
  const SNIPPET_CONTEXT = 60;

  const results = [];
  const scopeRoot = docsScopeRoot(validated, tenant);
  const memberRoot = memberRootOf(tenant);

  function scan(dir, prefix) {
    if (results.length >= MAX_RESULTS) return;
    try {
      const entries = fs.readdirSync(dir, { withFileTypes: true });
      for (const entry of entries) {
        if (results.length >= MAX_RESULTS) return;
        if (entry.name.startsWith(".")) continue;
        const fullPath = path.join(dir, entry.name);
        const relPath = prefix ? `${prefix}/${entry.name}` : entry.name;
        // tenant/cloud/member: never read through a link that leaves the scope root
        if ((scopeRoot || memberRoot) && entry.isSymbolicLink() && !(realInside(scopeRoot, fullPath) && realInside(memberRoot, fullPath))) continue;
        if (!entry.isFile() && shutBySpaces(fullPath, tenant)) continue;

        if (entry.isDirectory()) {
          scan(fullPath, relPath);
          continue;
        }

        const ext = path.extname(entry.name).toLowerCase();
        const titleMatch = entry.name.toLowerCase().includes(q);
        const canReadContent = TEXT_EXTS.has(ext);
        const contentMatches = [];

        if (canReadContent) {
          try {
            const stat = fs.statSync(fullPath);
            if (stat.size <= MAX_FILE_SIZE) {
              const content = fs.readFileSync(fullPath, "utf-8");
              const lines = content.split("\n");
              for (let i = 0; i < lines.length; i++) {
                if (contentMatches.length >= 3) break;
                const idx = lines[i].toLowerCase().indexOf(q);
                if (idx !== -1) {
                  const line = lines[i];
                  const start = Math.max(0, idx - SNIPPET_CONTEXT);
                  const end = Math.min(line.length, idx + q.length + SNIPPET_CONTEXT);
                  contentMatches.push({
                    line: i + 1,
                    text: (start > 0 ? "..." : "") + line.slice(start, end) + (end < line.length ? "..." : ""),
                  });
                }
              }
            }
          } catch { /* skip unreadable files */ }
        }

        if (titleMatch || contentMatches.length > 0) {
          let fileType = "file";
          const IMAGE_EXTS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"]);
          if (ext === ".md") fileType = "doc";
          else if (IMAGE_EXTS.has(ext)) fileType = "image";
          else if (TEXT_EXTS.has(ext)) fileType = "text";

          const stat = fs.statSync(fullPath);
          results.push({
            title: ext === ".md" ? entry.name.replace(/\.md$/, "") : entry.name,
            file_path: relPath,
            type: fileType,
            title_match: titleMatch,
            matches: contentMatches,
            modified: stat.mtime.toISOString(),
          });
        }
      }
    } catch { /* skip unreadable dirs */ }
  }

  scan(validated, "");
  results.sort((a, b) => {
    if (a.title_match !== b.title_match) return a.title_match ? -1 : 1;
    return new Date(b.modified).getTime() - new Date(a.modified).getTime();
  });

  return { results, total: results.length };
}

// ─── Server ──────────────────────────────────────────

const server = http.createServer((req, res) => {
  const url = new URL(req.url, `http://localhost:${PORT}`);
  const pathname = url.pathname;

  // CORS — 특정 origin만 허용 (브라우저 직접 통신)
  // 중앙(www/canary) + 모든 자체호스팅 인스턴스({username}.peter-voice.site)를 허용.
  // peter-voice.site 존은 본사 소유라 서브도메인 전체 허용이 안전.
  const ALLOWED_ORIGINS = ["https://canary.peter-voice.site", "https://www.peter-voice.site", "http://localhost:3001"];
  const PV_SUBDOMAIN = /^https:\/\/[a-z0-9-]+\.peter-voice\.site$/;
  const origin = req.headers.origin;
  if (origin && (ALLOWED_ORIGINS.includes(origin) || PV_SUBDOMAIN.test(origin))) {
    res.setHeader("Access-Control-Allow-Origin", origin);
    res.setHeader("Access-Control-Allow-Credentials", "true");
  } else if (!origin) {
    // origin 없는 요청 (같은 도메인, curl 등) 허용
    res.setHeader("Access-Control-Allow-Origin", "*");
  }
  res.setHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type, X-Api-Key, Authorization, Range");
  res.setHeader("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges, Content-Disposition");
  res.setHeader("Access-Control-Allow-Private-Network", "true");
  if (req.method === "OPTIONS") { res.writeHead(204); res.end(); return; }

  // JSON helper
  const json = (data, status = 200) => {
    res.writeHead(status, { "Content-Type": "application/json" });
    res.end(JSON.stringify(data));
  };

  // JWT auth callback: ?auth=JWT → 세션 쿠키 발급 후 리다이렉트
  if (url.searchParams.has("auth")) {
    if (handleAuthCallback(req, res, url)) return;
  }

  // Auth check: 모든 경로에 인증 적용 (localhost는 스킵)
  if (!verifyAuth(req)) {
    return json({ error: "인증 필요" }, 401);
  }

  // member 토큰 초크포인트: 허용 목록의 경로 · 메서드만, 토큰의 권한(can) 안에서, 토큰의 폴더(dir)로만.
  // GET 의 dir 은 여기서 본다. POST 의 dir · targetDir 은 readBody 가, 올리기 폼의 dir 은 upload 핸들러가 본다.
  // 개인 공간 요청은 이 프로세스가 파일을 만지지 않고 그 사람의 막힌 하위 프로세스에 넘긴다.
  const space = req.pvSpace || null;
  if (space && !SPACE_ONLY) return serveSpace(req, res, space.sub);
  const member = space || req.pvMember || null;
  if (member) {
    const need = Object.prototype.hasOwnProperty.call(MEMBER_ROUTES, `${req.method} ${pathname}`) ? MEMBER_ROUTES[`${req.method} ${pathname}`] : null;
    const memberWho = String(member.sub).replace(/[^\w.@-]/g, "_").slice(0, 20); // 로그용 — 줄바꿈 등은 지운다
    const dirOk = !(space && space.all) && (req.method !== "GET" || memberDirIs(member, url.searchParams.get("dir")));
    if (space && space.all && req.method === "GET" && pathname === SPACE_ARCHIVE) return serveSpaceArchive(req, res, space.spaceRoot);
    if (!need || MEMBER_CAN[member.can] < MEMBER_CAN[need] || !dirOk) {
      console.log(`[member] denied sub=${memberWho} can=${member.can} ${req.method} ${pathname.slice(0, 80)}`);
      return json({ error: need && dirOk ? "권한이 없습니다" : "접근 불가 경로" }, 403);
    }
    if (req.method !== "GET") console.log(`[member] sub=${memberWho} can=${member.can} ${req.method} ${pathname}`);
  }

  // 클라우드 모드: docs API + 브라우저 인계 + 회의 API만 노출 (공유/사이트/기타 로컬 기능 차단)
  // 회의 API 는 핸들러 내부(meetingCtx)에서 dir 필수 + 유저별 격리를 강제한다.
  if (CLOUD_MODE && !pathname.startsWith("/api/docs") && !pathname.startsWith("/api/browser")
      && !pathname.startsWith("/api/meetings") && pathname !== "/api/graph") {
    return json({ error: "cloud mode: not available" }, 404);
  }
  // 클라우드 모드: 쿼리 dir 중앙 검증 (일부 핸들러가 개별 검증을 생략하므로 초크포인트 필수)
  if (CLOUD_MODE) {
    const qDir = url.searchParams.get("dir");
    if (qDir && !validateDocsDir(qDir)) {
      return json({ error: "접근 불가 경로" }, 403);
    }
  }

  // 공유 맥 모드 테넌트 요청: docs API 만 노출 + dir 을 그 유저 홈 하위로 강제 (초크포인트)
  const reqTenant = tenantFromReq(req);
  const tenantRoot = reqTenant ? path.resolve(reqTenant.home) + path.sep : null;
  // 문서 핸들러에 넘기는 범위: 테넌트 그대로, member 요청이면 거기에 폴더 뿌리를 더한다(links:"follow" 는 더하지 않는다).
  const docScope = member && member.links !== "follow"
    ? { ...(reqTenant || {}), memberRoot: path.resolve(member.dir), ...(space ? { spaceRoot: space.spaceRoot } : {}) }
    : reqTenant;
  if (reqTenant) {
    // 브라우저 인계(프레임·입력)는 테넌트 자기 포트(cdpPortForTenant)로만 가므로 연다 — 막혀 있으면 테넌트 인계 화면이
    // 영원히 검다(지원#255). 그 밖의 경로는 그대로 닫는다.
    const tenantBrowserRoute = (pathname === "/api/browser/frame" && req.method === "GET") ||
      (pathname === "/api/browser/input" && req.method === "POST");
    if (!pathname.startsWith("/api/docs") && pathname !== "/share" && !tenantBrowserRoute
        && pathname !== "/api/auth/sessions/clear") {
      return json({ error: "shared portal: not available" }, 404);
    }
    const qDir = url.searchParams.get("dir");
    if (qDir && !path.resolve(qDir).startsWith(tenantRoot)) {
      return json({ error: "접근 불가 경로" }, 403);
    }
  }

  // Read body helper
  const readBody = () => new Promise((resolve) => {
    let body = "";
    let tooBig = false;
    req.on("data", c => {
      if (tooBig) return;
      body += c;
      // member 토큰의 JSON 본문은 25MB 까지 (문서 쓰기 본문. 넘으면 버리고 400)
      if (member && body.length > 25 * 1024 * 1024) { tooBig = true; body = ""; }
    });
    req.on("end", () => {
      try {
        if (tooBig) return resolve({});
        const parsed = JSON.parse(body);
        // 클라우드 모드: body.dir 도 중앙 검증 — 무효면 dir 제거 (핸들러가 400 처리)
        if (CLOUD_MODE && parsed && parsed.dir && !validateDocsDir(parsed.dir)) {
          delete parsed.dir;
        }
        // 공유 맥 모드: body.dir 도 테넌트 홈 하위 강제
        if (reqTenant && parsed && parsed.dir && !path.resolve(parsed.dir).startsWith(tenantRoot)) {
          delete parsed.dir;
        }
        // member 토큰: 본문의 dir · targetDir 은 토큰의 폴더와 같아야 한다 — 다르면 지운다(핸들러가 400).
        // 객체가 아닌 본문(null · 배열 · 글자)은 빈 객체로 — 핸들러의 구조 분해가 던지지 않게.
        if (member) {
          if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return resolve({});
          for (const k of ["dir", "targetDir"]) {
            if (parsed[k] != null && !memberDirIs(member, parsed[k])) delete parsed[k];
          }
        }
        resolve(parsed);
      } catch { resolve({}); }
    });
  });

  // Routes
  if (pathname === "/" && req.method === "GET") {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(renderHTML(req));
  }
  else if (pathname === "/api/terminal/capture" && req.method === "GET") {
    // 터미널 화면(+스크롤백) 텍스트를 평문으로 반환 — 웹에서 선택/복사용
    // (claude TUI는 화면을 계속 다시 그려 xterm 선택이 지워지므로, 캡처 방식이 안정적)
    // 인증: X-Api-Key 헤더(서버 간) 또는 단기 JWT(?token=, 브라우저용).
    // raw 키를 URL 쿼리(?key=)로 받는 방식은 로그 잔존 위험으로 제거 (2026-08-06 보안 점검).
    const capCfg = loadConfig();
    const capHeaderKey = req.headers["x-api-key"];
    const capToken = url.searchParams.get("token");
    const capAuthed = (capHeaderKey && capHeaderKey === capCfg.api_key) ||
      (capToken && jwtIsFullScope(verifyJwt(capToken, capCfg.api_key)));
    if (!capAuthed) { res.writeHead(401); res.end("Unauthorized"); return; }
    const project = url.searchParams.get("project") || "general";
    const branch = url.searchParams.get("branch") || null;
    const mode = url.searchParams.get("mode") === "shell" ? "shell" : "claude";
    const sessionKey = mode === "shell" ? "__shell__" : getSessionKey(project, branch);
    const cap = spawnSync(TMUX_CMD, ["capture-pane", "-p", "-S", "-2000", "-t", sessionKey], { env: PORTAL_ENV, maxBuffer: 8 * 1024 * 1024 });
    if (cap.status !== 0) {
      res.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
      res.end("(세션을 찾을 수 없습니다)");
      return;
    }
    // 끝부분의 빈 줄 정리
    const text = cap.stdout.toString().replace(/\n+$/, "\n");
    res.writeHead(200, { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-cache" });
    res.end(text);
  }
  else if (pathname === "/api/sites" && req.method === "GET") {
    json(apiSites());
  }
  else if (pathname === "/api/projects" && req.method === "GET") {
    json(apiProjects());
  }
  else if (pathname === "/api/system" && req.method === "GET") {
    json(apiSystem());
  }
  else if (pathname === "/api/browse" && req.method === "GET") {
    const dir = url.searchParams.get("dir") || "";
    json(apiBrowse(dir));
  }
  else if (pathname.startsWith("/api/logs/") && req.method === "GET") {
    const id = pathname.split("/api/logs/")[1];
    json(apiLogs(decodeURIComponent(id)));
  }
  // Docs API: /api/docs/all — 전체 프로젝트 docs 트리 (테넌트면 그 유저 베이스로)
  else if (pathname === "/api/docs/all" && req.method === "GET") {
    json(reqTenant ? apiDocsAll(reqTenant.configDir, reqTenant.home, reqTenant) : apiDocsAll());
  }
  // Docs API: /api/docs/search — 문서 검색 (dir + q 쿼리 파라미터)
  else if (pathname === "/api/docs/search" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    const q = url.searchParams.get("q");
    if (!dir) return json({ error: "dir 파라미터 필요" }, 400);
    if (!q) return json({ results: [], total: 0 });
    json(apiDocsSearch(dir, q, docScope));
  }
  // Docs API: /api/docs — 문서 목록 (dir 쿼리 파라미터)
  else if (pathname === "/api/docs" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    if (!dir) return json({ error: "dir 파라미터 필요" }, 400);
    json(apiDocsList(dir, docScope));
  }
  // Docs API: /api/docs/read — 문서 내용 (dir + path 쿼리 파라미터)
  else if (pathname === "/api/docs/read" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    const docPath = url.searchParams.get("path");
    if (!dir || !docPath) return json({ error: "dir, path 파라미터 필요" }, 400);
    json(apiDocsRead(dir, docPath, docScope));
  }
  // Docs API: /api/docs/file — 바이너리 파일 서빙
  else if (pathname === "/api/docs/file" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    const filePath = url.searchParams.get("path");
    if (!dir || !filePath) return json({ error: "dir, path 파라미터 필요" }, 400);
    serveDocsFile(res, dir, filePath, {
      range: req.headers.range,
      download: url.searchParams.get("download") === "1",
      tenant: docScope,
    });
  }
  // Docs API: /api/docs/mkdir — 폴더 생성
  else if (pathname === "/api/docs/mkdir" && req.method === "POST") {
    readBody().then(body => {
      const { dir, name } = body;
      if (!dir || !name) return json({ error: "dir, name 필요" }, 400);
      json(apiDocsMkdir(dir, name, docScope));
    });
  }
  // Docs API: /api/docs/upload — 파일 업로드 (스트리밍 + 청크 지원)
  else if (pathname === "/api/docs/upload" && req.method === "POST") {
    const MAX_FILE_SIZE = 1024 * 1024 * 1024; // 1GB (2026-08-27 Sean: 본인 환경이라 상한 완화, 500MB→1GB)
    parseMultipartStreaming(req, MAX_FILE_SIZE).then(({ fields, file }) => {
      if (!fields.dir || !file) { if (file && file.tempPath) try { fs.unlinkSync(file.tempPath); } catch {} return json({ error: "dir, file 필요" }, 400); }
      // member 토큰: 폼의 dir 은 토큰의 폴더와 같아야 한다 (폼은 진입부 초크포인트 · readBody 를 거치지 않는다)
      const validated = (member && !memberDirIs(member, fields.dir)) ? null : validateDocsDir(fields.dir, docScope);
      if (!validated) { if (file.tempPath) try { fs.unlinkSync(file.tempPath); } catch {} return json({ error: "접근 불가 경로" }, 403); }
      const subpath = fields.path || "";
      // member can "u"(올리기만): 있는 파일을 덮지 못하고, 브라우저가 포탈 주소에서 실행하는 형식은 못 올린다
      // (주인이 그 파일을 열면 주인의 세션으로 스크립트가 돈다). "w" 는 지금의 편집자와 같다.
      const uploadOnly = !!member && member.can === "u";
      const uploadRefusal = (targetPath) => {
        if (!uploadOnly) return null;
        if (MEMBER_ACTIVE_EXTS.has(path.extname(targetPath).toLowerCase())) return "이 형식의 파일은 올릴 수 없습니다";
        // lstat 이 던지면(경로 중간이 파일 = ENOTDIR 등) 올릴 수 없는 자리다 — 통과시키지 않는다
        try { if (fs.lstatSync(targetPath, { throwIfNoEntry: false })) return "같은 이름의 파일이 이미 있습니다"; }
        catch { return "올릴 수 없는 경로입니다"; }
        return null;
      };

      // ── 청크 업로드 모드 ──
      if (fields.uploadId) {
        const chunkIdx = parseInt(fields.chunkIndex || "0");
        const totalChunks = parseInt(fields.totalChunks || "1");
        const chunkDir = path.join(os.tmpdir(), "pv-chunks");
        fs.mkdirSync(chunkDir, { recursive: true });
        // member 의 조각은 이름을 따로 쓴다 — 남(주인 · 다른 사람)이 올리는 중인 조각에 덧붙이지 못하게
        const chunkOwner = member ? "m" + crypto.createHash("sha256").update(`${member.sub}\n${member.dir}`).digest("hex").slice(0, 16) + "-" : "";
        const chunkFile = path.join(chunkDir, `${chunkOwner}${fields.uploadId}.part`);
        // uploadId is client input: it must name a file directly inside chunkDir (no "/" or "..")
        if (path.dirname(chunkFile) !== chunkDir) { try { fs.unlinkSync(file.tempPath); } catch {} return json({ error: "잘못된 uploadId" }, 400); }
        try {
          if (chunkIdx === 0) fs.copyFileSync(file.tempPath, chunkFile);
          else fs.appendFileSync(chunkFile, fs.readFileSync(file.tempPath));
          fs.unlinkSync(file.tempPath);
          if (chunkIdx < totalChunks - 1) return json({ ok: true, chunk: chunkIdx });
          // 마지막 청크 — 최종 위치로 이동
          const stat = fs.statSync(chunkFile);
          if (stat.size > MAX_FILE_SIZE) { fs.unlinkSync(chunkFile); return json({ error: "1GB 초과" }, 413); }
          const targetDir = subpath ? path.join(validated, path.dirname(subpath)) : validated;
          const fileName = subpath ? path.basename(subpath) : file.filename;
          const targetPath = path.resolve(targetDir, fileName);
          if (!docsPathOk(validated, targetPath, docScope)) { fs.unlinkSync(chunkFile); return json({ error: "접근 불가 경로" }, 403); }
          const chunkRefusal = uploadRefusal(targetPath);
          if (chunkRefusal) { fs.unlinkSync(chunkFile); return json({ error: chunkRefusal }, 409); }
          fs.mkdirSync(targetDir, { recursive: true });
          fs.renameSync(chunkFile, targetPath);
          return json({ ok: true, path: path.relative(validated, targetPath), size: stat.size });
        } catch (e) {
          try { fs.unlinkSync(file.tempPath); } catch {}
          return json({ error: "청크 저장 실패: " + e.message }, 500);
        }
      }

      // ── 일반 업로드 (스트리밍 완료) ──
      const targetDir = subpath ? path.join(validated, path.dirname(subpath)) : validated;
      const fileName = subpath ? path.basename(subpath) : file.filename;
      const targetPath = path.resolve(targetDir, fileName);
      if (!docsPathOk(validated, targetPath, docScope)) { try { fs.unlinkSync(file.tempPath); } catch {} return json({ error: "접근 불가 경로" }, 403); }
      const refusal = uploadRefusal(targetPath);
      if (refusal) { try { fs.unlinkSync(file.tempPath); } catch {} return json({ error: refusal }, 409); }
      try {
        fs.mkdirSync(targetDir, { recursive: true });
        fs.renameSync(file.tempPath, targetPath);
        json({ ok: true, path: path.relative(validated, targetPath), size: file.size });
      } catch (e) {
        try { fs.unlinkSync(file.tempPath); } catch {}
        json({ error: "저장 실패: " + e.message }, 500);
      }
    }).catch(e => json({ error: "업로드 실패: " + e.message }, 400));
  }
  // ─── Meeting API (회의록 모드) ───────────────────────
  // POST /api/meetings/upload — 청크 업로드(브라우저→로컬). 마지막 청크에서 처리 시작.
  else if (pathname === "/api/meetings/upload" && req.method === "POST") {
    if (!meetingStore || !processMeeting) return json({ error: "meeting 모듈 없음" }, 503);
    const MAX = 1024 * 1024 * 1024; // 1GB (긴 회의 대비)
    parseMultipartStreaming(req, MAX).then(async ({ fields, file }) => {
      const dropTemp = () => { if (file && file.tempPath) { try { fs.unlinkSync(file.tempPath); } catch {} } };
      const meetingId = (fields.meetingId || "").replace(/[^a-zA-Z0-9_-]/g, "");
      if (!meetingId || !file) { dropTemp(); return json({ error: "meetingId, file 필요" }, 400); }

      // 셀프호스트: dir 선택 / 클라우드: dir 필수 → 유저별 저장 격리 + 유저 api_key
      const ctx = await meetingCtx(fields.dir);
      if (ctx.error) { dropTemp(); return json({ error: ctx.error }, 403); }
      const baseDir = ctx.configDir;
      const docsDir = ctx.docsDir;

      // 멱등성: 이미 조립 완료(메타 존재)된 회의면 어떤 청크가 재전송돼도 기존
      // 메타를 돌려준다 — 마지막 청크의 응답 유실 → 재전송이 완성된 오디오를
      // 마지막 조각 하나로 덮어쓰고 처리를 이중 시작하던 경로 차단.
      const existingMeta = meetingStore.readMeta(baseDir, meetingId);
      if (existingMeta) {
        dropTemp();
        return json({ ok: true, meeting: existingMeta, already: true });
      }

      const chunkIdx = parseInt(fields.chunkIndex || "0");
      const totalChunks = parseInt(fields.totalChunks || "1");
      const chunkDir = path.join(os.tmpdir(), "pv-meeting-chunks");
      fs.mkdirSync(chunkDir, { recursive: true });
      // 클라우드: uid 프리픽스 — 다른 유저가 같은 meetingId 로 조립 파일을 건드리지 못하게
      const chunkBase = `${ctx.uid ? ctx.uid + "-" : ""}${meetingId}`;
      const chunkFile = path.join(chunkDir, `${chunkBase}.part`);
      const stateFile = path.join(chunkDir, `${chunkBase}.part.state`);
      const readChunkState = () => { try { return JSON.parse(fs.readFileSync(stateFile, "utf-8")); } catch { return null; } };
      const clearParts = () => { try { fs.unlinkSync(chunkFile); } catch {} try { fs.unlinkSync(stateFile); } catch {} };
      try {
        // 순서 강제 + 중복 무시(멱등): 응답만 유실된 청크가 재전송되어 두 번
        // append 되면 오디오가 손상된다 — 이미 반영된 인덱스는 조용히 성공 처리.
        const next = (readChunkState() || { next: 0 }).next;
        let early = null;
        if (chunkIdx === 0) {
          fs.copyFileSync(file.tempPath, chunkFile); // 0번 = 항상 새 시작(재시작 포함)
          fs.writeFileSync(stateFile, JSON.stringify({ next: 1 }));
        } else if (chunkIdx < next) {
          early = () => json({ ok: true, chunk: chunkIdx, duplicate: true });
        } else if (chunkIdx === next && fs.existsSync(chunkFile)) {
          fs.appendFileSync(chunkFile, fs.readFileSync(file.tempPath));
          fs.writeFileSync(stateFile, JSON.stringify({ next: chunkIdx + 1 }));
        } else {
          // 순서 건너뜀 또는 조립 파일 유실(재시작 등) → 재개/재시작 지점 안내
          const resumeFrom = fs.existsSync(chunkFile) ? next : 0;
          if (resumeFrom === 0) clearParts();
          early = () => json({ error: "청크 순서 불일치", resume_from: resumeFrom }, 409);
        }
        fs.unlinkSync(file.tempPath);
        if (early) return early();
      } catch (e) {
        try { fs.unlinkSync(file.tempPath); } catch {}
        return json({ error: "청크 저장 실패: " + e.message }, 500);
      }
      if (chunkIdx < totalChunks - 1) return json({ ok: true, chunk: chunkIdx });

      // 마지막 청크 → 조립 크기 검증 → 영구 저장 + 메타 생성 + 백그라운드 처리
      const expectedSize = parseInt(fields.totalSize || "0") || 0;
      let assembledSize = 0;
      try { assembledSize = fs.statSync(chunkFile).size; } catch { /* 검증에서 걸림 */ }
      if (expectedSize > 0 && assembledSize !== expectedSize) {
        clearParts();
        return json({ error: `조립 크기 불일치 (${assembledSize} != ${expectedSize})`, restart: true }, 409);
      }

      const now = new Date().toISOString();
      meetingStore.storeAudio(baseDir, meetingId, chunkFile);
      try { fs.unlinkSync(stateFile); } catch {}
      const meta = meetingStore.writeMeta(baseDir, meetingId, {
        id: meetingId,
        project: fields.project || null,
        title: fields.title || "제목 없는 회의",
        duration_sec: parseInt(fields.duration || "0") || null,
        live_transcript: fields.liveTranscript || null,
        // Stored up front so the stuck-meeting sweep can retry processing after
        // a Home Portal restart (previously only recorded on success).
        docs_dir: docsDir || null,
        ...(ctx.uid ? { cloud_uid: ctx.uid } : {}),
        status: "processing",
        created_at: now,
        updated_at: now,
      });

      processMeeting({
        configDir: baseDir,
        config: ctx.config,
        meetingId,
        projectDocsDir: docsDir,
        log: (m) => console.log(m),
      }).catch((e) => console.error("[meeting] process error:", e));

      json({ ok: true, meeting: meta });
    }).catch(e => json({ error: "업로드 실패: " + e.message }, 400));
  }
  // POST /api/meetings/live — 실시간 자막 전사로 바로 회의록 (오디오 업로드·화자 라벨 없음, 2026-10-07).
  // body: { meetingId, project, dir, title, duration, liveTranscript, liveRoom? }. 클라우드: dir 필수
  // liveRoom = { folder: "docs/meetings/<stamp>-라이브회의/", clerk: "branch:<id>", clerkNumber } (라이브회의일 때만)
  else if (pathname === "/api/meetings/live" && req.method === "POST") {
    if (!meetingStore || !processLiveMeeting) return json({ error: "meeting 모듈 없음" }, 503);
    readBody().then(async (body) => {
      const meetingId = String(body.meetingId || "").replace(/[^a-zA-Z0-9_-]/g, "");
      const transcript = String(body.liveTranscript || "").trim();
      if (!meetingId || !transcript) return json({ error: "meetingId, liveTranscript 필요" }, 400);
      const lr = body.liveRoom && typeof body.liveRoom === "object" ? body.liveRoom : null;
      const liveRoom = lr && typeof lr.folder === "string" && /^docs\/meetings\/[^/]+\/$/.test(lr.folder) && !lr.folder.includes("..")
        ? { folder: lr.folder, clerk: /^branch:\d+$/.test(String(lr.clerk || "")) ? String(lr.clerk) : null, clerk_number: parseInt(lr.clerkNumber) || null }
        : null;
      const ctx = await meetingCtx(body.dir || url.searchParams.get("dir"));
      if (ctx.error) return json({ error: ctx.error }, 403);
      if (!ctx.docsDir) return json({ error: "dir 필요 (문서 저장 경로)" }, 400);
      const slimMeta = (m) => { const { segments, live_transcript, ...rest } = m; return rest; };
      // 멱등: 응답 유실 후 재전송이 회의록 요청을 두 번 보내지 않게
      const existing = meetingStore.readMeta(ctx.configDir, meetingId);
      if (existing) return json({ ok: true, meeting: slimMeta(existing), already: true });
      const now = new Date().toISOString();
      meetingStore.writeMeta(ctx.configDir, meetingId, {
        id: meetingId,
        project: body.project || null,
        title: body.title || "제목 없는 회의",
        duration_sec: parseInt(body.duration || "0") || null,
        live_transcript: transcript,
        source: "live",
        docs_dir: ctx.docsDir,
        // 라이브회의(2026-10-28): 회의 중 조사 폴더 — 회의록 요청에 조사 결과를 넣게 한다
        ...(liveRoom ? { live_room: liveRoom } : {}),
        ...(ctx.uid ? { cloud_uid: ctx.uid } : {}),
        status: "processing",
        phase: "live",
        created_at: now,
        updated_at: now,
      });
      try {
        const meta = await processLiveMeeting({
          configDir: ctx.configDir, config: ctx.config, meetingId,
          projectDocsDir: ctx.docsDir, log: (m) => console.log(m),
        });
        json({ ok: true, meeting: slimMeta(meta) });
      } catch (e) {
        // 브라우저가 채팅 백업으로 넘어가므로 여기서 재시도하지 않는다(회의록 중복 방지).
        // meta 는 지운다 — 남겨두면 같은 meetingId 의 오디오 재업로드가 멱등 분기(already)에
        // 걸려 녹음이 저장되지 않는다. 포탈이 요청 도중 죽어 processing 으로 남은 경우만
        // stuck sweep 이 live 경로로 재시도.
        console.error("[meeting] live process error:", e);
        try { fs.unlinkSync(meetingStore.metaPath(ctx.configDir, meetingId)); } catch {}
        json({ error: "회의록 요청 실패: " + (e.message || e) }, 500);
      }
    }).catch((e) => json({ error: e.message }, 400));
  }
  // GET /api/meetings/list — 회의 목록(메타). 큰 필드 제외.
  // 클라우드: ?dir=(본인 워크스페이스) 필수 → 그 유저의 회의만 (크로스 테넌트 차단)
  else if (pathname === "/api/meetings/list" && req.method === "GET") {
    if (!meetingStore) return json({ error: "meeting 모듈 없음" }, 503);
    meetingCtx(url.searchParams.get("dir")).then((ctx) => {
      if (ctx.error) return json({ error: ctx.error }, 403);
      const meetings = meetingStore.listMeetings(ctx.configDir).map((m) => {
        const { segments, live_transcript, speaker_samples, ...slim } = m;
        return slim;
      });
      json({ meetings });
    }).catch((e) => json({ error: e.message }, 500));
  }
  // GET /api/meetings/get?id= — 단일 회의 메타 (큰 필드 제외). 클라우드: ?dir= 필수
  else if (pathname === "/api/meetings/get" && req.method === "GET") {
    if (!meetingStore) return json({ error: "meeting 모듈 없음" }, 503);
    meetingCtx(url.searchParams.get("dir")).then((ctx) => {
      if (ctx.error) return json({ error: ctx.error }, 403);
      const id = url.searchParams.get("id");
      const meta = id ? meetingStore.readMeta(ctx.configDir, id) : null;
      if (!meta) return json({ error: "not found" }, 404);
      const { segments, live_transcript, ...slim } = meta;
      json({ meeting: slim });
    }).catch((e) => json({ error: e.message }, 500));
  }
  // POST /api/meetings/label — 화자 이름 부여 + 문서 재작성 (등록 없음). 클라우드: body.dir 필수
  else if (pathname === "/api/meetings/label" && req.method === "POST") {
    if (!meetingStore || !meetingLabel) return json({ error: "meeting 모듈 없음" }, 503);
    readBody().then(async (body) => {
      const { meetingId, labels, dir } = body;
      if (!meetingId || !labels || typeof labels !== "object") return json({ error: "meetingId, labels 필요" }, 400);
      const ctx = await meetingCtx(dir);
      if (ctx.error) return json({ error: ctx.error }, 403);
      try {
        const result = await meetingLabel({ configDir: ctx.configDir, config: ctx.config, meetingId, labels });
        json({ ok: true, ...result });
      } catch (e) {
        json({ error: e.message }, 500);
      }
    }).catch((e) => json({ error: e.message }, 400));
  }
  // Docs API: /api/docs/copy — 파일/폴더 복사 (다른 프로젝트로)
  else if (pathname === "/api/docs/copy" && req.method === "POST") {
    readBody().then(body => {
      const { dir, filePath, targetDir, targetPath: tp } = body;
      if (!dir || !filePath || !targetDir) return json({ error: "dir, filePath, targetDir 필요" }, 400);
      const srcBase = validateDocsDir(dir, docScope);
      const dstBase = validateDocsDir(targetDir, docScope);
      if (!srcBase || !dstBase) return json({ error: "접근 불가 경로" }, 403);
      // cloud: source and destination must be the same user's folder (targetDir is not pinned by the web proxy)
      const scopeRoot = docsScopeRoot(srcBase, reqTenant);
      if (scopeRoot !== docsScopeRoot(dstBase, reqTenant)) return json({ error: "접근 불가 경로" }, 403);
      const srcFull = path.resolve(srcBase, filePath);
      const dstFull = path.resolve(dstBase, tp || filePath);
      if (!docsPathOk(srcBase, srcFull, docScope) || !docsPathOk(dstBase, dstFull, docScope)) return json({ error: "접근 불가 경로" }, 403);
      if (member && (srcFull === srcBase || dstFull === dstBase)) return json({ error: "접근 불가 경로" }, 403); // 폴더 뿌리 자체는 대상이 아니다
      if (!fs.existsSync(srcFull)) return json({ error: "원본 없음" }, 404);
      try {
        if (!copyDestOk(scopeRoot, srcFull, dstFull, docScope) || !copyDestOk(memberRootOf(docScope), srcFull, dstFull, docScope)) return json({ error: "접근 불가 경로" }, 403);
        fs.mkdirSync(path.dirname(dstFull), { recursive: true });
        fs.cpSync(srcFull, dstFull, { recursive: true });
        json({ ok: true, dest: path.relative(dstBase, dstFull) });
      } catch (e) { json({ error: "복사 실패: " + e.message }, 500); }
    }).catch(e => json({ error: e.message }, 400));
  }
  // Docs API: /api/docs/move — 파일/폴더 이동 (다른 프로젝트로)
  else if (pathname === "/api/docs/move" && req.method === "POST") {
    readBody().then(body => {
      const { dir, filePath, targetDir, targetPath: tp } = body;
      if (!dir || !filePath || !targetDir) return json({ error: "dir, filePath, targetDir 필요" }, 400);
      const srcBase = validateDocsDir(dir, docScope);
      const dstBase = validateDocsDir(targetDir, docScope);
      if (!srcBase || !dstBase) return json({ error: "접근 불가 경로" }, 403);
      // cloud: source and destination must be the same user's folder (targetDir is not pinned by the web proxy)
      if (docsScopeRoot(srcBase, reqTenant) !== docsScopeRoot(dstBase, reqTenant)) return json({ error: "접근 불가 경로" }, 403);
      const srcFull = path.resolve(srcBase, filePath);
      const dstFull = path.resolve(dstBase, tp || filePath);
      if (!docsPathOk(srcBase, srcFull, docScope) || !docsPathOk(dstBase, dstFull, docScope)) return json({ error: "접근 불가 경로" }, 403);
      if (member && (srcFull === srcBase || dstFull === dstBase)) return json({ error: "접근 불가 경로" }, 403); // 폴더 뿌리 자체는 대상이 아니다
      if (!fs.existsSync(srcFull)) return json({ error: "원본 없음" }, 404);
      try {
        fs.mkdirSync(path.dirname(dstFull), { recursive: true });
        fs.renameSync(srcFull, dstFull);
        json({ ok: true, dest: path.relative(dstBase, dstFull) });
      } catch (e) { json({ error: "이동 실패: " + e.message }, 500); }
    }).catch(e => json({ error: e.message }, 400));
  }
  // Docs API: /api/docs/delete — 파일/폴더 삭제
  else if (pathname === "/api/docs/delete" && req.method === "POST") {
    readBody().then(body => {
      const { dir, filePath } = body;
      if (!dir) return json({ error: "dir 필요" }, 400);
      const base = validateDocsDir(dir, docScope);
      if (!base) return json({ error: "접근 불가 경로" }, 403);
      const full = (filePath === '' || filePath == null) ? base : path.resolve(base, filePath);
      if (!docsPathOk(base, full, docScope)) return json({ error: "접근 불가 경로" }, 403);
      if (member && full === base) return json({ error: "접근 불가 경로" }, 403); // member 는 폴더 뿌리 자체를 못 지운다
      if (!fs.existsSync(full)) return json({ error: "파일 없음" }, 404);
      try {
        fs.rmSync(full, { recursive: true, force: true });
        json({ ok: true });
      } catch (e) { json({ error: "삭제 실패: " + e.message }, 500); }
    }).catch(e => json({ error: e.message }, 400));
  }
  // Docs API: /api/docs/write — 텍스트 파일 생성/수정
  else if (pathname === "/api/docs/write" && req.method === "POST") {
    readBody().then(body => {
      const { dir, path: filePath, content } = body;
      if (!dir || !filePath || content == null) return json({ error: "dir, path, content 필요" }, 400);
      const base = validateDocsDir(dir, docScope);
      if (!base) return json({ error: "접근 불가 경로" }, 403);
      const full = path.resolve(base, filePath);
      if (!docsPathOk(base, full, docScope)) return json({ error: "접근 불가 경로" }, 403);
      try {
        fs.mkdirSync(path.dirname(full), { recursive: true });
        fs.writeFileSync(full, content, "utf-8");
        json({ ok: true, path: filePath, size: Buffer.byteLength(content, "utf-8") });
      } catch (e) { json({ error: "저장 실패: " + e.message }, 500); }
    }).catch(e => json({ error: e.message }, 400));
  }
  // Graph API: /api/graph — graphify 지식 그래프 HTML 서빙
  else if (pathname === "/api/graph" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    const type = url.searchParams.get("type") || "html"; // html | report | stats
    if (!dir) return json({ error: "dir 파라미터 필요" }, 400);
    const base = validateDocsDir(dir, reqTenant);
    if (!base) return json({ error: "접근 불가 경로" }, 403);
    const graphDir = path.join(base, "graphify-out");
    // cloud: graphify-out, or one of the files served below, may be a link out of the user's folder
    if (!["graph.html", "GRAPH_REPORT.md", "graph.json"].every((f) => docsPathOk(base, path.join(graphDir, f), reqTenant))) {
      return json({ error: "접근 불가 경로" }, 403);
    }
    if (!fs.existsSync(graphDir)) return json({ error: "그래프 없음" }, 404);

    if (type === "html") {
      const htmlPath = path.join(graphDir, "graph.html");
      if (!fs.existsSync(htmlPath)) return json({ error: "graph.html 없음" }, 404);
      const content = fs.readFileSync(htmlPath);
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Content-Length": content.length, "Cache-Control": "no-cache" });
      res.end(content);
    } else if (type === "report") {
      const reportPath = path.join(graphDir, "GRAPH_REPORT.md");
      if (!fs.existsSync(reportPath)) return json({ error: "GRAPH_REPORT.md 없음" }, 404);
      json({ content: fs.readFileSync(reportPath, "utf-8") });
    } else if (type === "stats") {
      const graphPath = path.join(graphDir, "graph.json");
      if (!fs.existsSync(graphPath)) return json({ error: "graph.json 없음" }, 404);
      try {
        const g = JSON.parse(fs.readFileSync(graphPath, "utf-8"));
        const nodes = g.nodes ? g.nodes.length : 0;
        const edges = (g.links || g.edges || []).length;
        const stat = fs.statSync(graphPath);
        json({ nodes, edges, updated: stat.mtime.toISOString() });
      } catch (e) { json({ error: "파싱 실패" }, 500); }
    } else if (type === "json") {
      const graphPath = path.join(graphDir, "graph.json");
      if (!fs.existsSync(graphPath)) return json({ error: "graph.json 없음" }, 404);
      try {
        const raw = fs.readFileSync(graphPath, "utf-8");
        const g = JSON.parse(raw);
        const nodes = g.nodes || [];
        const links = g.links || g.edges || [];
        const hyperedges = g.hyperedges || (g.graph && g.graph.hyperedges) || [];
        // degree 계산
        const degreeMap = {};
        links.forEach(l => {
          degreeMap[l.source] = (degreeMap[l.source] || 0) + 1;
          degreeMap[l.target] = (degreeMap[l.target] || 0) + 1;
        });
        nodes.forEach(n => { n.degree = degreeMap[n.id] || 0; });
        // Surprising Connections from GRAPH_REPORT.md
        let surprisingConnections = [];
        const reportPath = path.join(graphDir, "GRAPH_REPORT.md");
        if (fs.existsSync(reportPath)) {
          const report = fs.readFileSync(reportPath, "utf-8");
          const scMatch = report.match(/## Surprising Connections.*?\n([\s\S]*?)(?=\n## |\n$)/);
          if (scMatch) {
            const lines = scMatch[1].split("\n").filter(l => l.startsWith("- "));
            for (let i = 0; i < lines.length; i++) {
              const m = lines[i].match(/`([^`]+)`\s+--([^-]+)-->\s+`([^`]+)`\s+\[(\w+)\]/);
              if (m) {
                const detail = lines[i + 1]?.trim() || "";
                surprisingConnections.push({ from: m[1], relation: m[2].trim(), to: m[3], confidence: m[4], detail });
              }
            }
          }
        }
        const stat = fs.statSync(graphPath);
        json({ nodes, links, hyperedges, surprisingConnections, updated: stat.mtime.toISOString() });
      } catch (e) { json({ error: "파싱 ��패: " + e.message }, 500); }
    } else {
      json({ error: "type은 html, report, stats, json 중 하나" }, 400);
    }
  }
  // Graph API: /api/graph/list — graphify가 빌드된 프로젝트 목록
  else if (pathname === "/api/graph/list" && req.method === "GET") {
    const projectsDir = path.join(os.homedir(), "Projects");
    const globalDir = path.join(os.homedir(), ".claude-daemon", "global-graph");
    const results = [];
    // 글로벌 그래프
    if (fs.existsSync(path.join(globalDir, "graph.json"))) {
      try {
        const g = JSON.parse(fs.readFileSync(path.join(globalDir, "graph.json"), "utf-8"));
        const stat = fs.statSync(path.join(globalDir, "graph.json"));
        results.push({ id: "_global", name: "글로벌 (전체 프로젝트)", dir: globalDir, nodes: g.nodes ? g.nodes.length : 0, edges: (g.links || g.edges || []).length, updated: stat.mtime.toISOString() });
      } catch (e) {}
    }
    // 프로젝트별
    if (fs.existsSync(projectsDir)) {
      for (const entry of fs.readdirSync(projectsDir, { withFileTypes: true })) {
        if (!entry.isDirectory()) continue;
        const graphJson = path.join(projectsDir, entry.name, "graphify-out", "graph.json");
        if (!fs.existsSync(graphJson)) continue;
        try {
          const g = JSON.parse(fs.readFileSync(graphJson, "utf-8"));
          const stat = fs.statSync(graphJson);
          results.push({ id: entry.name, name: entry.name, dir: path.join(projectsDir, entry.name), nodes: g.nodes ? g.nodes.length : 0, edges: (g.links || g.edges || []).length, updated: stat.mtime.toISOString() });
        } catch (e) {}
      }
    }
    json({ graphs: results });
  }
  // Skills API: /api/skills — 설치된 스킬 목록
  else if (pathname === "/api/skills" && req.method === "GET") {
    const skillsDir = path.join(os.homedir(), ".claude", "skills");
    if (!fs.existsSync(skillsDir)) return json({ skills: [] });
    try {
      const entries = fs.readdirSync(skillsDir, { withFileTypes: true });
      const skills = [];
      for (const entry of entries) {
        if (!entry.isDirectory()) continue;
        const skillMd = path.join(skillsDir, entry.name, "SKILL.md");
        if (!fs.existsSync(skillMd)) continue;
        const raw = fs.readFileSync(skillMd, "utf-8");
        // frontmatter 파싱
        const fmMatch = raw.match(/^---\n([\s\S]*?)\n---/);
        const skill = { id: entry.name, name: entry.name, description: "", category: "", tags: "", version: "", author: "" };
        if (fmMatch) {
          const fm = fmMatch[1];
          const nameM = fm.match(/^name:\s*(.+)$/m);
          const descM = fm.match(/^description:\s*"?([^"\n]+)"?$/m);
          const catM = fm.match(/category:\s*"?([^"\n,}]+)"?/);
          const tagsM = fm.match(/tags:\s*"?([^"\n}]+)"?/);
          const verM = fm.match(/version:\s*"?([^"\n,}]+)"?/);
          const authM = fm.match(/author:\s*"?([^"\n,}]+)"?/);
          if (nameM) skill.name = nameM[1].trim();
          if (descM) skill.description = descM[1].trim();
          if (catM) skill.category = catM[1].trim();
          if (tagsM) skill.tags = tagsM[1].trim();
          if (verM) skill.version = verM[1].trim();
          if (authM) skill.author = authM[1].trim();
        }
        skills.push(skill);
      }
      skills.sort((a, b) => a.name.localeCompare(b.name));
      json({ skills });
    } catch (e) { json({ error: e.message }, 500); }
  }
  // Skills API: /api/skills/read — 스킬 SKILL.md 전체 내용
  else if (pathname === "/api/skills/read" && req.method === "GET") {
    const id = url.searchParams.get("id");
    if (!id) return json({ error: "id 필요" }, 400);
    const skillMd = path.join(os.homedir(), ".claude", "skills", id, "SKILL.md");
    if (!skillMd.startsWith(path.join(os.homedir(), ".claude", "skills"))) return json({ error: "접근 불가" }, 403);
    if (!fs.existsSync(skillMd)) return json({ error: "스킬 없음" }, 404);
    try {
      const content = fs.readFileSync(skillMd, "utf-8");
      // frontmatter 제거 후 본문만
      const body = content.replace(/^---\n[\s\S]*?\n---\n*/, "");
      json({ id, content: body });
    } catch (e) { json({ error: e.message }, 500); }
  }
  // Skills API: /api/skills/install — 스킬 설치 (SKILL.md 내용을 받아 로컬에 저장)
  else if (pathname === "/api/skills/install" && req.method === "POST") {
    readBody().then(body => {
      const { id, content } = body;
      if (!id || !content) return json({ error: "id, content 필요" }, 400);
      if (/[\/\\]/.test(id)) return json({ error: "잘못된 id" }, 400);
      const skillDir = path.join(os.homedir(), ".claude", "skills", id);
      try {
        fs.mkdirSync(skillDir, { recursive: true });
        fs.writeFileSync(path.join(skillDir, "SKILL.md"), content, "utf-8");
        json({ ok: true, id });
      } catch (e) { json({ error: "설치 실패: " + e.message }, 500); }
    }).catch(e => json({ error: e.message }, 400));
  }
  // Skills API: /api/skills/uninstall — 스킬 제거
  else if (pathname === "/api/skills/uninstall" && req.method === "POST") {
    readBody().then(body => {
      const { id } = body;
      if (!id) return json({ error: "id 필요" }, 400);
      if (/[\/\\]/.test(id)) return json({ error: "잘못된 id" }, 400);
      const skillDir = path.join(os.homedir(), ".claude", "skills", id);
      if (!fs.existsSync(skillDir)) return json({ ok: true, id });
      try {
        fs.rmSync(skillDir, { recursive: true, force: true });
        json({ ok: true, id });
      } catch (e) { json({ error: "제거 실패: " + e.message }, 500); }
    }).catch(e => json({ error: e.message }, 400));
  }
  // Encryption: /api/encryption-key — 브라우저에 암호화 키 전달 (localhost only)
  // POST /api/auth/sessions/clear — 이 포탈(테넌트 호스트면 그 테넌트)의 세션 쿠키를 전부 비운다.
  // 웹이 한 주인의 팀원 토큰을 member 로 바꿀 때 한 번 부른다: 그 전에 만들어진 7일짜리 전체 권한 세션이
  // 남아 있으면 토큰을 좁혀도 소용이 없다. 원 열쇠(X-Api-Key)로만 — 쿠키 · JWT · 로컬 신뢰로는 못 부른다.
  else if (pathname === "/api/auth/sessions/clear" && req.method === "POST") {
    const clearKey = reqTenant ? tenantApiKey(reqTenant) : loadConfig().api_key;
    const given = req.headers["x-api-key"];
    const givenBuf = Buffer.from(typeof given === "string" ? given : ""), keyBuf = Buffer.from(clearKey || "");
    const sameKey = keyBuf.length > 0 && givenBuf.length === keyBuf.length && crypto.timingSafeEqual(givenBuf, keyBuf);
    if (!sameKey) return json({ error: "X-Api-Key 필요" }, 403);
    const scopeName = reqTenant ? reqTenant.name : null;
    let cleared = 0;
    for (const [tok, s] of sessions) {
      if ((s.tenant || null) === scopeName) { sessions.delete(tok); cleared++; }
    }
    if (cleared) saveSessions();
    console.log(`[auth] sessions cleared: ${cleared}${scopeName ? ` (tenant ${scopeName})` : ""}`);
    json({ ok: true, cleared });
  }
  else if (pathname === "/api/encryption-key" && req.method === "GET") {
    const keyPath = path.join(os.homedir(), ".claude-daemon", "encryption.key");
    if (!fs.existsSync(keyPath)) {
      return json({ error: "No encryption key found" }, 404);
    }
    try {
      const key = fs.readFileSync(keyPath, "utf-8").trim();
      json({ key });
    } catch (e) {
      json({ error: "Failed to read key" }, 500);
    }
  }
  // Share: /share — 문서 공유 뷰어 (HTML 렌더링)
  else if (pathname === "/share" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    const filePath = url.searchParams.get("path");
    const token = url.searchParams.get("token");
    if (!dir || !filePath) { res.writeHead(400); res.end("dir, path 파라미터 필요"); return; }

    const validated = validateDocsDir(dir, reqTenant);
    if (!validated) { res.writeHead(403); res.end("Forbidden"); return; }
    const fullPath = path.resolve(validated, filePath);
    if (!docsPathOk(validated, fullPath, reqTenant) || !fs.existsSync(fullPath)) { res.writeHead(404); res.end("Not found"); return; }

    const ext = path.extname(fullPath).toLowerCase();
    const title = path.basename(filePath, ext).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    const isMarkdown = [".md", ".mdx"].includes(ext);
    const isCode = [".js",".ts",".jsx",".tsx",".py",".rb",".go",".rs",".java",".c",".cpp",".h",".sh",".sql",".json",".yaml",".yml",".toml",".css",".html",".xml"].includes(ext);
    const isImage = [".png",".jpg",".jpeg",".gif",".webp",".svg",".bmp"].includes(ext);
    const isText = [".txt",".csv",".log"].includes(ext);

    // 이미지: 직접 서빙
    if (isImage) {
      serveDocsFile(res, dir, filePath, { tenant: reqTenant });
      return;
    }

    // 텍스트 계열: HTML 뷰어로 렌더링
    let content = "";
    try { content = fs.readFileSync(fullPath, "utf-8"); } catch { res.writeHead(500); res.end("Read error"); return; }

    // 마크다운 내 상대 이미지 경로를 포탈 URL로 변환
    const docDir = filePath.includes("/") ? filePath.split("/").slice(0, -1).join("/") : "";
    if (isMarkdown) {
      content = content.replace(/!\[([^\]]*)\]\((?!http|data:)([^)]+)\)/g, (match, alt, imgPath) => {
        const cleanPath = imgPath.startsWith("./") ? imgPath.slice(2) : imgPath;
        const resolvedImg = docDir ? `${docDir}/${cleanPath}` : cleanPath;
        return `![${alt}](/api/docs/file?dir=${encodeURIComponent(dir)}&path=${encodeURIComponent(resolvedImg)}${token ? "&token=" + encodeURIComponent(token) : ""})`;
      });
      // 상대 .md 링크를 공유 뷰어 URL로 변환 (안 하면 포탈이 인증 필요 응답)
      content = content.replace(/(?<!!)\[([^\]]*)\]\((?!https?:|data:|mailto:|#|\/)([^)#]+\.md)(#[^)]*)?\)/g, (match, text, linkPath, hash) => {
        const cleanPath = linkPath.startsWith("./") ? linkPath.slice(2) : linkPath;
        const resolvedDoc = docDir ? `${docDir}/${cleanPath}` : cleanPath;
        return `[${text}](/share?dir=${encodeURIComponent(dir)}&path=${encodeURIComponent(resolvedDoc)}${token ? "&token=" + encodeURIComponent(token) : ""}${hash || ""})`;
      });
    }

    const escapedContent = content.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    const lang = isCode ? ext.slice(1) : "text";
    // 문서는 주인이 아닌 사람(팀원 · 직원)도 쓴다. 문서에 든 스크립트가 이 주소(주인의 로그인 쿠키가 있는 곳)에서 돌면
    // 안 되므로 두 겹으로 막는다: ① 아래 nonce 가 붙은 우리 스크립트만 실행(CSP) ② 마크다운을 그린 결과를 정화(DOMPurify).
    const nonce = crypto.randomBytes(16).toString("base64");

    const html = `<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>${title} — PeterVoice</title>
${isMarkdown ? `
<script nonce="${nonce}" src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"><\/script>
<script nonce="${nonce}" src="https://cdn.jsdelivr.net/npm/dompurify@3.5.2/dist/purify.min.js" integrity="sha384-Zde7GXYEqivtf6MDEdlJYlSvFw8HvMuFNe97MxA/ZaALvsMNSB/+vUheqcIZyTlL" crossorigin="anonymous"><\/script>
<script nonce="${nonce}" src="https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js"><\/script>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/github-markdown-css@5/github-markdown-light.min.css">
` : `
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/prismjs@1/themes/prism.min.css">
<script nonce="${nonce}" src="https://cdn.jsdelivr.net/npm/prismjs@1/prism.min.js"><\/script>
<script nonce="${nonce}" src="https://cdn.jsdelivr.net/npm/prismjs@1/plugins/autoloader/prism-autoloader.min.js"><\/script>
`}
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: #fff; color: #24292f; }
  .header { background: #f6f8fa; border-bottom: 1px solid #d0d7de; padding: 12px 24px; display: flex; align-items: center; gap: 12px; }
  .header h1 { font-size: 16px; font-weight: 600; }
  .header .badge { font-size: 11px; color: #656d76; background: #eaeef2; padding: 2px 8px; border-radius: 12px; }
  .container { max-width: 900px; margin: 0 auto; padding: 32px 24px; }
  .markdown-body { font-size: 15px; line-height: 1.7; }
  .markdown-body img { max-width: 100%; border-radius: 8px; margin: 16px 0; cursor: pointer; }
  .code-wrap { background: #f6f8fa; border: 1px solid #d0d7de; border-radius: 8px; overflow-x: auto; padding: 16px; font-size: 13px; line-height: 1.5; }
  .code-wrap code { white-space: pre; }
  .lightbox { display: none; position: fixed; inset: 0; z-index: 9999; background: rgba(0,0,0,.9); align-items: center; justify-content: center; cursor: pointer; }
  .lightbox.active { display: flex; }
  .lightbox img { max-width: 95vw; max-height: 95vh; object-fit: contain; }
</style>
</head>
<body>
<div class="header">
  <h1>${title}</h1>
  <span class="badge">${ext.slice(1).toUpperCase()}</span>
</div>
<div class="container">
${isMarkdown
  ? `<div id="md" class="markdown-body"></div>
<script nonce="${nonce}">
const raw = ${JSON.stringify(content).replace(/</g, "\\u003c").replace(/\u2028/g, "\\u2028").replace(/\u2029/g, "\\u2029")};
const box = document.getElementById('md');
if (window.DOMPurify && DOMPurify.isSupported && window.marked) {
  // 이 주소(포탈)로 가는 요청은 문서 파일만 — 그림인 척 포탈의 다른 기능을 부르지 못하게
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    for (const name of ['src', 'srcset', 'poster', 'background']) {
      const v = node.getAttribute && node.getAttribute(name);
      if (!v) continue;
      let ok = false;
      try { const u = new URL(v, location.href); ok = u.origin !== location.origin ? name !== 'srcset' : u.pathname === '/api/docs/file'; } catch {}
      if (!ok) node.removeAttribute(name);
    }
  });
  box.innerHTML = DOMPurify.sanitize(marked.parse(raw), { FORBID_TAGS: ['style', 'form', 'button', 'textarea', 'select'] });
} else {
  box.style.whiteSpace = 'pre-wrap'; // 정화기를 못 받으면 글자로만 보여 준다
  box.textContent = raw;
}
// Mermaid 다이어그램 렌더링
if (window.mermaid) mermaid.initialize({ startOnLoad: false, theme: 'default', securityLevel: 'strict' });
document.querySelectorAll('code.language-mermaid').forEach((el, i) => {
  const pre = el.parentElement;
  const div = document.createElement('div');
  div.className = 'mermaid';
  div.textContent = el.textContent;
  pre.replaceWith(div);
});
if (window.mermaid) mermaid.run();
// 이미지 라이트박스
document.addEventListener('click', e => {
  if (e.target.tagName === 'IMG' && e.target.closest('.markdown-body')) {
    const lb = document.getElementById('lightbox');
    lb.querySelector('img').src = e.target.src;
    lb.classList.add('active');
  } else if (e.target.closest('#lightbox')) {
    document.getElementById('lightbox').classList.remove('active');
  }
});
<\/script>`
  : `<div class="code-wrap"><code class="language-${lang}">${escapedContent}</code></div>
<script nonce="${nonce}">Prism.highlightAll();<\/script>`
}
</div>
<div id="lightbox" class="lightbox"><img alt=""></div>
</body>
</html>`;

    res.writeHead(200, {
      "Content-Type": "text/html; charset=utf-8",
      "Content-Security-Policy": `script-src 'nonce-${nonce}' 'strict-dynamic'; object-src 'none'; base-uri 'none'; form-action 'none'`,
      "X-Content-Type-Options": "nosniff",
    });
    res.end(html);
  }
  // Git API: /api/git/repos — 디렉토리에서 git 리포 스캔
  else if (pathname === "/api/git/repos" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    if (!dir) return json({ error: "dir 파라미터 필요" }, 400);
    json(apiGitRepos(dir));
  }
  // Git API: /api/git/branches — 리포의 브랜치 목록
  else if (pathname === "/api/git/branches" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    if (!dir) return json({ error: "dir 파라미터 필요" }, 400);
    json(apiGitBranches(dir));
  }
  // Git API: /api/git/commits — 커밋 목록
  else if (pathname === "/api/git/commits" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    const branch = url.searchParams.get("branch") || "HEAD";
    const limit = parseInt(url.searchParams.get("limit") || "30");
    if (!dir) return json({ error: "dir 파라미터 필요" }, 400);
    json(apiGitCommits(dir, branch, limit));
  }
  // Git API: /api/git/diff — 커밋의 diff 데이터
  else if (pathname === "/api/git/diff" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    const commit = url.searchParams.get("commit");
    if (!dir || !commit) return json({ error: "dir, commit 파라미터 필요" }, 400);
    json(apiGitDiff(dir, commit));
  }
  // Git API: /api/git/diff-range — 커밋 범위의 diff 데이터
  else if (pathname === "/api/git/diff-range" && req.method === "GET") {
    const dir = url.searchParams.get("dir");
    const from = url.searchParams.get("from");
    const to = url.searchParams.get("to");
    if (!dir || !from || !to) return json({ error: "dir, from, to 파라미터 필요" }, 400);
    json(apiGitDiffRange(dir, from, to));
  }
  else if (pathname === "/api/publish" && req.method === "POST") {
    readBody().then(body => execPublish(body)).then(r => json(r));
  }
  else if (pathname === "/api/rebuild" && req.method === "POST") {
    readBody().then(body => execRebuild(body)).then(r => json(r));
  }
  else if (pathname === "/api/unpublish" && req.method === "POST") {
    readBody().then(body => execUnpublish(body)).then(r => json(r));
  }
  else if (pathname === "/api/browser/frame" && req.method === "GET") {
    // 브라우저 인계: 현재 화면 프레임 (JPEG base64) + 뷰포트/URL
    (async () => {
      const port = reqTenant ? cdpPortForTenant(reqTenant) : cdpPortForDir(url.searchParams.get("dir"));
      if (!port) return json({ error: "잘못된 dir" }, 403);
      let s;
      try {
        s = await cdpConnect(port, url.searchParams.get("url") || "");
      } catch (e) {
        // CDP 죽음 → 셀프힐: 인계 뷰어가 900ms~3s 로 폴링 중이므로 여기서 브라우저를
        // 재기동해 두면 몇 초 안에 자동 복구된다 (2026-08-18 저녁 chromium 사망으로
        // 유저가 '연결 중' 무한 대기한 실사고 — infohub 제보)
        const starting = maybeStartBrowser(port);
        return json({ error: "browser_unavailable", starting, detail: String((e && e.message) || e) }, 502);
      }
      // 인계 종료 시 뷰포트 오버라이드 원복 — 에이전트가 세션을 이어받을 때
      // 폰 크기 뷰포트가 남아 스크래핑이 모바일 레이아웃을 보게 되는 것을 방지
      if (url.searchParams.get("reset") === "1") {
        try { await cdpSend(s, "Emulation.clearDeviceMetricsOverride", {}); } catch {}
        s.appliedViewport = "";
        return json({ ok: true });
      }
      // 유저 창 크기에 원격 뷰포트를 맞춘다 (2026-08-19 개선):
      // 폰으로 열면 원격 브라우저가 폰 크기(모바일 레이아웃)가 되어 화면을 꽉 채우고,
      // dpr(최대 2)로 캡처 해상도를 올려 클라이언트 확대 시에도 글자가 선명하다.
      // 파라미터가 없으면(구버전 웹) 기존 동작 그대로.
      const vw = Math.min(2560, parseInt(url.searchParams.get("vw")) || 0);
      const vh = Math.min(2560, parseInt(url.searchParams.get("vh")) || 0);
      const dpr = Math.max(1, Math.min(2, parseInt(url.searchParams.get("dpr")) || 1));
      if (vw >= 320 && vh >= 320) {
        const want = vw + "x" + vh + "@" + dpr;
        if (s.appliedViewport !== want) {
          await cdpSend(s, "Emulation.setDeviceMetricsOverride", {
            width: vw, height: vh, deviceScaleFactor: dpr, mobile: vw < 768,
          });
          // 리사이즈 직후엔 새 프레임이 그려져야 캡처가 끝난다. 화면이 잠겼거나 창이
          // 가려진 맥에서는 그 프레임이 영영 나오지 않아 캡처가 8초 타임아웃 → 인계
          // 화면이 검은 채로 멈춘다 (2026-09-23 지원#19 joory 맥 실측: 오버라이드→캡처
          // TIMEOUT, 오버라이드→bringToFront→캡처 성공). 뷰포트가 바뀔 때만 부른다.
          try { await cdpSend(s, "Page.bringToFront", {}); } catch {}
          s.appliedViewport = want;
        }
      }
      let shot, metrics;
      try {
        [shot, metrics] = await Promise.all([
          cdpSend(s, "Page.captureScreenshot", { format: "jpeg", quality: 60 }),
          cdpSend(s, "Page.getLayoutMetrics", {}),
        ]);
      } catch (e) {
        // 한번 멈추면 뷰포트가 이미 적용된 것으로 남아 다음 폴링이 위 복구 경로를
        // 건너뛴다 → 표식을 지워 다음 폴링이 오버라이드+bringToFront 를 다시 태운다
        s.appliedViewport = "";
        throw e;
      }
      let pageInfo = {};
      try {
        const t = await cdpHttpJson(port, "/json/list");
        const p = (t || []).find(x => x.id === s.targetId) ||
          (t || []).find(x => x.type === "page" && !/^devtools:/.test(x.url || ""));
        pageInfo = { url: p && p.url, title: p && p.title };
      } catch {}
      const vp = metrics.cssLayoutViewport || metrics.layoutViewport || {};
      json({
        ok: true,
        image: shot.data,
        viewport: { w: vp.clientWidth || 0, h: vp.clientHeight || 0 },
        url: pageInfo.url || "",
        title: pageInfo.title || "",
      });
    })().catch((e) => json({ error: "browser_unavailable", detail: String((e && e.message) || e) }, 502));
  }
  else if (pathname === "/api/browser/input" && req.method === "POST") {
    // 브라우저 인계: 입력 전달. 이벤트 내용은 절대 로깅하지 않는다 (자격증명 위생).
    readBody().then(async (body) => {
      const port = reqTenant ? cdpPortForTenant(reqTenant) : cdpPortForDir(body && body.dir);
      if (!port) return json({ error: "잘못된 dir" }, 403);
      const s = await cdpConnect(port, (body && body.url) || "");
      const events = Array.isArray(body.events) ? body.events.slice(0, 20) : [];
      for (const ev of events) await cdpDispatchEvent(s, ev);
      json({ ok: true });
    }).catch((e) => json({ error: "browser_unavailable", detail: String((e && e.message) || e) }, 502));
  }
  else {
    json({ error: "Not found" }, 404);
  }
});

// ─── Terminal WebSocket Server ───────────────────────

// tmux 경로 — launchd 환경은 PATH가 제한적이므로 절대경로 우선
const TMUX_CMD = ["/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux"]
  .find(p => { try { return require("fs").existsSync(p); } catch { return false; } }) || "tmux";

// pty 세션 풀: key → { pty, clients: Set<ws> }
const ptySessions = {};

function getSessionKey(project, branch) {
  const sanitize = (s) => s.replace(/[:.]/g, "_");
  return branch ? `${sanitize(project)}__br${branch}` : sanitize(project);
}

function getProjectDirectory(projectId) {
  const config = loadConfig();
  // config의 project_dirs 확인
  const projectDirs = config.project_dirs || {};
  if (projectDirs[projectId]) return projectDirs[projectId];
  // ~/Projects/{projectId} fallback
  for (const base of PROJECTS_DIRS) {
    const dir = path.join(base, projectId);
    if (fs.existsSync(dir)) return dir;
  }
  return os.homedir();
}

const PORTAL_ENV = {
  ...process.env,
  TERM: "xterm-256color",
  LANG: "en_US.UTF-8",
  PATH: `/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${process.env.PATH || ""}`,
};

function tmuxHasSession(sessionKey) {
  const check = spawnSync(TMUX_CMD, ["has-session", "-t", sessionKey], { env: PORTAL_ENV });
  return check.status === 0;
}

function ensureTmuxSession(sessionKey, projectDir, mode = "claude", promptFile = null, sessionId = null, resume = false) {
  // tmux 세션 존재 여부 확인 (spawnSync으로 직접 실행)
  if (tmuxHasSession(sessionKey)) {
    // 기존 세션도 마우스 스크롤 가능하도록 보장
    spawnSync(TMUX_CMD, ["set-option", "-t", sessionKey, "mouse", "on"], { env: PORTAL_ENV });
    return true;
  }

  // 세션 시작 명령 결정
  let startCmd;
  if (mode === "shell") {
    // 범용 셸 모드: 맨 zsh/로그인 셸 (claude가 불능일 때의 비상 통로)
    startCmd = [process.env.SHELL || "/bin/zsh", "-l"];
  } else {
    // 기본: 프로젝트에 연결된 claude 대화형 세션
    // 채팅 모드와 동일하게 조합된 프로젝트/브랜치 프롬프트를 시스템 프롬프트로 주입
    const claudeCmd = ["/opt/homebrew/bin/claude", "/usr/local/bin/claude"]
      .find(p => fs.existsSync(p)) || "claude";
    startCmd = [claudeCmd, "--dangerously-skip-permissions"];
    // 이전 터미널 대화 이어가기: 트랜스크립트가 있으면 --resume, 없으면 새 --session-id
    if (sessionId && resume) {
      startCmd.push("--resume", sessionId);
    } else if (sessionId) {
      startCmd.push("--session-id", sessionId);
    }
    if (promptFile && fs.existsSync(promptFile)) {
      startCmd.push("--append-system-prompt-file", promptFile);
    }
  }

  // 스크롤백: history-limit은 pane 생성 전에 설정해야 적용됨 → 글로벌 옵션으로 먼저 세팅
  spawnSync(TMUX_CMD, ["set-option", "-g", "history-limit", "50000"], { env: PORTAL_ENV });

  const result = spawnSync(
    TMUX_CMD,
    ["new-session", "-d", "-s", sessionKey, "-c", projectDir, ...startCmd],
    { env: PORTAL_ENV }
  );
  if (result.status !== 0) {
    throw new Error(result.stderr?.toString() || "tmux new-session failed");
  }

  // 마우스/터치 휠로 이전 출력을 스크롤(copy-mode 진입)할 수 있게 마우스 모드 ON
  spawnSync(TMUX_CMD, ["set-option", "-t", sessionKey, "mouse", "on"], { env: PORTAL_ENV });

  return false;
}

if (ptyModule && WebSocketServer) {
  const wss = new WebSocketServer({ server, path: "/terminal" });

  wss.on("connection", (ws, req) => {
    const url = new URL(req.url, `http://localhost:${PORT}`);
    const project = url.searchParams.get("project") || "general";
    const branch = url.searchParams.get("branch") || null;
    const mode = url.searchParams.get("mode") === "shell" ? "shell" : "claude";
    // 인증: X-Api-Key 헤더(서버 간) 또는 단기 JWT(?token=).
    // 브라우저 WebSocket 은 헤더를 못 붙이므로 5분 TTL 서명 토큰을 쿼리로 받는다.
    // raw 키를 URL 쿼리(?key=)로 받는 방식은 로그 잔존 위험으로 제거 (2026-08-06 보안 점검).
    const config = loadConfig();
    const headerKey = req.headers["x-api-key"];
    const wsToken = url.searchParams.get("token");
    // 서명만이 아니라 범위도 본다: 공유 링크 토큰(scope="share")은 같은 열쇠로 서명되지만 터미널을 열 수 없다.
    const wsAuthed = (headerKey && headerKey === config.api_key) ||
      (wsToken && jwtIsFullScope(verifyJwt(wsToken, config.api_key)));
    if (!wsAuthed) {
      ws.send(JSON.stringify({ type: "error", message: "Unauthorized" }));
      ws.close();
      return;
    }

    // 셸 모드: 데몬 설정으로 차단 가능 (기본 허용). claude가 불능일 때의 비상 통로.
    if (mode === "shell" && config.allow_shell_mode === false) {
      ws.send(JSON.stringify({ type: "error", message: "Shell mode disabled" }));
      ws.close();
      return;
    }

    // 셸 모드는 프로젝트와 무관한 단일 글로벌 세션(홈 디렉토리)
    const sessionKey = mode === "shell" ? "__shell__" : getSessionKey(project, branch);

    // 새 세션을 만들 때만 prepare 호출(디렉토리/프롬프트/세션ID 해석).
    // 기존 세션이 살아있으면 그대로 attach — 세션ID 레지스트리 드리프트 방지.
    let projectDir = mode === "shell" ? os.homedir() : getProjectDirectory(project);
    let promptFile = null, sessionId = null, resume = false;
    const sessionExists = tmuxHasSession(sessionKey);
    if (mode !== "shell" && !sessionExists) {
      try {
        const prepArgs = ["terminal_prepare.py", "--project", project];
        if (branch) prepArgs.push("--branch", branch);
        const prep = spawnSync("python3", prepArgs, {
          cwd: __dirname, env: PORTAL_ENV, timeout: 30000,
        });
        if (prep.status === 0 && prep.stdout) {
          const out = JSON.parse(prep.stdout.toString().trim().split("\n").pop());
          if (out.dir) projectDir = out.dir;
          if (out.prompt_file) promptFile = out.prompt_file;
          if (out.session_id) { sessionId = out.session_id; resume = !!out.resume; }
        } else {
          console.warn("[terminal] terminal_prepare failed:", (prep.stderr || "").toString().slice(0, 300));
        }
      } catch (e) {
        console.warn("[terminal] terminal_prepare error (degraded):", e.message);
      }
    }

    console.log(`[terminal] WS connect: mode=${mode}, session=${sessionKey}, dir=${projectDir}, ${sessionExists ? "attach" : (resume ? "resume" : "new")}`);

    // tmux 세션 준비
    try {
      ensureTmuxSession(sessionKey, projectDir, mode, promptFile, sessionId, resume);
    } catch (e) {
      console.error("[terminal] tmux session create failed:", e.message);
      ws.send(`\r\n[Error] Failed to create tmux session: ${e.message}\r\n`);
      ws.close();
      return;
    }

    // node-pty로 tmux attach
    const ptyProcess = ptyModule.spawn(TMUX_CMD, ["attach-session", "-t", sessionKey], {
      name: "xterm-256color",
      cols: 220,
      rows: 50,
      cwd: projectDir,
      env: { ...process.env, TERM: "xterm-256color", LANG: "en_US.UTF-8" },
    });

    // pty 출력 → WebSocket
    ptyProcess.onData((data) => {
      if (ws.readyState === ws.OPEN) {
        ws.send(data);
      }
    });

    ptyProcess.onExit(() => {
      console.log(`[terminal] pty exited: ${sessionKey}`);
      if (ws.readyState === ws.OPEN) ws.close();
    });

    // WebSocket 입력 → pty
    ws.on("message", (msg) => {
      try {
        const parsed = JSON.parse(msg);
        if (parsed.type === "resize") {
          ptyProcess.resize(parsed.cols, parsed.rows);
        } else if (parsed.type === "input") {
          ptyProcess.write(parsed.data);
        }
      } catch {
        // raw input (string)
        ptyProcess.write(msg.toString());
      }
    });

    ws.on("close", () => {
      console.log(`[terminal] WS close: ${sessionKey}`);
      try { ptyProcess.kill(); } catch {}
    });

    ws.on("error", (e) => {
      console.error(`[terminal] WS error: ${e.message}`);
      try { ptyProcess.kill(); } catch {}
    });
  });

  console.log("[terminal] WebSocket server ready at /terminal");

  // ── Idle reaper ─────────────────────────────────────────────
  // 미접속(attached==0) 상태로 idle 임계(기본 360분)를 넘긴 터미널 세션을 정리.
  // claude 트랜스크립트는 디스크에 남으므로, 재접속 시 --resume으로 대화 이어감.
  // config.terminal_idle_minutes = 0 이면 비활성화.
  function reapIdleTerminalSessions() {
    const idleMin = loadConfig().terminal_idle_minutes;
    const limit = (idleMin === undefined || idleMin === null) ? 360 : Number(idleMin);
    if (!limit || limit <= 0) return;
    const r = spawnSync(TMUX_CMD, ["list-sessions", "-F", "#{session_name}|#{session_activity}|#{session_attached}"], { env: PORTAL_ENV });
    if (r.status !== 0 || !r.stdout) return;
    const nowSec = Math.floor(Date.now() / 1000);
    for (const line of r.stdout.toString().trim().split("\n")) {
      if (!line) continue;
      const [name, act, attached] = line.split("|");
      if (Number(attached) >= 1) continue;        // 보고 있는 사람 있음 → 보호
      const idleSec = nowSec - Number(act);
      if (idleSec < 60) continue;                 // 레이스 가드(방금 활동)
      if (idleSec > limit * 60) {
        spawnSync(TMUX_CMD, ["kill-session", "-t", name], { env: PORTAL_ENV });
        console.log(`[terminal] reaped idle session: ${name} (idle ${Math.floor(idleSec / 60)}m, limit ${limit}m)`);
      }
    }
  }
  setInterval(reapIdleTerminalSessions, 5 * 60 * 1000);
} else {
  if (!SPACE_ONLY) console.warn("[terminal] WebSocket server disabled (node-pty/ws not available)");
}

// PV_PORTAL_HOST: 바인딩 주소 (예: 127.0.0.1). 터널로만 노출하는 호스트는 루프백에 묶는다.
// 비어 있으면 기존 동작(모든 인터페이스).
const PORTAL_HOST = process.env.PV_PORTAL_HOST || "";
const onListen = () => {
  console.log(`PeterVoice Home Portal running on http://${PORTAL_HOST || "localhost"}:${PORT}`);
};
if (SPACE_ONLY) {
  process.stdin.on("end", () => process.exit(0)).on("error", () => process.exit(0)).resume(); // 부모 포탈이 끝나면 같이 끝난다
  server.listen(0, "127.0.0.1", () => process.stdout.write(`PV_SPACE_PORT ${server.address().port}\n`));
} else if (PORTAL_HOST) server.listen(PORT, PORTAL_HOST, onListen);
else server.listen(PORT, onListen);
