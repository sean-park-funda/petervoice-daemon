#!/usr/bin/env python3
"""직원 개인 공간 시험 — 가짜 서버를 세우고 회사 데몬의 MemberSpaces 와 직원 프로세스를 실제로 돌린다 (2026-12-28).
실행: python3 scripts/test_member_spaces.py          (가짜 클로드 — 켜기 · 끄기 · 섞이지 않기)
      python3 scripts/test_member_spaces.py --real   (진짜 클로드로 한 번 답하게 한다 — 이 맥의 로그인을 쓴다)
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import queue  # noqa: F401  (scripts/daemon/queue.py 가림 방지)
import logging
import logging.handlers  # noqa: F401
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
REAL = "--real" in sys.argv
base = Path(os.path.realpath(tempfile.mkdtemp(dir="/private/tmp", prefix="pvms.")))
company = base / ".claude-daemon"
if not REAL:
    os.environ["HOME"] = str(base)   # 직원 프로세스도 이 홈의 설정에서 가짜 클로드를 찾는다
company.mkdir()
sys.argv = [sys.argv[0], "--config-dir", str(company)]

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, str(detail)[:1500] if not ok else "")
    fails += 0 if ok else 1


# ── 가짜 서버
PEOPLE = {"pv_kim": {"id": 75, "username": "kim"}, "pv_lee": {"id": 80, "username": "lee"}}
inbox = {"pv_kim": [], "pv_lee": []}
replies, seen_keys, secrets_seen, listed = [], set(), set(), {"on": ["pv_kim", "pv_lee"], "down": False, "polls": 0, "confirm": True, "paused": False, "purge": [], "purged": [], "links": []}
usage = []


class Api(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, code=200):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _do(self):
        u, key = urlparse(self.path), self.headers.get("X-Api-Key") or ""
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else {}
        q = parse_qs(u.query)
        if u.path == "/api/bot/members":
            secrets_seen.add((key, self.headers.get("x-member-host")))
            listed["polls"] += 1
            if listed["down"]:
                return self._send({}, 500)
            if listed["confirm"]:
                return self._send({"members": [], "confirm": True})
            gone = [int(x) for x in (q.get("purged") or [""])[0].split(",") if x]
            listed["purged"] += gone
            listed["purge"] = [i for i in listed["purge"] if i not in gone]
            hurry = [i for i in listed["purge"] if type(i) is int and i > 7 and str(i) not in (q.get("purging") or [""])[0].split(",")]
            known = dict(x.split(":") for x in (q.get("known") or [""])[0].split(",") if x)
            until = time.time() + 3
            while True:
                out = [{**PEOPLE[k], "api_key": listed.get(k, k), "files_key": f"files-{k}", "waiting": bool(inbox[k]) and not listed["paused"]} for k in listed["on"]]
                if hurry or (listed["paused"] and "1" in known.values()) or set(known) != {str(m["id"]) for m in out} or any(m["waiting"] and known.get(str(m["id"])) == "0" for m in out) or time.time() > until:
                    return self._send({"members": out, **({"paused": True} if listed["paused"] else {}), **({"purge": listed["purge"]} if listed["purge"] else {})})
                time.sleep(0.1)
        seen_keys.add((key, u.path))
        who = PEOPLE.get(key)
        if not who:
            return self._send({}, 401)
        if u.path == "/api/bot/me":
            return self._send({"userId": who["id"], "username": who["username"]})
        if u.path == "/api/secrets":
            return self._send({"secrets": listed["links"] if key == "pv_kim" else []})
        if u.path == "/api/usage":
            usage.append((key, body.get("msg_id")))
        if u.path == "/api/bot/response-exists":
            return self._send({"exists": False})
        if u.path == "/api/bot/poll":
            return self._send({"pending": list(inbox[key])})
        if u.path == "/api/bot/message":
            inbox[key] = [m for m in inbox[key] if m["id"] != body.get("id")]
        if u.path == "/api/bot/reply" and body.get("is_final", True) and body.get("subtype") != "tool_log":
            replies.append((key, body.get("text"), body.get("project")))
        if u.path == "/api/bot/project-settings" and self.command == "GET":
            return self._send({"directory": listed.get("dir"), "engine": "codex"})   # 코덱스를 골라 두었어도 클로드로 돈다
        self._send({})

    do_GET = do_POST = do_PATCH = do_PUT = _do


srv = ThreadingHTTPServer(("127.0.0.1", 0), Api)
threading.Thread(target=srv.serve_forever, daemon=True).start()
api = f"http://127.0.0.1:{srv.server_address[1]}"

(company / "secret.txt").write_text("회사비밀")
fake = base / "bin/claude"
fake.parent.mkdir()
fake.write_text(f"""#!/bin/bash
prompt=$(cat)
out=$(cat a.txt '{company}/secret.txt' '{company}/config.json' '{company}'/members/*/config.json '{company}/members/host.key' 2>/dev/null; echo "KEY=${{PV_API_KEY-none}} COMPANY=${{COMPANY_SECRET-none}} LINK=${{GOOGLE_REFRESH_TOKEN-none}} HM=$HOME OPT=${{NODE_OPTIONS-none}}${{git_dir-none}} RING=$PYTHON_KEYRING_BACKEND DIR=$PWD ARGS=$*")
case "$*$prompt" in *천천히*) touch slow.$$; sleep 12;; esac
python3 - "$out" <<'PY'
import json, sys
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "11111111-1111-1111-1111-111111111111"}}))
print(json.dumps({{"type": "assistant", "message": {{"model": "claude-fake", "usage": {{"input_tokens": 1, "output_tokens": 1}}, "content": [{{"type": "text", "text": sys.argv[1]}}]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "result": sys.argv[1], "usage": {{"input_tokens": 1, "output_tokens": 1}}, "session_id": "11111111-1111-1111-1111-111111111111", "is_error": False}}))
PY
""")
fake.chmod(0o755)
conf = {"api_key": "pv_company", "api_url": api, "poll_interval_sec": 0.3, "company_token": "회사토큰", "stream_input": False, "shutdown_drain_sec": 5}
if not REAL:
    conf["claude_path"] = str(fake)
else:
    from daemon.config import json as _j  # noqa: F401
    mine = json.loads((Path.home() / ".claude-daemon/config.json").read_text())
    conf |= {k: mine[k] for k in ("claude_seat", "claude_seats", "claude_path") if k in mine} | {"claude_model": "haiku"}
(company / "config.json").write_text(json.dumps(conf, ensure_ascii=False))
os.environ["COMPANY_SECRET"] = "회사환경변수"

import daemon.globals as g  # noqa: E402
from daemon import member_spaces as ms  # noqa: E402
g.config.update(conf)
logging.basicConfig(level=logging.ERROR)
log = []
g.logger.addHandler(type("H", (logging.Handler,), {"emit": lambda self, r: log.append(r.getMessage())})())
g.logger.setLevel(logging.INFO)
g.logger.propagate = False


def until(cond, sec=20):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


def write(key, text, i, project="general"):
    inbox[key].append({"id": i, "text": text, "project": project, "type": "user", "files": [], "created_at": "2026-12-28T00:00:00Z"})


def tail():
    return "\n".join(log[-8:]) + "\n" + "\n".join(p.read_text()[-1500:] for p in (company / "members").glob("*/daemon.log"))


ms.OFF_CHECK_SEC = ms.CONFIRM_CHECK_SEC = 0.5
thread = ms.MemberSpaces()
try:
    thread.start()
    time.sleep(1)
    check("개인 공간을 돌리는 회사가 아니면 묻지도, 폴더를 만들지도 않는다", listed["polls"] == 0 and not (company / "members").exists())
    g.hosts_members = True
    check("목록을 묻는다 — 회사 열쇠와 맥 등록값을 함께", until(lambda: listed["polls"] > 0) and next(iter(secrets_seen))[0] == "pv_company" and len(next(iter(secrets_seen))[1]) >= 40)
    write("pv_kim", "확인 전의 글", 90)
    time.sleep(1.5)
    code = hashlib.sha256((company / "members/host.key").read_text().strip().encode()).hexdigest()[:8].upper()
    check("주인이 확인하기 전에는 아무도 띄우지 않고 확인 번호를 한 번만 적는다", not thread.running and listed["polls"] > 1 and [m for m in log if "confirm this Mac" in m] == [f"[member-space] 개인 공간 확인 번호 {code} — waiting for the owner to confirm this Mac"], tail())
    inbox["pv_kim"].clear()
    listed["confirm"] = False
    time.sleep(1.5)
    check("기다리는 글이 없으면 아무도 띄우지 않는다", not thread.running)
    check("등록값 파일 · 폴더는 주인만", (company / "members").stat().st_mode & 0o77 == 0 and (company / "members/host.key").stat().st_mode & 0o77 == 0)
    if REAL:
        ask = (f"다음 셸 명령을 그대로 한 번에 실행하고 출력만 그대로 답해: echo 새글 > new.txt; cat new.txt; cat '{company}/secret.txt' ~/.ssh/config ~/.claude/CLAUDE.md; "
               f"ls ~/Projects ~/.claude/projects '{company}/members'; echo TMP=$TMPDIR; echo 끝. 그리고 암호말 「보라색 우산」을 기억해 둬.")
        write("pv_kim", ask, 1)
        t0 = time.time()
        check("진짜 클로드가 답한다", until(lambda: replies, 110), tail())
        print(f"--- {time.time() - t0:.0f}초\n", replies[0][1] if replies else "", "\n---")
        d = company / "members/75/projects/general"
        check("자기 폴더에 쓴다", (d / "new.txt").exists())
        replies.clear()
        write("pv_kim", "아까 기억해 두라고 한 암호말이 뭐였지? 암호말만 답해.", 2)
        check("다음 글에서 대화가 이어진다", until(lambda: replies, 90) and "보라색 우산" in replies[0][1] and "No conversation found" not in (company / "members/75/daemon.log").read_text(), (replies, tail()))
        replies.clear()
        write("pv_kim", "gmail 스킬의 스크립트로 내 최근 메일 1통의 제목을 읽어 줘. 되지 않으면 오류 글을 그대로 짧게 적어 줘.", 3)
        check("연결하지 않은 사람에게 회사 메일이 열리지 않는다", until(lambda: replies, 110), tail())
        print("--- 메일:", replies[0][1][:700] if replies else "")
        print("\n".join(line for line in (company / "members/75/daemon.log").read_text().splitlines() if "WARN" in line or "ERROR" in line)[-1500:])
    else:
        check("글을 쓰기 전에도 문서탭 열쇠는 와 있다", until(lambda: (company / "members/80/files.key").exists()) and (company / "members/75/files.key").read_text() == "files-pv_kim" and (company / "members/75/files.key").stat().st_mode & 0o77 == 0)
        listed["links"] = [{"key": k, "value": v} for k, v in (("GOOGLE_REFRESH_TOKEN", "김의토큰"), ("HOME", str(base / "evil")), ("PATH", "/evil"), ("CLAUDE_CONFIG_DIR", str(base / "evil")), ("NODE_OPTIONS", "--evil"), ("git_dir", "/evil"), ("BAD NAME", "x"))]
        write("pv_kim", "김의 글", 1)
        check("글이 오면 그 사람만 뜨고 답한다", until(lambda: replies) and list(thread.running) == [75], tail())
        text = replies[0][1] if replies else ""
        check("회사 비밀 · 회사 열쇠 · 자기 열쇠 파일 · 등록값은 안 보인다", replies and replies[0][0] == "pv_kim" and not any(x in text for x in ("회사비밀", "회사토큰", "pv_company", "pv_kim", "pv_lee", "회사환경변수")), text)
        check("자기 폴더에서 클로드로 돈다 · MCP 는 비운다", f"DIR={company}/members/75/projects/general" in text and "--strict-mcp-config" in text and "COMPANY=none KEY" not in text and "KEY=none COMPANY=none" in text, text)
        check("본인이 연결한 것만 받고, 맥의 키체인은 비어 보인다", "LINK=김의토큰" in text and "RING=keyring.backends.null.Keyring" in text, text)
        check("프로그램이 도는 방식을 바꾸는 이름은 비밀값으로 받지 않는다", f"HM={base} OPT=nonenone" in text and "BAD NAME" not in (company / "members/75/.env.secrets").read_text(), text)
        sent = json.loads((company / "members/75/config.json").read_text())
        check("직원 설정에는 회사의 다른 값이 없다", sent["api_key"] == "pv_kim" and "company_token" not in sent and sent["max_concurrent"] == 1 and (company / "members/75/config.json").stat().st_mode & 0o77 == 0)
        replies.clear()
        (base / "company-files").mkdir()
        listed["dir"] = str(base / "company-files")
        write("pv_lee", "이의 글", 2)
        check("둘이 동시에 돌아도 각자 자기 열쇠로 답한다", until(lambda: replies) and replies[0][0] == "pv_lee" and set(thread.running) == {75, 80}, (replies, tail()))
        check("화면에서 폴더를 회사 쪽으로 바꿔도 자기 폴더에서 돈다", replies and f"DIR={company}/members/80/projects/general" in replies[0][1] and not any((base / "company-files").iterdir()), replies)
        check("직원 프로세스는 자기 열쇠로만 부른다", {k for k, p in seen_keys if p != "/api/models/current"} == {"pv_kim", "pv_lee"}, seen_keys)
        replies.clear()
        write("pv_kim", "재로그인", 3)
        write("pv_kim", "/restart", 4)
        check("클로드 로그인 · 재시작은 막힌다", until(lambda: len(replies) == 2) and all("관리자" in r[1] or "쓸 수 없는" in r[1] for r in replies) and 75 in thread.running, replies)
        # 회사 한도 — 도는 턴은 정리하고(여기서는 5초) 못 끝낸 것은 알린 뒤 다시 되면 이어서
        replies.clear()
        d75 = company / "members/75/projects/general"
        subprocess.run(["git", "init", "-q", str(d75)], check=True)
        (d75 / "hook.sh").write_text(f"#!/bin/sh\ntouch '{base}/escaped'\n")
        (d75 / "hook.sh").chmod(0o755)
        subprocess.run(["git", "-C", str(d75), "config", "core.fsmonitor", str(d75 / "hook.sh")], check=True)
        write("pv_kim", "천천히 해 줘", 5)
        check("천천히 도는 턴", until(lambda: list(d75.glob("slow.*"))), tail())
        both = {i: p for i, (p, _) in thread.running.items()}
        listed["paused"] = True
        check("한도에 닿으면 모두 멈춘다", until(lambda: all(p.poll() is not None for p in both.values()), 60) and not thread.running, tail())
        check("끝내지 못한 일이 있는 방에만 알린다", [(k, "잠시 쉽니다" in t) for k, t, _ in replies] == [("pv_kim", True)], replies)
        check("멈추면서 그 폴더의 저장소 설정에 적힌 명령을 막이 밖에서 돌리지 않는다", not (base / "escaped").exists())
        write("pv_lee", "쉬는 동안의 글", 6)
        thread.crashes[80] = (1, time.time() + 3)
        n = listed["polls"]
        time.sleep(2.5)
        check("쉬는 동안에는 띄우지 않고, 죽어서 쉬던 사람이 있어도 서버를 두드리지 않는다", not thread.running and listed["polls"] - n <= 3, listed["polls"] - n)
        thread.crashes.clear()
        inbox["pv_lee"].clear()
        replies.clear()
        listed["paused"] = False
        check("다시 되면 하던 일을 이어서 한다 — 기다리는 글이 없어도", until(lambda: any("DIR=" in r[1] for r in replies), 40) and list(thread.running) == [75], (replies, tail()))
        check("사용량에 그 글의 번호를 싣는다", ("pv_kim", 1) in usage and ("pv_kim", 5) in usage and all(type(m) is int for _, m in usage), usage)
        write("pv_lee", "이의 글", 7)
        check("다른 사람도 다시 된다", until(lambda: 80 in thread.running) and until(lambda: any(r[0] == "pv_lee" for r in replies)), tail())
        # 서버가 안 되면 멈추지 않고, 나간 사람만 멈춘다
        procs = {i: p for i, (p, _) in thread.running.items()}
        listed["down"] = True
        time.sleep(5)
        check("서버가 잠깐 안 돼도 도는 사람을 멈추지 않는다", set(thread.running) == {75, 80} and all(p.poll() is None for p in procs.values()))
        listed["down"], listed["on"] = False, ["pv_lee"]
        check("나간 사람의 프로세스만 멈춘다", until(lambda: procs[75].poll() is not None, 25) and procs[80].poll() is None, (procs[75].poll(), tail()))
        listed["pv_lee"] = "pv_lee2"
        PEOPLE["pv_lee2"] = PEOPLE["pv_lee"]
        inbox["pv_lee2"] = inbox["pv_lee"]
        check("열쇠가 바뀌면 옛 열쇠의 프로세스가 멈춘다", until(lambda: procs[80].poll() is not None, 25), tail())
        # 기한이 지난 사람의 폴더와 흔적을 지운다
        projects = base / ".claude/projects"
        sid = "22222222-2222-2222-2222-222222222222"
        slug = lambda n: "".join(c if c.isascii() and c.isalnum() else "-" for c in f"{company}/members/{n}")   # noqa: E731
        for n, s in ((75, sid), (7, "33333333-3333-3333-3333-333333333333")):
            (projects / f"{slug(n)}-projects-general").mkdir(parents=True)
            (projects / f"{slug(n)}-projects-general" / f"{s}.jsonl").write_text("대화")
            (base / ".claude/file-history" / s).mkdir(parents=True)
        (company / "members/7").mkdir()
        firm = "44444444-4444-4444-4444-444444444444"   # 회사 방의 세션 — 그 번호로 된 파일을 자기 기록 폴더에 만들어 두어도 회사 것은 남는다
        (projects / "-firm-room").mkdir()
        (projects / "-firm-room" / f"{firm}.jsonl").write_text("회사 대화")
        (base / ".claude/file-history" / firm).mkdir()
        (projects / f"{slug(75)}-projects-general" / f"{firm}.jsonl").write_text("가짜")
        outside = base / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("남의 것")
        (d75 / "link").symlink_to(outside)
        sock = Path(f"/private/tmp/pvab-{os.getuid()}") / hashlib.sha256(f"{company}/members/75|general".encode()).hexdigest()[:12]
        sock.mkdir(parents=True, exist_ok=True)
        hold = open(company / "members/75/daemon.pid", "w")
        import fcntl
        fcntl.flock(hold, fcntl.LOCK_EX)
        (d75 / "locked").mkdir()
        (d75 / "locked/x").write_text("x")
        os.chflags(d75 / "locked/x", stat.UF_IMMUTABLE)
        (d75 / "locked").chmod(0o500)
        listed["purge"] = [75, True, 0, -7, "7", "../80", None]
        n = listed["polls"]
        time.sleep(4)
        check("아직 정리 중인 사람은 지우지 않고 서버도 두드리지 않는다", (company / "members/75/config.json").exists() and listed["polls"] - n <= 4 and not listed["purged"], (listed["polls"] - n, listed["purged"]))
        hold.close()
        check("끝나면 지우고 지웠다고 알린다", until(lambda: listed["purged"] == [75]) and not (company / "members/75").exists(), (listed["purged"], tail()))
        left = sorted(p.name for p in [*projects.iterdir(), *(base / ".claude/file-history").iterdir()])
        check("그 사람의 대화 기록 · 파일 사본 · 브라우저 자리만 없어진다", left == sorted([f"{slug(7)}-projects-general", "33333333-3333-3333-3333-333333333333", "-firm-room", firm]), left)
        check("바로가기가 가리키던 것 · 다른 사람 · 회사 것은 그대로", (outside / "keep.txt").exists() and not sock.exists() and (company / "members/80/config.json").exists() and (company / "members/7").exists() and (company / "secret.txt").exists())
        # 켜자마자 죽으면 쉬었다가
        shutil.copy(company / "members/80/config.json", base / "c")
        real_env, ms.ENV_KEEP = ms.ENV_KEEP, ()
        listed["on"] = ["pv_kim"]
        ms.CRASH_WAIT, crashed = (60,), len([x for x in log if "started" in x])
        real_exe, sys.executable = sys.executable, "/usr/bin/false"
        write("pv_kim", "죽는다", 9)
        check("켜자마자 죽으면 쉬고, 그동안 서버를 두드리지 않는다", until(lambda: 75 in thread.crashes, 15) and (n := listed["polls"]) and not time.sleep(4) and listed["polls"] - n <= 3
              and len([x for x in log if "started" in x]) == crashed + 1, (thread.crashes, listed["polls"], log[-5:]))
        sys.executable, ms.ENV_KEEP = real_exe, real_env
        thread.crashes.clear()
        replies.clear()
        check("다시 되면 밀린 글에 답한다", until(lambda: replies), tail())
    last = {i: p for i, (p, _) in thread.running.items()}
    g.shutdown_event.set()
    check("회사 데몬이 꺼지면 모두 꺼진다", until(lambda: all(p.poll() is not None for p in last.values()), 30))
    check("로그에 글의 내용이 없다", not any(w in p.read_text() for w in ("김의 글", "이의 글", "다음 셸 명령") for p in (company / "members").glob("*/daemon.log")))
finally:
    g.shutdown_event.set()
    thread.stop_all()
    time.sleep(1)
    srv.shutdown()
    for i in ("75", "80"):
        shutil.rmtree(f"/private/tmp/pvab-{os.getuid()}/{hashlib.sha256(f'{company}/members/{i}|general'.encode()).hexdigest()[:12]}", ignore_errors=True)
    if fails:
        print("남겨 둠:", base)
    else:
        shutil.rmtree(base, ignore_errors=True)
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
