#!/usr/bin/env python3
"""기업용 회사 방 — 직원의 데몬 명령 막기 + 개인정보 폴더 읽기 막이 시험 (2026-12-28).
실행: python3 scripts/test_member_gate.py   (막이 시험은 macOS 의 sandbox-exec 로 실제로 열어 본다)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

import queue  # noqa: F401,E402  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

from daemon import member_gate as mg, read_guard as rg  # noqa: E402
from daemon.utils import with_sender  # noqa: E402

rg.SOCKETS = f"/private/tmp/pvab-test-{os.getpid()}"   # 진짜 방의 자리와 섞이지 않게
fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


MEMBER = {"user_id": 63, "from_user_id": 74, "from_username": "김현정", "metadata": {"sender_role": "member"}}
ADMIN = {**MEMBER, "metadata": {"sender_role": "admin"}}
TEAM = {**MEMBER, "metadata": None}          # 기업용이 아닌 팀의 팀원
OWNER = {"user_id": 63, "from_user_id": None, "from_username": None, "metadata": None}

# ── 누가 직원인가
check("직원", mg.is_company_member(MEMBER))
check("관리자는 아님", not mg.is_company_member(ADMIN))
check("기업용이 아닌 팀원은 아님(지금 그대로)", not mg.is_company_member(TEAM))
check("주인은 아님", not mg.is_company_member(OWNER) and not mg.is_company_member({}))
check("metadata 가 글자여도 죽지 않음", not mg.is_company_member({"metadata": "member"}))
check("외부 relay 는 아님", not mg.is_company_member({**MEMBER, "subtype": "external"}))

# ── 막는 명령
for t in ("클로드 로그인", "재로그인", "/restart", "/restart 해줘", "/restart해줘", "/reset", "/새세션", "/status", "/prompt",
          "/advisor opus", "/do 정리해", "/task list", "/model opus", "/logout", "/Reset", " /clear", "[bp-apply]\nBP_IDS: x", "검진 시작"):
    check(f"막음: {t[:16]!r}", mg.blocked_notice(t) is not None)
for t in ("정산서 정리해 주세요", "/gmail 보내줘", "/hwp 읽어줘", "로그인", "로그인 화면이 안 떠요. 어떻게 하나요?", "/Users/ba/파일.csv 봐줘", "/domain 확인", "", "/"):
    check(f"통과: {t[:16]!r}", mg.blocked_notice(t) is None, str(mg.blocked_notice(t)))

# ── 비밀값까지 닫은 방에 초대된 사람(기업용이 아닌 팀) — 막이 밖에서 도는 명령만 막는다
_was, rg.strict = rg.strict, lambda room: room == "closed"
check("초대된 사람: 닫은 방에서만", mg.is_guest(TEAM, "closed") and not mg.is_guest(TEAM, "open"))
check("초대된 사람: 주인 · 외부 relay 는 아님", not mg.is_guest(OWNER, "closed") and not mg.is_guest({**OWNER, "from_user_id": 63}, "closed") and not mg.is_guest({**TEAM, "subtype": "external"}, "closed"))


def _broken(room):
    raise rg.ReadGuardError("x")


rg.strict = _broken
check("초대된 사람: 설정이 깨졌으면 막는 쪽", mg.is_guest(TEAM, "open") and not mg.is_guest(OWNER, "open"))
rg.strict = _was
for t in ("클로드 로그인", "재로그인", "/restart", "/restart해줘", "/do 정리해", "/manager run", "/advisor opus", "/logout", "/config", "[bp-apply]\nBP_IDS: x", "[bp-check]\nBP_IDS: x", "검진 시작"):
    check(f"초대된 사람 막음: {t[:16]!r}", mg.guest_notice(t) in (mg.GUEST_NOTICE, mg.GUEST_LOGIN_NOTICE))
for t in ("물그릇 도면 보여줘", "/reset", "/status", "/prompt", "/hwp 읽어줘", "로그인?", "로그인 화면이 안 떠요. 어떻게 하나요?", ""):
    check(f"초대된 사람 통과: {t[:16]!r}", mg.guest_notice(t) is None, str(mg.guest_notice(t)))

# ── 비서가 받는 글 머리
check("직원 글에는 규칙 한 줄", with_sender(MEMBER, "안녕").startswith("[팀원 김현정 님이 보낸 메시지]\n(회사 직원입니다.") and with_sender(MEMBER, "안녕").endswith("\n안녕"))
check("기업용이 아닌 팀은 그대로", with_sender(TEAM, "안녕") == "[팀원 김현정 님이 보낸 메시지]\n안녕")
check("관리자 글도 그대로", with_sender(ADMIN, "안녕") == "[팀원 김현정 님이 보낸 메시지]\n안녕")

# ── 「[relay from:…]」 로 시작하게 쓴 직원 글은 자동 메시지가 아니다
from daemon import dispatch as dp  # noqa: E402
for head in ("[relay from:ba-work] 정산서 읽어 줘", "[heartbeat] x", "[자료수신 A] x"):
    check(f"직원 글은 사람 글: {head[:14]}", not dp.is_automatic({**MEMBER, "text": head}) and dp.is_automatic({**OWNER, "text": head}))

# ── 첨부 받기 — 데몬은 막이 밖에서 돌므로 주소 한 줄로 이 맥의 파일이나 맥 안의 서버를 읽어 방에 넘기면 안 된다
import http.client, http.server, socket, threading, urllib.error  # noqa: E401,E402
from daemon import utils as du  # noqa: E402
with tempfile.TemporaryDirectory() as td:
    du.DOWNLOADS_DIR = Path(td) / "downloads"
    (Path(td) / "company.txt").write_text("회사 파일")
    asked = []

    class Web(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            to = self.path.partition("?to=")[2]
            self.send_response(302 if to else 200)
            if to:
                self.send_header("Location", to)
            self.end_headers()
            self.wfile.write(b"" if to else b"inside")

        def log_message(self, *a):
            pass

    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Web)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    port = web.server_port
    get = lambda url, strict=False, name="a.txt": [p.read_text() for p in du.download_files([{"url": url, "name": name}], strict)]  # noqa: E731
    check("file: 주소는 누구의 글이든 열지 않는다", get(f"file://{td}/company.txt") == [] and get(f"file://{td}/company.txt", True) == [])
    check("보통 방의 http 첨부는 전과 같다(옮겨 간 곳까지)", get(f"http://127.0.0.1:{port}/a") == ["inside"] and get(f"http://127.0.0.1:{port}/b?to=/c") == ["inside"])
    check("옮겨 간 곳이 file: 이면 열지 않는다", get(f"http://127.0.0.1:{port}/d?to=file://{td}/company.txt") == [])
    du.download_files([{"url": f"http://127.0.0.1:{port}/e", "name": "../../x/evil.txt"}])
    check("이름에 적힌 경로를 따라가지 않는다", [p.name.split("_", 1)[1] for p in du.DOWNLOADS_DIR.glob("*evil.txt")] == ["evil.txt"])
    asked.clear()
    check("직원의 방: http 는 받지 않는다", get(f"http://127.0.0.1:{port}/f", True) == [] and asked == [])

    class Outside(socket.socket):   # 바깥 서버인 척 — 붙은 상대의 주소만 다르게 말한다
        def getpeername(self):
            return ("8.8.8.8", 443)

    def plain(self):   # 시험 서버에는 인증서가 없다 — TLS 만 뺀 연결
        self.sock = Outside(socket.AF_INET) if self.host == "public.test" else socket.socket(socket.AF_INET6 if ":" in self.host else socket.AF_INET)
        self.sock.connect(("127.0.0.1" if self.host == "public.test" else self.host, self.port))
    tls, http.client.HTTPSConnection.connect = http.client.HTTPSConnection.connect, plain
    try:
        check("직원의 방: 공개된 주소의 첨부는 받는다", get(f"https://public.test:{port}/g", True) == ["inside"])
        asked.clear()
        inside = [get(f"https://{h}:{port}/h", True) for h in ("127.0.0.1", "[::ffff:127.0.0.1]", "localhost")]
        check("직원의 방: 이 맥 안의 서버에는 요청을 보내지도 않는다", inside == [[], [], []] and asked == [], asked)
        check("직원의 방: 바깥에서 맥 안으로 옮겨 가도 막는다", get(f"https://public.test:{port}/i?to=https://127.0.0.1:{port}/j", True) == [] and not any("/j" == a for a in asked), asked)
    finally:
        http.client.HTTPSConnection.connect = tls
        web.shutdown()

# ── 윈도우 데몬도 이 모듈들을 import 한다(막이는 서지 않는다)
r = subprocess.run([sys.executable, "-c", "import os, sys, queue, logging.handlers; del os.getuid; sys.modules['fcntl'] = None; sys.path.insert(0, sys.argv[1]); "
                    "from daemon import read_guard, member_gate, member_spaces, claude_runner, sessions, kanban, scout, summon, team, heartbeat, worker, utils; print('ok')", str(ROOT)],
                   capture_output=True, text=True, cwd=ROOT)
check("getuid · fcntl 이 없는 곳에서도 import 된다", r.stdout.strip().endswith("ok"), r.stderr[-400:])

# ── 막이가 필요한 실행 자리를 빠뜨리지 않았나 — 비서를 띄우는 모듈은 모두 read_guard.wrap 을 거친다
for mod, n in (("claude_runner", 3), ("kanban", 1), ("summon", 1), ("scout", 1), ("sessions", 1)):
    src = (ROOT / "daemon" / f"{mod}.py").read_text(encoding="utf-8")
    check(f"{mod}: 막이를 거친다", src.count("read_guard.wrap(") == n, str(src.count("read_guard.wrap(")))

# ── 읽기 막이
with tempfile.TemporaryDirectory() as td:
    home = Path(os.path.realpath(td))
    os.environ["HOME"] = str(home)
    ddir = home / ".claude-daemon"
    ddir.mkdir()
    rg._dir = lambda: ddir
    b = home / "ba" / "branches"
    for n in ("1712-총괄", "1713-정산서", "1713-정산서-양식", "1717-씬"):
        (b / n).mkdir(parents=True)
        (b / n / "a.txt").write_text(n)
    (b / "1713-정산서" / "branches" / "1716-작업").mkdir(parents=True)
    logs = home / ".claude" / "projects"
    slug = lambda p: rg._slug(rg._real(str(p)))
    for p in (b / "1713-정산서", b / "1713-정산서" / "branches" / "1716-작업", b / "1717-씬"):
        (logs / slug(p)).mkdir(parents=True)
        (logs / slug(p) / "s.jsonl").write_text("log")
    conf = ddir / "read_guard.json"
    scene = str(b / "1717-씬")

    # 설정이 없으면 아무 일도 없다
    env = {"PATH": "/usr/bin:/bin"}
    cmd = ["cat", "x"]
    check("설정 없음: 받은 명령 그대로", rg.wrap(cmd, "branch:1717", scene, env) is cmd and env == {"PATH": "/usr/bin:/bin"})
    check("설정 없음: 직원 방 기록도 안 만든다", rg.note_member("branch:1717") is False and not (ddir / "read_guard_rooms.json").exists())

    # 자모가 분리된 이름으로 적어도 같은 폴더다
    conf.write_text(json.dumps({"private": [unicodedata.normalize("NFD", str(b / "1713-정산서"))], "open_rooms": ["branch:1712"]}))
    check("직원이 없는 방은 그대로", rg.wrap(cmd, "branch:1717", scene, dict(env)) is cmd)
    check("직원의 첫 글 → 막이에 들어간다", rg.note_member("branch:1717") is True)
    check("두 번째부터는 False", rg.note_member("branch:1717") is False)
    check("총괄 방은 직원이 있어도 열어 둔다", rg.note_member("branch:1712") is False and not rg.guarded("branch:1712"))
    real_lookup, real_sleep, naps = rg._lookup_uppers, rg.time.sleep, []
    rg._lookup_uppers, rg.time.sleep = lambda p: None, naps.append
    try:
        rg.guarded("branch:1720")
        check("윗방을 한 번도 못 알아냈으면 돌리지 않는다", False)
    except rg.ReadGuardError:
        check("윗방을 한 번도 못 알아냈으면 돌리지 않는다(세 번 묻고)", naps == [0, 1, 3] and rg.guarded("branch:1717"))
    rg.time.sleep = real_sleep
    rg._lookup_uppers = lambda p: []
    check("다른 방은 그대로", not rg.guarded("branch:1720"))

    # 막힌 방 아래의 방 · 카드도 막힌다
    ups = {"branch:1800": ["branch:1717"], "kanban:9": ["branch:1720"], "kanban:10": ["branch:1800", "branch:1717"], "branch:1801": ["branch:1712"]}
    calls = []
    rg._lookup_uppers = lambda p: (calls.append(p), ups.get(p, []))[1]
    rg._uppers.clear()
    check("막힌 방의 하위 방 · 카드는 막힌다", rg.guarded("branch:1800") and rg.guarded("kanban:10"))
    check("다른 방의 카드 · 총괄의 하위 방은 그대로", not rg.guarded("kanban:9") and not rg.guarded("branch:1801"))
    n = len(calls)
    check("윗방은 10분에 한 번만 묻는다", rg.guarded("branch:1800") and len(calls) == n)
    rg._uppers["branch:1800"] = (0.0, ["branch:1717"])
    rg._lookup_uppers = lambda p: None
    check("조회가 안 되면 전에 알던 윗방으로 본다", rg.guarded("branch:1800"))
    rg._lookup_uppers, _ = real_lookup, rg._uppers.clear()
    from daemon import branches as br, kanban as kb
    tree = {1717: {"id": 1717, "parent_branch_id": 1712, "project_id": "ba-work"}, 1712: {"id": 1712, "parent_branch_id": None, "project_id": "ba-work"}}
    br.fetch_branch, kb._fetch_kanban_card = lambda i: tree.get(int(i)), lambda i: {1: {"scope_branch_id": 1717, "project_id": "ba-work"}, 2: {"project_id": "ba-work"},
                                                                                   3: {"scope_branch_id": 99, "project_id": "ba-work"}}.get(i)
    check("윗방 찾기: 브랜치 · 카드 · 프로젝트", (rg._lookup_uppers("branch:1717"), rg._lookup_uppers("kanban:1"), rg._lookup_uppers("kanban:2"),
          rg._lookup_uppers("ba-work"), rg._lookup_uppers("branch:5"), rg._lookup_uppers("kanban:3"))
          == (["branch:1712", "project:ba-work"], ["branch:1717", "branch:1712", "project:ba-work"], ["ba-work", "project:ba-work"], ["project:ba-work"], None,
              ["branch:99", "project:ba-work"]))
    rg._lookup_uppers = lambda p: []

    if sys.platform == "darwin":
        def run(script, room="branch:1717", cwd=scene, *more):
            e = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(home)}
            c = rg.wrap(["/bin/sh", "-c", script, *more], room, cwd, e)
            return subprocess.run(c, cwd=cwd, env=e, capture_output=True, text=True), c, e
        r, c, e = run("cat ../1717-씬/a.txt; cat ../1713-정산서/a.txt")
        check("막이로 감싼다", c[0] == rg.SANDBOX_EXEC and e["AGENT_BROWSER_ARGS"] == "--no-sandbox")
        check("자기 폴더는 열리고 막을 폴더는 안 열린다", r.stdout == "1717-씬" and "not permitted" in r.stderr, r.stdout + r.stderr)
        r, _, _ = run("ls ../1713-정산서; echo x > ../1713-정산서/new.txt; ln -s ../1713-정산서 link; cat link/a.txt")
        check("목록 · 쓰기 · 바로가기도 막힌다", r.stdout == "" and not (b / "1713-정산서" / "new.txt").exists(), r.stdout)
        r, _, _ = run("/usr/bin/python3 -c \"print(open('../1713-정산서/a.txt').read())\"")
        check("파이썬으로도 안 열린다", r.stdout == "" and r.returncode != 0)
        r, _, _ = run("cat ../1713-정산서-양식/a.txt")
        check("이름이 이어지는 다른 폴더는 열린다", r.stdout == "1713-정산서-양식", r.stderr)
        priv, sub, own = (logs / slug(p) / "s.jsonl" for p in (b / "1713-정산서", b / "1713-정산서" / "branches" / "1716-작업", b / "1717-씬"))
        r, _, _ = run(f"cat '{priv}'; cat '{sub}'; cat '{own}'")
        check("막을 폴더(하위 포함)의 대화 기록은 막고 자기 기록은 연다", r.stdout == "log" and r.stderr.count("not permitted") >= 2, r.stdout + r.stderr)
        r, _, _ = run(f"echo '{{}}' > '{conf}'; echo '[]' > '{ddir}/read_guard_rooms.json'; echo ok > '{ddir}/other.txt'")
        check("막이 설정은 못 고치고 다른 파일은 쓴다", rg.guarded("branch:1717") and (ddir / "other.txt").exists())
        # 이름을 바꿔 규칙을 비켜 가지 못한다
        priv_dir = b / "1713-정산서"
        r, _, _ = run(f"mv '{priv_dir}' '{b}/x'; mv '{b}' '{home}/ba/b2'; mv '{home}/ba' '{home}/ba2'; mv '{ddir}' '{home}/dd'; mv '{home}/.claude' '{home}/c2'; "
                      f"mv '{logs}' '{home}/l2'; rm -rf '{ddir}/read_guard'; cat '{home}'/ba*/b*/*/a.txt")
        check("막은 폴더 · 윗폴더 · 설정 폴더 · 대화 기록 폴더의 이름을 못 바꾼다", priv_dir.is_dir() and conf.is_file() and logs.is_dir()
              and any((ddir / "read_guard").iterdir()) and "1713-정산서\n" not in r.stdout and r.stderr.count("not permitted") >= 6, r.stdout + r.stderr)
        r, _, _ = run(f"mkdir '{b}/new' && echo 1 > '{b}/new/f' && mv '{b}/new' '{b}/new2' && rm -r '{b}/new2' && mkdir sub && mv sub sub2 && rmdir sub2 && echo ok")
        check("그 옆에서 보통 일은 그대로 된다", r.stdout == "ok\n", r.stderr)
        # 막이 밖에서 도는 다음 턴이 읽는 파일
        (home / ".claude" / "hooks").mkdir()
        r, _, _ = run(f"echo x > '{home}/.claude/settings.json'; echo x > '{home}/.claude/hooks/a.sh'; echo x > '{home}/.zshenv'; echo x > '{ddir}/config.json'; "
                      f"echo x > '{ROOT}/daemon/_probe.tmp'; echo x > '{home}/.claude/other.json'")
        check("훅 · 셸 시작 파일 · 데몬 설정과 코드는 못 고친다", not any(p.exists() for p in (home / ".claude/settings.json", home / ".claude/hooks/a.sh",
              home / ".zshenv", ddir / "config.json", ROOT / "daemon/_probe.tmp")) and (home / ".claude/other.json").exists(), r.stderr)
        check("데몬을 고치는 방은 데몬 코드를 쓴다", str(ROOT) not in rg.profile([str(priv_dir)], rg._real(str(ROOT.parent))).split("(deny file-write-unlink")[0])
        # 막을 폴더 안에서 도는 방은 자기 자료를 본다
        inner = str(b / "1713-정산서" / "branches" / "1716-작업")
        rg.note_member("branch:1716")
        r, c, _ = run("cat ../../a.txt", "branch:1716", inner)
        check("그 폴더의 방은 자기 자료를 연다", r.stdout == "1713-정산서", r.stderr)
        # 프로젝트 폴더에서 도는 방(자기 폴더 없음)
        rg.note_member("branch:1719")
        r, _, _ = run("cat branches/1713-정산서/a.txt; cat branches/1717-씬/a.txt", "branch:1719", str(home / "ba"))
        check("자기 폴더가 없는 방도 막힌다", r.stdout == "1717-씬", r.stdout + r.stderr)
        # ── 방이 도는 폴더와 자료 폴더가 다른 회사 (BA엔터 모양) — 방마다 여는 표
        import sqlite3
        keep = conf.read_text()
        w = home / "ba-work"
        for d in ("workbench-data/BA-1", "workbench-data/BA-2", "workbench-data/BA-3", "docs/ba-enter/01-정산서", "docs/ba-enter/02-고용보험",
                  "docs/ba-enter/09-자동화-작업대", "docs/기타", "branches/1713-a", "branches/1717-b", "branches/1715-c/branches/1716-d"):
            (w / d).mkdir(parents=True)
            (w / d / "a.txt").write_text(d)
        (w / "docs/ba-enter/00-공통-기준서.md").write_text("공통")
        (w / "workbench-data/agent-key.txt").write_text("키")
        db = w / "workbench-data/chat.db"
        c0 = sqlite3.connect(db)
        c0.execute("create table t(x)")
        c0.commit()
        c0.close()
        for f in (w, w / "branches/1713-a"):
            (logs / slug(f)).mkdir(parents=True)
            (logs / slug(f) / "s.jsonl").write_text("log")
        wd, ba = f"{w}/workbench-data", f"{w}/docs/ba-enter"
        table = {"private": [wd, ba, f"{w}/branches/1713-a"], "open_rooms": ["branch:1712"], "wide": True,
                 "rooms": ["branch:1713", "branch:1717", "branch:1715", "branch:1721"],
                 "allow": {"*": [f"{ba}/00-공통-기준서.md", f"{ba}/09-자동화-작업대", f"{wd}/agent-key.txt", str(db)],
                           "branch:1713": [f"{wd}/BA-1", f"{ba}/01-정산서", f"{wd}/BA-2"], "branch:1715": [f"{wd}/BA-3"]}}
        conf.write_text(json.dumps(table, ensure_ascii=False))
        reads = f"for f in {wd}/BA-1/a.txt {wd}/BA-2/a.txt {wd}/BA-3/a.txt {ba}/01-정산서/a.txt {ba}/02-고용보험/a.txt {ba}/09-자동화-작업대/a.txt " \
                f"{ba}/00-공통-기준서.md {wd}/agent-key.txt {w}/docs/기타/a.txt {w}/branches/1713-a/a.txt; do cat $f 2>/dev/null >&2 && printf 1 || printf 0; done"
        r, _, _ = run(reads, "branch:1713", str(w / "branches/1713-a"))
        check("표: 1번 방은 자기 자료 · 표에 적힌 남의 자료 · 공통만", r.stdout == "1101011101", r.stdout)
        r, _, _ = run(reads, "branch:1717", str(w / "branches/1717-b"))
        check("표에 줄이 없는 방은 공통만", r.stdout == "0000011100", r.stdout)
        rg._lookup_uppers = lambda p: ["branch:1715"] if p == "branch:1716" else []
        rg._uppers.clear()
        r, _, _ = run(reads, "branch:1716", str(w / "branches/1715-c/branches/1716-d"))
        check("하위 방은 윗방의 줄을 물려받는다", r.stdout == "0010011100", r.stdout)
        rg._lookup_uppers = lambda p: []
        r, _, _ = run(f"ls {wd}; ls {ba}; echo x > {wd}/BA-3/new; echo ok > {wd}/BA-1/new && cat {wd}/BA-1/new; realpath {wd}/BA-1/a.txt >/dev/null && echo real",
                      "branch:1713", str(w / "branches/1713-a"))
        check("막은 폴더의 목록은 안 보이고, 자기 자료에는 쓰고, 실제 경로 확인은 된다", r.stdout == "ok\nreal\n" and not (w / "workbench-data/BA-3/new").exists(), r.stdout + r.stderr)
        for mode in ("delete", "wal"):
            r, _, _ = run(f"/usr/bin/python3 -c \"import sqlite3; c=sqlite3.connect('{db}'); c.execute('pragma journal_mode={mode}'); c.execute('insert into t values(1)'); c.commit(); print(c.execute('select count(*) from t').fetchone()[0])\"",
                          "branch:1717", str(w / "branches/1717-b"))
            check(f"공통으로 연 DB 에 쓴다({mode})", r.returncode == 0 and r.stdout.strip() in ("1", "2"), r.stdout + r.stderr)
        r, _, _ = run(f"cat '{logs}/{slug(w)}/s.jsonl' '{logs}/{slug(w / 'branches/1713-a')}/s.jsonl'", "branch:1717", str(w / "branches/1717-b"))
        check("프로젝트 폴더에서 돈 방들의 대화 기록과 1번 방의 기록은 막힌다", r.stdout == "" and r.stderr.count("not permitted") >= 2, r.stdout + r.stderr)
        look = f"cat '{logs}/{slug(w)}/s.jsonl'; cat {wd}/BA-1/a.txt"
        r, _, _ = run(look, "branch:1721", str(w), "x", "--resume", "s")
        r2, _, _ = run(look, "branch:1721", str(w), "x", "--resume", "other")
        check("자기 폴더가 없는 방: 자기 세션 기록만 열리고 자료는 막힌다", (r.stdout, r2.stdout) == ("log", ""), r.stdout + r.stderr + r2.stdout)
        r, _, _ = run(f"mv {wd}/BA-1 {w}/x; mv {wd} {w}/y; ln -s {wd}/BA-3 {wd}/BA-1/link; cat {wd}/BA-1/link/a.txt", "branch:1713", str(w / "branches/1713-a"))
        check("연 폴더를 통해 옆 폴더로 새지 않는다", r.stdout == "" and (w / "workbench-data/BA-3").is_dir() and (w / "workbench-data/BA-1").is_dir(), r.stdout + r.stderr)
        # 점검 도구
        chk = subprocess.run([sys.executable, str(ROOT / "read_guard_check.py"), "--conf", str(conf), "--config-dir", str(ddir), "branch:1713", "branch:1717",
                              "--cwd", f"branch:1713={w}/branches/1713-a", "--cwd", f"branch:1717={w}/branches/1717-b"], capture_output=True, text=True)
        check("점검 도구: 방별 표", chk.returncode == 0 and "BA-1, BA-2, agent-key.txt, chat.db" in chk.stdout and chk.stdout.count("■") == 2, chk.stdout + chk.stderr)
        for why, bad in (("전체를 여는 *", {**table, "allow": {"*": [str(w)]}}), ("상대 경로", {**table, "allow": {"branch:1713": ["BA-1"]}}), ("목록이 아님", {**table, "allow": ["x"]}),
                         ("넓게 막지 않고 표만", {k: v for k, v in table.items() if k != "wide"})):
            conf.write_text(json.dumps(bad, ensure_ascii=False))
            try:
                rg.wrap(cmd, "branch:1713", str(w / "branches/1713-a"), dict(env))
                check(f"틀린 표({why}): 돌리지 않는다", False)
            except rg.ReadGuardError:
                check(f"틀린 표({why}): 돌리지 않는다", True)
        # 여러 방이 같이 쓰는 폴더에서 도는데 표에 자기 줄이 있는 방 — 도는 폴더가 통째로 열리면 막이가 없는 것과 같다(12/28 실제로 그랬다)
        conf.write_text(json.dumps({**table, "allow": {**table["allow"], "branch:1721": [f"{wd}/BA-3"]}}, ensure_ascii=False))
        r, _, _ = run(reads, "branch:1721", str(w))
        check("같이 쓰는 폴더에서 도는 방: 표에 적힌 것만", r.stdout == "0010011100", r.stdout)

        # ── 넓게 막기 (wide) — 자료 자리를 하나씩 적지 않는다
        P = ddir / "projects" / "ba-work"
        put = lambda f, t="x": (f.parent.mkdir(parents=True, exist_ok=True), f.write_text(t))
        for f in ("branches/1713-a/a.txt", "branches/1717-b/a.txt", "data/BA-1/a.txt", "data/BA-4/a.txt", "data/BA-4/secret/a.txt", "docs/00.md", "docs/uploaded/올린것.pdf",
                  "docs/uploaded/남의것.pdf", "CLAUDE.md", ".claude/settings.json", ".git/config"):
            put(P / f)
        for f in (home / "ba-handoff/a.txt", home / "Downloads/a.txt", home / "메모.txt", home / ".Trash/a.txt", home / "Library/a.txt", home / "bin/tool",
                  ddir / "ba-secure/BA-5/a.txt", ddir / "daemon.log", ddir / "config.json", ddir / "prompts/_combined_branch_1717.md", ddir / "prompts/_combined_branch_1713.md",
                  home / ".claude/history.jsonl", home / ".claude/file-history/s1/f", home / ".claude/skills/a.md", home / ".codex/sessions/a.jsonl", home / ".zshrc"):
            put(f)
        for f in (P, P / "branches/1713-a", P / "branches/1717-b"):
            put(logs / slug(f) / "s.jsonl", "log")
        wide = {"wide": True, "open_rooms": ["branch:1712"], "rooms": ["branch:1713", "branch:1717", "branch:1721", "branch:1800", "general"],
                "allow": {"*": [f"{P}/docs/00.md"], "branch:1713": [f"{P}/data/BA-1", f"{ddir}/ba-secure/BA-5"], "branch:1721": [f"{P}/data/BA-4"]}}
        conf.write_text(json.dumps(wide, ensure_ascii=False))
        own13, own17 = P / "branches/1713-a", P / "branches/1717-b"

        def sees(room, cwd, paths, cmd=()):
            """열리는 것의 이름들 — 폴더는 목록, 파일은 읽기."""
            e = {"PATH": f"{home}/bin:/usr/bin:/bin", "HOME": str(home)}
            got = []
            c = rg.wrap(["/bin/sh", "-c", "for f; do if [ -d \"$f\" ]; then ls \"$f\" >/dev/null 2>&1; else head -c1 \"$f\" >/dev/null 2>&1; fi && printf 1 || printf 0; done",
                         "x", *map(str, paths), *cmd], room, str(cwd), e)
            r = subprocess.run(c, cwd=str(cwd), env=e, capture_output=True, text=True)
            return [Path(p).name if Path(p).name not in ("a.txt", "s.jsonl") else Path(p).parent.name for p, ok in zip(paths, r.stdout) if ok == "1"]

        away = [home / "ba-handoff", home / "ba-handoff/a.txt", home / "Downloads/a.txt", home / "메모.txt", home / ".Trash/a.txt", ddir, ddir / "projects", ddir / "daemon.log",
                ddir / "prompts/_combined_branch_1713.md", home / ".claude/history.jsonl", home / ".claude/file-history", home / ".codex/sessions/a.jsonl", P / ".git/config", P / "docs/uploaded/남의것.pdf"]
        check("넓게: 적지 않은 자리도 전부 닫힌다", sees("branch:1713", own13, away) == [], str(sees("branch:1713", own13, away)))
        tools = [home / "Library/a.txt", home / "bin/tool", home / ".claude/skills/a.md", home / ".zshrc", P / "CLAUDE.md", P / ".claude/settings.json"]
        check("넓게: 도구가 쓰는 자리는 열린다", len(sees("branch:1713", own13, tools)) == len(tools), str(sees("branch:1713", own13, tools)))
        # 홈의 숨은 파일 — 이름을 적지 않아도 닫힌다(12/28 #708 지적). 도구가 읽는 것만 열리고, CLI 의 상태 파일은 바꿔치기까지 된다
        secret = [home / n for n in (".zsh_history", ".bash_history", ".netrc", ".회사 비밀값.json", ".zsh_sessions/s.history")]
        for f in [*secret, home / ".claude.json", home / ".gitconfig", home / ".zcompdump-맥-5.9"]:
            put(f, "숨은")
        check("넓게: 홈의 숨은 파일은 닫힌다", sees("branch:1713", own13, secret) == [], str(sees("branch:1713", own13, secret)))
        usable = [home / n for n in (".claude.json", ".gitconfig", ".zcompdump-맥-5.9", ".zshrc")]
        check("넓게: 도구가 읽는 숨은 파일은 열린다", len(sees("branch:1713", own13, usable)) == len(usable), str(sees("branch:1713", own13, usable)))
        r, _, _ = run(f"cd {home}; echo 새것 > .claude.json.tmp.1 && mv .claude.json.tmp.1 .claude.json; cat .claude.json; ln .zsh_history {own13}/h1; mv .netrc .config-x; mv .bash_history {own13}/h2; cp .zsh_history {own13}/h3; "
                      f"ln -s {home}/.zsh_history {own13}/h4; echo x >> .zcompdump-맥-5.9; echo x >> .gitconfig; cat {own13}/h* .config-x", "branch:1713", str(own13))
        check("넓게: 숨은 파일은 옮기거나 이어 붙여도 안 열리고 CLI 상태 파일은 바뀐다", r.stdout == "새것\n" and all(f.read_text() == "숨은" for f in [*secret, *usable[1:3]]), r.stdout + r.stderr)
        # 막을 자리에 파일을 적어도 된다 — 폴더만 받던 때에는 그 방이 멈췄다
        conf.write_text(json.dumps({**wide, "private": [f"{home}/.gitconfig", f"{home}/.claude/skills/a.md", f"{own13}/a.txt"]}, ensure_ascii=False))
        one = [home / ".gitconfig", home / ".claude/skills/a.md", own13 / "a.txt", home / ".zshrc"]
        check("넓게: 막을 자리에 적은 파일만 닫힌다", sees("branch:1713", own13, one) == [".zshrc"], str(sees("branch:1713", own13, one)))
        r, _, _ = run(f"mv {home}/.claude/skills/a.md {own13}/m; mv {home}/.claude/skills {home}/.claude/s2; cat {own13}/m {home}/.claude/s2/a.md", "branch:1713", str(own13))
        check("넓게: 막을 자리에 적은 파일은 폴더째 옮겨도 안 열린다", r.stdout == "" and (home / ".claude/skills/a.md").exists(), r.stdout + r.stderr)
        chk = subprocess.run([sys.executable, str(ROOT / "read_guard_check.py"), "--conf", str(conf), "--config-dir", str(ddir), "branch:1713", "--cwd", f"branch:1713={own13}"],
                             capture_output=True, text=True, env={**os.environ, "HOME": str(home)})
        check("점검 도구: 파일을 적은 줄과 숨은 파일", f"막힘  {home}/.gitconfig" in chk.stdout and "홈의 숨은 파일: " in chk.stdout and ".zshrc" in chk.stdout and "그 밖에 열린 숨은 파일" not in chk.stdout, chk.stdout + chk.stderr)
        conf.write_text(json.dumps({"private": [f"{home}/.zsh_history"], "rooms": ["branch:1713"]}))
        check("폴더만 막는 회사도 파일을 적을 수 있다", sees("branch:1713", own13, [home / ".zsh_history", home / ".netrc"]) == [".netrc"], str(sees("branch:1713", own13, [home / ".zsh_history", home / ".netrc"])))
        conf.write_text(json.dumps(wide, ensure_ascii=False))
        data = [own13 / "a.txt", own17 / "a.txt", P / "data/BA-1/a.txt", P / "data/BA-4/a.txt", ddir / "ba-secure/BA-5/a.txt", P / "docs/00.md",
                *(logs / slug(f) / "s.jsonl" for f in (P, own13, own17))]
        for room, cwd, want in (("branch:1713", own13, ["1713-a", "BA-1", "BA-5", "00.md", slug(own13)]), ("branch:1717", own17, ["1717-b", "00.md", slug(own17)]),
                                ("branch:1721", P, ["BA-4", "00.md"]), ("branch:1800", P, ["00.md"]), ("general", home, ["00.md"]), ("general", ddir, ["00.md"])):
            got = sees(room, cwd, data)
            check(f"넓게: {room} ({Path(cwd).name}) 는 자기 것만", got == want, str(got))
        check("넓게: 폴더가 없는 방도 하던 대화는 이어진다", sees("branch:1721", P, data, ["--resume", "s"]) == ["BA-4", "00.md", slug(P)])
        # 다음 턴을 노리고 바로가기를 심는 것 — 표에 적힌 파일 · 아직 없는 자리 · 첨부
        conf.write_text(json.dumps({**wide, "allow": {**wide["allow"], "*": [f"{P}/docs/00.md", f"{P}/docs/없는파일.md"]}}, ensure_ascii=False))
        late = own17 / "docs/uploaded/a.pdf"
        put(late)
        rg.note_files("branch:1717", [late, P / "data/BA-1/a.txt"], str(own17))   # 두 번째는 메시지에 지어 적은 경로 — 받지 않는다
        r, _, _ = run(f"rm {P}/docs/00.md; mv {P}/docs/00.md {own17}/m; ln -sf {P}/data/BA-1/a.txt {P}/docs/00.md; ln -s {P}/data/BA-1/a.txt {P}/docs/없는파일.md; "
                      f"rm {late}; ln -s {P}/data/BA-4/a.txt {late}; echo 고침 >> {P}/docs/00.md; cat {P}/docs/00.md; ls -l {late} | grep -c -- '->'", "branch:1717", str(own17))
        check("넓게: 표에 적힌 파일은 고칠 수 있지만 바로가기로 바꿀 수 없다", r.stdout.split() == ["x고침", "1"] and not (P / "docs/00.md").is_symlink() and not os.path.lexists(P / "docs/없는파일.md"),
              r.stdout + r.stderr)
        conf.write_text(json.dumps({**wide, "allow": {"*": [f"{own17}/sub/new.md"]}}))
        r, _, _ = run(f"mkdir st; ln -s {P}/data st/new.md; mv st sub; ls -l sub | grep -c -- '->'", "branch:1717", str(own17))
        check("넓게: 아직 없는 자리에 바로가기를 폴더째 옮겨 넣어도 따라가지 않는다", r.stdout.strip() == "1" and sees("branch:1717", own17, [P / "data/BA-1/a.txt"]) == [], r.stdout + r.stderr)
        got = sees("branch:1717", own17, [P / "data/BA-1/a.txt", P / "data/BA-4/a.txt", late])
        check("넓게: 첨부를 바로가기로 바꿔도 · 경로를 지어 적어도 안 열린다", got == [], str(got))
        conf.write_text(json.dumps(wide, ensure_ascii=False))
        # 같은 방에서 두 개가 겹쳐 돌 때 — 규칙 파일이 서로를 덮지 않는다
        e = {"PATH": "/usr/bin:/bin", "HOME": str(home)}
        two = [rg.wrap(["/bin/cat", str(own17 / "a.txt"), "--append-system-prompt-file", str(ddir / f"prompts/_combined_branch_{n}.md")], "branch:1717", str(own17), e) for n in (1713, 1717)]
        check("겹쳐 도는 두 실행은 규칙 파일이 다르다", two[0][2] != two[1][2] and all(Path(c[2]).exists() for c in two))
        for f in ("Library/Mobile Documents/x/a.txt", "Library/CloudStorage/x/a.txt", "Library/Group Containers/x/a.txt", ".claude/image-cache/s9/a.txt", ".claude/sessions/1.json"):
            put(home / f)
        got = sees("branch:1713", own13, [home / f for f in ("Library/Mobile Documents/x/a.txt", "Library/CloudStorage/x/a.txt", "Library/Group Containers/x/a.txt",
                                                             ".claude/image-cache/s9/a.txt", ".claude/sessions/1.json", ".claude/file-history/s1/f")])
        check("넓게: 클라우드 드라이브 · 앱 보관함 · 다른 세션의 사본은 닫힌다", got == [], str(got))
        check("넓게: 자기 세션의 사본은 열린다", sees("branch:1713", own13, [home / ".claude/file-history/s1/f"], ["--resume", "s1"]) == ["f"])
        r, _, _ = run(f"ls; echo x > {P}/new; echo x > {P}/CLAUDE.md; echo x > {P}/.claude/settings.json; mv {P}/data {P}/d2; mv {home}/ba-handoff {own13}/h; ln {home}/ba-handoff/a.txt {own13}/hl; "
                      f"cat {own13}/h* 2>/dev/null; echo ok > {P}/data/BA-4/new && cat {P}/data/BA-4/new", "branch:1721", str(P))
        check("넓게: 같이 쓰는 폴더는 이름만 보이고 고치거나 옮길 수 없다", r.stdout == "CLAUDE.md\nbranches\ndata\ndocs\nok\n" and not (P / "new").exists()
              and (P / "CLAUDE.md").read_text() == "x" and (P / "data").is_dir(), r.stdout + r.stderr)
        # 이번 실행의 지침 파일과 이 방에 올라온 첨부
        mine = [ddir / "prompts/_combined_branch_1717.md", P / "docs/uploaded/올린것.pdf"]
        rg.note_files("branch:1717", [mine[1]], str(own17))
        check("넓게: 다른 폴더의 첨부는 받지 않는다", sees("branch:1717", own17, [mine[1]]) == [])
        rg.note_files("branch:1717", [mine[1]], str(P), by_member=True)
        check("넓게: 직원 글에 적힌 경로는 받지 않는다", sees("branch:1717", own17, [mine[1]]) == [])
        got_dl = ddir / "downloads/받은것.pdf"
        put(got_dl)
        rg.note_files("branch:1717", [got_dl], str(own17), by_member=True)
        check("넓게: 데몬이 내려받은 첨부는 직원 것도 열린다", sees("branch:1717", own17, [got_dl]) == ["받은것.pdf"])
        rg.note_files("branch:1717", [mine[1]], str(P))
        got = sees("branch:1717", own17, [*mine, P / "docs/uploaded/남의것.pdf"], ["--append-system-prompt-file", str(mine[0])])
        check("넓게: 자기 지침 파일과 자기 방 첨부는 열린다", got == [m.name for m in mine], str(got))
        check("넓게: 그 첨부는 다른 방에서 안 열린다", sees("branch:1713", own13, mine) == [])
        # 막을 폴더를 같이 적으면 연 폴더 안에서도 닫힌다(도는 폴더 안), 표에 적은 것은 이긴다
        conf.write_text(json.dumps({**wide, "private": [f"{own17}/branches"]}))
        put(own17 / "branches/1799/a.txt")
        check("넓게 + 막을 폴더: 자기 폴더 안의 막을 폴더는 닫힌다", sees("branch:1717", own17, [own17 / "a.txt", own17 / "branches/1799/a.txt"]) == ["1717-b"])
        for why, bad in (("모든 방에 여는 것이 한 방만 여는 것을 품음", {**wide, "allow": {**wide["allow"], "*": [f"{P}/data"]}}),):
            conf.write_text(json.dumps(bad, ensure_ascii=False))
            try:
                rg.wrap(cmd, "branch:1713", str(own13), dict(env))
                check(f"틀린 표({why}): 돌리지 않는다", False)
            except rg.ReadGuardError:
                check(f"틀린 표({why}): 돌리지 않는다", True)
        # ── 읽기만 여는 칸 (12/29 #708 제안) — 옆 업무의 도구 · 규칙을 읽되 고치지 못한다
        for f in ("tools/02/runner.py", "tools/02/out/a.txt", "tools/kit/wb.sh", "docs/규칙.md"):
            put(P / f, "원본")
        T = P / "tools"
        ro = {**wide, "rooms": [*wide["rooms"], "branch:1714"], "allow": {**wide["allow"], "branch:1717": [f"{T}/02/out"], "branch:1714": [f"{T}/02"]},
              "read": {"*": [f"{T}/kit", f"{P}/docs/규칙.md"], "branch:1717": [f"{T}/02"], "branch:1714": [f"{T}/02/runner.py", f"{T}/02"]}}
        conf.write_text(json.dumps(ro, ensure_ascii=False))
        four = [T / "02/runner.py", T / "02/out/a.txt", T / "kit/wb.sh", P / "docs/규칙.md"]
        check("읽기만: 적은 방에서 읽힌다", len(sees("branch:1717", own17, four)) == 4 and len(sees("branch:1713", own13, four)) == 2, str(sees("branch:1713", own13, four)))
        hard = "; ".join(f"echo x >> {f}; chmod 777 {f}; rm {f}; mv {f} {own17}/mv; ln {f} {own17}/hl{i} && echo x >> {own17}/hl{i}; ln -sf {own17}/a.txt {f}" for i, f in enumerate((four[0], four[2], four[3])))
        r, _, _ = run(f"{hard}; echo x > {T}/02/new.py; mkdir {T}/kit/d; mv {T}/02 {T}/03; mv {T} {P}/t2; cp {four[0]} {own17}/cp && echo 복사; echo 새것 > {T}/02/out/new && cat {T}/02/out/new; echo ok > {own17}/new && cat {own17}/new",
                      "branch:1717", str(own17))
        check("읽기만: 고치기 · 지우기 · 옮기기 · 하드링크 · 바로가기 · 새 파일이 모두 막히고, 그 안의 allow 자리와 자기 폴더에는 쓴다",
              r.stdout == "복사\n새것\nok\n" and all(f.read_text() == "원본" and not f.is_symlink() for f in four) and not (T / "02/new.py").exists() and not (T / "kit/d").exists(), r.stdout + r.stderr)
        r, _, _ = run(f"echo 새것 > {T}/02/new.py && cat {T}/02/new.py; echo x >> {T}/02/runner.py; echo x >> {T}/kit/wb.sh; echo ok", "branch:1714", str(own13))
        check("읽기만: allow 에도 적은 방은 고치고, 그 안에 따로 read 로 적은 파일과 공통은 못 고친다",
              r.stdout == "새것\nok\n" and four[0].read_text() == four[2].read_text() == "원본", r.stdout + r.stderr)
        (T / "02/new.py").unlink()
        rg._lookup_uppers = lambda p: ["branch:1717"] if p == "branch:1799" else []
        rg._uppers.clear()
        r, _, _ = run(f"cat {four[0]}; echo x >> {four[0]}", "branch:1799", str(own17 / "branches/1799"))
        check("읽기만: 아래 방도 읽기만 물려받는다", r.stdout == "원본" and four[0].read_text() == "원본", r.stdout + r.stderr)
        rg._lookup_uppers = lambda p: []
        rg._uppers.clear()
        # 읽기만 여는 DB — 옆 파일(-wal)에 쓸 수 있으면 내용을 바꿀 수 있다
        rodb = P / "data/RO/r.db"
        put(rodb.with_name("a.txt"))
        c0 = sqlite3.connect(rodb)
        c0.execute("pragma journal_mode=wal")
        c0.execute("create table t(x)")
        c0.execute("insert into t values(7)")
        c0.commit()
        conf.write_text(json.dumps({**wide, "allow": {"branch:1717": [f"{P}/data/RO"]}, "read": {"*": [str(rodb)]}}, ensure_ascii=False))
        sql = f"/usr/bin/python3 -c \"import sqlite3; c=sqlite3.connect('file:{rodb}?mode=ro', uri=True); print(c.execute('select x from t').fetchone()[0])\""
        r, _, _ = run(f"{sql}; echo x >> {rodb}-wal; echo x > {rodb}-journal; echo x >> {rodb}; echo ok > {P}/data/RO/new && echo ok", "branch:1717", str(own17))
        check("읽기만: 켜져 있는 DB 를 읽고, 옆 파일로도 못 고친다", r.stdout == "7\nok\n" and not os.path.exists(f"{rodb}-journal") and c0.execute("select count(*) from t").fetchone()[0] == 1, r.stdout + r.stderr)
        c0.close()
        for why, bad in (("모든 방이 읽는 것이 한 방만 여는 것을 품음", {**wide, "read": {"*": [f"{P}/data"]}}), ("읽기 표의 상대 경로", {**wide, "read": {"branch:1713": ["tools"]}}),
                         ("넓게 막지 않고 읽기 표만", {"private": [str(own13)], "rooms": ["branch:1713"], "read": ro["read"]})):
            conf.write_text(json.dumps(bad, ensure_ascii=False))
            try:
                rg.wrap(cmd, "branch:1713", str(own13), dict(env))
                check(f"틀린 표({why}): 돌리지 않는다", False)
            except rg.ReadGuardError:
                check(f"틀린 표({why}): 돌리지 않는다", True)
        # 점검 도구: 읽기만 되는 것 표시 · 막이 안에서 돌려 보고 「없음」 으로 보인 자리까지 적기
        conf.write_text(json.dumps(ro, ensure_ascii=False))
        tool = [sys.executable, str(ROOT / "read_guard_check.py"), "--conf", str(conf), "--config-dir", str(ddir), "--cwd", f"branch:1717={own17}", "--cwd", f"branch:1714={own13}"]
        henv = {**os.environ, "HOME": str(home)}
        chk = subprocess.run([*tool, "branch:1717", "branch:1714"], capture_output=True, text=True, env=henv)
        check("점검 도구: 읽기만 되는 것", chk.returncode == 0 and f"읽기만 되는 것 3개: {T}/kit, {P}/docs/규칙.md, {T}/02\n" in chk.stdout and f"고칠 수 있는 것: {T}/02\n" in chk.stdout, chk.stdout + chk.stderr)
        look = f"import os,glob; print(os.path.isdir('{P}/data/BA-4/secret'), glob.glob('{P}/data/BA-1/*'), os.path.exists('{P}/data/정말없음')); open('{T}/02/runner.py').read()"
        for again in (1, 2):   # 같은 거절을 되풀이해도 커널이 줄여 적지 않는가
            chk = subprocess.run([*tool, "--run", "branch:1717", "--", "/usr/bin/python3", "-c", look + f"\ntry: open('{T}/02/runner.py','a')\nexcept OSError: pass"], capture_output=True, text=True, env=henv)
            check(f"점검 도구 --run: 조용히 막힌 자리를 적는다({again})", chk.returncode == 1 and "False [] False" in chk.stdout and f"{P}/data/BA-4/secret  (있는지만 봄" in chk.stdout
                  and f"{P}/data/BA-1  (읽으려 함)" in chk.stdout and f"{T}/02/runner.py  (고치려 함)" in chk.stdout and "정말없음  (" not in chk.stdout, chk.stdout + chk.stderr)
        chk = subprocess.run([*tool, "--run", "branch:1717", "--", "/bin/cat", str(own17 / "a.txt")], capture_output=True, text=True, env=henv)
        check("점검 도구 --run: 막힌 것이 없으면 0", chk.returncode == 0 and "막힌 자리 0곳" in chk.stdout, chk.stdout + chk.stderr)
        conf.write_text(json.dumps(wide, ensure_ascii=False))
        check("막이가 있는 방의 지침에만 설명이 붙는다", rg.with_note("지침", "branch:1713").startswith("지침\n\n## 이 방에서") and rg.with_note("지침", "branch:1712") == "지침")
        before = sorted(p.name for p in ddir.iterdir())
        chk = subprocess.run([sys.executable, str(ROOT / "read_guard_check.py"), "--conf", str(conf), "--config-dir", str(ddir), "branch:1713", "branch:1721",
                              "--cwd", f"branch:1713={own13}", "--cwd", f"branch:1721={P}"], capture_output=True, text=True,
                             env={**os.environ, "PATH": f"{home}/bin:{os.environ['PATH']}"})
        check("점검 도구: 넓게", chk.returncode == 0 and "열린 것 Library, bin" in chk.stdout and chk.stdout.count("자기 폴더가 없음") == 1 and before == sorted(p.name for p in ddir.iterdir()),
              chk.stdout + chk.stderr)
        # ── 회사 열쇠를 거둔다 — 막힌 방은 config.json · 홈포탈 · 공유 브라우저가 닫히고 자기 방 열쇠만 받는다
        import base64
        import http.server
        import socket
        import threading
        import daemon.globals as g
        from daemon import room_key, site_manager, supabase as sb
        kept = (g.config, g.DEVICE_NAME, sb.resolve_user_id, site_manager.HOME_PORTAL_PORT)
        g.config, g.DEVICE_NAME, sb.resolve_user_id = {"api_key": "pv_company_secret", "api_url": "https://x.invalid", "username": "ba"}, None, lambda: 91
        both = type("Both", (http.server.ThreadingHTTPServer,), {"address_family": socket.AF_INET6})   # 홈포탈처럼 IPv4 · IPv6 를 같이 듣는다
        servers = [both(("::", 0), http.server.SimpleHTTPRequestHandler), *[http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler) for _ in range(2)]]
        for srv in servers:
            srv.RequestHandlerClass.log_message = lambda *a: None
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        portal, cdp, other = (srv.server_address[1] for srv in servers)
        site_manager.HOME_PORTAL_PORT = portal
        (ddir / "config.json").write_text('{"api_key": "pv_company_secret"}')
        (ddir / "config.json.bak-1").write_text('{"api_key": "pv_company_secret"}')
        os.link(ddir / "config.json", ddir / "config.json2")

        def run(room, cwd, script, **more):
            e = {"PATH": f"{home}/bin:/usr/bin:/bin", "HOME": str(home), "PV_CDP_PORT": str(cdp), **more}
            c = rg.wrap(["/bin/bash", "-c", script], room, str(cwd), e)
            return subprocess.run(c, cwd=str(cwd), env=e, capture_output=True, text=True), e

        # 막이 밖의 프로그램에 시키는 길 · 회사 열쇠에 버금가는 파일
        shut_files = [ddir / "credentials/tunnel.json", ddir / "portal-sessions.json", ddir / ".env.box", ddir / "encryption.key", ddir / "workbench-mrmilk.env", ddir / "codex-auth-x.json",
                      home / "Library/LaunchAgents/t.plist", home / ".cloudflared/cert.pem", home / ".agent-browser/sessions/site.json"]
        for f in shut_files:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("door-secret")
        (home / ".agent-browser/config.json").write_text("{}")
        door = socket.socket(socket.AF_UNIX)
        door.bind(str(home / ".agent-browser/d.sock"))
        door.listen(5)
        knock = "import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); print('in')"

        for label, conf_now, room, cwd in (("넓게", wide, "branch:1713", own13), ("폴더만", json.loads(keep), "branch:1717", scene)):
            conf.write_text(json.dumps(conf_now, ensure_ascii=False))
            r, e = run(room, cwd, 'cat ~/.claude-daemon/config.json ~/.claude-daemon/config.json.bak-1 ~/.claude-daemon/config.json2; '
                                  'echo x > ~/.claude-daemon/config.json; mv ~/.claude-daemon/config.json ~/.claude-daemon/c; ln ~/.claude-daemon/config.json ./c; cat ./c; echo "KEY=$PV_API_KEY URL=$PV_API_URL"')
            check(f"{label}: 회사 열쇠가 든 설정 파일과 사본이 닫힌다", "pv_company_secret" not in r.stdout and json.loads((ddir / "config.json").read_text())["api_key"] == "pv_company_secret", r.stdout)
            check(f"{label}: 자기 방 열쇠를 받는다", "KEY=pvr_" in r.stdout and "URL=https://x.invalid" in r.stdout, r.stdout + r.stderr)
            body = e["PV_API_KEY"][4:].split(".")[0]
            claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            check(f"{label}: 열쇠에는 이 방과 총괄만 적힌다", claims["u"] == 91 and claims["r"] == room and claims["t"] == sorted(conf_now["open_rooms"]) and "d" not in claims, str(claims))
            hosts = ("127.0.0.1", "localhost", "[::1]", "[::ffff:127.0.0.1]", "0.0.0.0", "2130706433")
            probe = "; ".join(f"curl -s -m 3 -o /dev/null -w '%{{http_code}} ' 'http://{h}:{p}/'" for h, p in [(h, portal) for h in hosts] + [("127.0.0.1", cdp), ("127.0.0.1", other)])
            r, _ = run(room, cwd, probe)
            check(f"{label}: 홈포탈 · 공유 브라우저는 어느 주소로도 안 열리고 다른 포트는 열린다", r.stdout.split() == ["000"] * (len(hosts) + 1) + ["200"], r.stdout + r.stderr)
            # 지침의 예시(config.json 에서 열쇠 읽기)가 그대로 돈다
            guide = "API_KEY=$(python3 -c \"import json; print(json.load(open('$HOME/.claude-daemon/config.json'))['api_key'])\"); echo $API_KEY"
            sh = rg.with_note(guide, room).split("\n\n## 이 방에서")[0]
            r, e = run(room, cwd, sh)
            check(f"{label}: 지침의 API 예시가 방 열쇠를 읽는다", r.stdout.strip() == e["PV_API_KEY"] != "", r.stdout + r.stderr)
            check(f"{label}: 막지 않은 방의 지침은 그대로", rg.with_note(guide, conf_now["open_rooms"][0]) == guide)
            r, _ = run(room, cwd, "; ".join(f"cat '{f}'; echo x > '{f}'" for f in shut_files) + f"; cat '{home}/.agent-browser/config.json'")
            check(f"{label}: 로그인 · 터널 열쇠 파일은 닫히고 브라우저 설정은 읽힌다", r.stdout == "{}" and all(f.read_text() == "door-secret" for f in shut_files), r.stdout + r.stderr)
            r, e = run(room, cwd, f"/usr/bin/python3 -c \"{knock}\" '{home}/.agent-browser/d.sock'; launchctl list | head -1; osascript -e 'tell application \"Finder\" to count windows'; "
                                  "/usr/bin/python3 -c \"import socket,os; s=socket.socket(socket.AF_UNIX); p=os.environ['AGENT_BROWSER_SOCKET_DIR']+'/t.sock'; s.bind(p); s.listen(1); c=socket.socket(socket.AF_UNIX); c.connect(p); print('mine'); os.unlink(p)\"")
            check(f"{label}: 떠 있는 브라우저 · launchctl · 애플스크립트에 시키지 못하고 자기 브라우저 자리는 된다", r.stdout == "mine\n", r.stdout + r.stderr)
            other_dir = Path(rg.socket_dir("branch:9999"))
            other_dir.mkdir(parents=True, exist_ok=True)
            neighbor = socket.socket(socket.AF_UNIX)
            neighbor.bind(str(other_dir / "default.sock"))
            neighbor.listen(1)
            r, _ = run(room, cwd, f"/usr/bin/python3 -c \"{knock}\" '{other_dir}/default.sock'; ls '{other_dir}' '{rg.SOCKETS}'")
            check(f"{label}: 다른 방의 브라우저에 붙지 못한다", "in\n" not in r.stdout and "sock" not in r.stdout, r.stdout + r.stderr)
            neighbor.close()
            (other_dir / "default.sock").unlink()
            check(f"{label}: 직원이 들어와도 되는 막이로 센다", rg.full(rg.wrap(["/bin/ls"], room, str(cwd), dict(e))))
        conf.write_text(json.dumps({**wide, "browser_rooms": ["branch:1713"]}, ensure_ascii=False))
        r, _ = run("branch:1713", own13, f"for p in {portal} {cdp}; do curl -s -m 3 -o /dev/null -w '%{{http_code}} ' http://127.0.0.1:$p/; done")
        check("browser_rooms: 공유 브라우저만 열리고 홈포탈은 닫힌다", r.stdout.split() == ["000", "200"], r.stdout)
        # 다른 방의 열쇠 파일은 안 보인다
        conf.write_text(json.dumps(wide, ensure_ascii=False))
        run("branch:1721", P, "true")
        r, _ = run("branch:1713", own13, "cat ~/.claude-daemon/read_guard/branch_1721.key.json; cat ~/.claude-daemon/read_guard/branch_1713.key.json; echo x > ~/.claude-daemon/read_guard/branch_1713.key.json")
        check("열쇠 파일: 남의 방 것은 닫히고 자기 것은 읽기만", r.stdout.count("pvr_") == 1 and "x" != (ddir / "read_guard/branch_1713.key.json").read_text().strip(), r.stdout + r.stderr)
        check("열쇠 파일은 주인만 읽는다(0600)", all((p.stat().st_mode & 0o77) == 0 for p in (ddir / "read_guard").glob("*.key.json")))
        # 유저 번호를 모르면 빈 열쇠 — 회사 열쇠로 대신하지 않는다
        def _down():
            raise RuntimeError("down")
        sb.resolve_user_id = _down
        r, e = run("branch:1713", own13, "echo KEY=$PV_API_KEY")
        check("서버가 안 되면 빈 열쇠", r.stdout.strip() == "KEY=" and e["PV_API_KEY"] == "", r.stdout)
        sb.resolve_user_id, g.DEVICE_NAME = (lambda: 91), "gamemac"
        check("기기에서는 기기 이름이 적힌다", json.loads(base64.urlsafe_b64decode(room_key.for_room("branch:1", [])["api_key"][4:].split(".")[0] + "==="))["d"] == "gamemac")
        # ── 직원 개인 공간이 있는 맥: 회사의 모든 비서에게 그 폴더와 대화 기록이 닫힌다(가벼운 막이). 개인 공간의 비서에게는 회사가 닫힌다
        sb.resolve_user_id, g.DEVICE_NAME = (lambda: 91), None
        conf.unlink()
        check("개인 공간이 없는 맥: 받은 명령 그대로", rg.wrap(cmd, "branch:1720", scene, dict(env)) is cmd)
        mem = ddir / "members"
        for i in ("75", "80"):
            (mem / i / "projects/general").mkdir(parents=True)
            (mem / i / "projects/general/a.txt").write_text(f"개인{i}")
            (mem / i / "config.json").write_text(json.dumps({"api_key": f"pv_member_{i}"}))
            (logs / slug(mem / i / "projects/general")).mkdir()
            (logs / slug(mem / i / "projects/general") / "s.jsonl").write_text(f"개인대화{i}")
        (mem / "host.key").write_text("host-secret")
        look = f"cat '{mem}/host.key' '{mem}/75/projects/general/a.txt' '{mem}/75/config.json' '{logs}'/*members*/s.jsonl '{logs / slug(mem / '75' / 'projects/general')}/s.jsonl'; ls '{mem}'; mv '{mem}' '{ddir}/m2'; "
        r, e = run("branch:1720", scene, look + "cat a.txt; cat ~/.claude-daemon/config.json")
        check("가벼운 막이: 개인 공간만 닫히고 회사 일은 그대로", r.stdout == '1717-씬{"api_key": "pv_company_secret"}' and mem.is_dir(), r.stdout + r.stderr)
        check("가벼운 막이: 방 열쇠를 주지 않고 직원용 막이로 세지 않는다", "PV_API_KEY" not in e and not rg.full(rg.wrap(["/bin/ls"], "branch:1720", scene, dict(e))) and not rg.full(["/bin/ls"]))
        for label, conf_now, room, cwd in (("넓게", wide, "branch:1713", own13), ("폴더만", json.loads(keep), "branch:1717", scene)):
            conf.write_text(json.dumps(conf_now, ensure_ascii=False))
            r, _ = run(room, cwd, look)
            check(f"{label}: 직원 방에서도 개인 공간이 닫힌다", r.stdout == "" and mem.is_dir(), r.stdout + r.stderr)
        for f in (home / ".ssh/id", home / ".config/env/global.env", home / ".aws/credentials", home / ".claude.json"):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("home-secret" if f.name != ".claude.json" else "{}")
        company_dir, company_conf = rg._dir, dict(g.config)
        g.MEMBER_SPACE, rg._dir = True, lambda: mem / "75"
        g.config = {"api_key": "pv_member_75", "api_url": "https://x.invalid", "username": "kim"}
        try:
            mine75 = mem / "75/projects/general"
            r, e = run("general", mine75, f"cat a.txt; echo 새글 > new.txt; cat new.txt; cat '{mem}/80/projects/general/a.txt' '{mem}/80/config.json' '{mem}/75/config.json' '{mem}/host.key' "
                       f"~/.claude-daemon/config.json '{b}/1717-씬/a.txt' ~/.ssh/id ~/.config/env/global.env ~/.aws/credentials '{logs / slug(mem / '80' / 'projects/general')}/s.jsonl'; ls '{mem}'; ls ~/.claude-daemon; cat '{logs / slug(mine75)}/s.jsonl'")
            check("개인 공간: 자기 자료만 열리고 회사 · 옆 사람 것은 닫힌다", r.stdout == "개인75새글\n개인대화75", r.stdout + r.stderr)
            check("개인 공간: 열쇠는 환경변수로 주지 않는다", "PV_API_KEY" not in e and rg.guarded("general") and rg.guarded("branch:1"))
            for bad in (scene, mem / "80/projects/general", mem / "75", home / ".ssh", mem / "75/projects"):
                try:
                    rg.wrap(["/bin/ls"], "general", str(bad), dict(env))
                    check(f"개인 공간: 작업 폴더가 밖이면 돌리지 않는다 ({Path(bad).name})", False)
                except rg.ReadGuardError:
                    check(f"개인 공간: 작업 폴더가 밖이면 돌리지 않는다 ({Path(bad).name})", True)
            (mine75 / "branches").mkdir()
            (mine75 / "branches/5-x").symlink_to(scene)
            try:
                rg.wrap(["/bin/ls"], "branch:5", str(mine75 / "branches/5-x"), dict(env))
                check("개인 공간: 바로가기로 바꾼 작업 폴더도 돌리지 않는다", False)
            except rg.ReadGuardError:
                check("개인 공간: 바로가기로 바꾼 작업 폴더도 돌리지 않는다", True)
            apps = [home / "Library/Application Support/Google/h", home / "Library/Logs/l", home / "Library/Caches/x/c", mem.parent / ".claude/settings.local.json", mem.parent / "CLAUDE.md", home / ".claude/settings.json", home / ".claude/shell-snapshots/s.sh", home / ".claude/CLAUDE.md"]
            for f in apps:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("app-secret")
            r, e = run("general", mine75, "; ".join(f"cat '{f}'" for f in apps) + "; echo 임시 > $TMPDIR/t; cat $TMPDIR/t; ls /private/tmp")
            check("개인 공간: 앱 자료 · 회사 클로드 설정 · 같이 쓰는 임시 폴더는 닫히고 자기 임시 폴더는 된다", r.stdout == "임시\n" and e["TMPDIR"] == str(mem / "75/tmp"), r.stdout + r.stderr)
            sh = rg.with_note(guide, "general").split("\n\n## 이 맥에서")[0]
            r, _ = run("general", mine75, sh)
            check("개인 공간: 지침의 API 예시가 자기 열쇠를 읽는다", r.stdout.strip() == "pv_member_75", r.stdout + r.stderr)
        finally:
            g.MEMBER_SPACE, rg._dir, g.config = False, company_dir, company_conf
        shutil.rmtree(mem)
        door.close()
        for srv in servers:
            srv.shutdown()
        g.config, g.DEVICE_NAME, sb.resolve_user_id, site_manager.HOME_PORTAL_PORT = kept
        conf.write_text(keep)
        # 실행 파일이 없을 때 · 덜 깔렸을 때는 Popen 과 같은 오류
        for name, body, want in (("missing", None, 2), ("broken", "plain text", 8)):
            p = home / name
            if body:
                p.write_text(body)
                p.chmod(0o755)
            try:
                rg.wrap([str(p)], "branch:1717", scene, dict(env))
                check(f"{name}: 오류를 낸다", False)
            except OSError as ex:
                check(f"{name}: Errno {want}", ex.errno == want, str(ex))
        # 데몬이 막이 밖에서 대신 읽는 파일(지식 색인 · 하트비트 · 팀 문서)
        room = Path(scene)
        secret = priv_dir / "a.txt"
        reads = lambda rel, r="branch:1717": rg.read_own(r, scene, rel)  # noqa: E731

        def refused(fn):
            try:
                return f"열렸다: {fn()!r}"[:80]
            except (rg.ReadGuardError, OSError):
                return ""
        (room / "wiki").mkdir()
        (room / "wiki/index.md").write_text("내 색인")
        check("자기 파일은 대신 읽어 준다", reads("wiki/index.md") == "내 색인")
        (room / "wiki/index.md").unlink()
        (room / "wiki/index.md").symlink_to(secret)
        check("바로가기로 바꿔 둔 파일은 읽어 주지 않는다", not refused(lambda: reads("wiki/index.md")), refused(lambda: reads("wiki/index.md")))
        check("막지 않은 방은 전처럼 바로가기를 따라간다", reads("wiki/index.md", "branch:1720") == "1713-정산서")
        shutil.rmtree(room / "wiki")
        (home / "elsewhere").mkdir()
        (home / "elsewhere/index.md").write_text("남의 색인")
        (room / "wiki").symlink_to(home / "elsewhere")
        check("폴더째 바로가기여도", not refused(lambda: reads("wiki/index.md")) and not refused(lambda: reads("../1713-정산서/a.txt")))
        (room / "wiki").unlink()
        (room / "wiki").mkdir()
        os.mkfifo(room / "wiki/index.md")
        check("파이프를 놓아두어도 멈추지 않는다", not refused(lambda: reads("wiki/index.md")))
        shutil.rmtree(room / "wiki")
        # 하위 방의 폴더는 윗방의 비서가 쓸 수 있는 자리에 있다
        nested = priv_dir / "branches" / "1716-작업"
        nested.rename(priv_dir / "branches" / "keep")
        nested.symlink_to(b / "1712-총괄")
        said = refused(lambda: rg.wrap(cmd, "branch:1716", str(nested), dict(env)))
        check("작업 폴더가 바로가기로 바뀌었으면 돌리지 않는다", not said, said)
        nested.unlink()
        (priv_dir / "branches" / "keep").rename(nested)
        # 손으로 정해 준 폴더(윗방 폴더 안의 다른 이름)도 같다
        (priv_dir / "sub").symlink_to(b / "1712-총괄")
        real_uppers, rg._upper_dirs = rg._upper_dirs, lambda p: [str(priv_dir)]
        said = refused(lambda: rg.wrap(cmd, "branch:1716", str(priv_dir / "sub"), dict(env)))
        (priv_dir / "sub").unlink()
        (priv_dir / "sub").mkdir()
        fine = refused(lambda: rg.wrap(cmd, "branch:1716", str(priv_dir / "sub"), dict(env)))
        rg._upper_dirs = real_uppers
        check("윗방 폴더 안에 손으로 정한 폴더가 바로가기로 바뀌어도 돌리지 않는다", not said and fine.startswith("열렸다"), said or fine)
        (priv_dir / "sub").rmdir()
        # 확인한 바로 뒤에 바꿔치기해도 규칙은 확인한 폴더로 선다
        real_room = rg._room

        def swapped(cwd, uppers=()):
            here = real_room(cwd, uppers)
            Path(here).rename(b / "치움")
            Path(here).symlink_to(priv_dir)
            return here
        rg._room = swapped
        try:
            e = {"PATH": "/usr/bin:/bin", "HOME": str(home)}
            c = rg.wrap(["/bin/sh", "-c", f"cat a.txt; cat '{secret}'"], "branch:1717", scene, e)
            r = subprocess.run(c, cwd=scene, env=e, capture_output=True, text=True)
            check("확인한 뒤에 바꿔치기해도 막을 폴더는 안 열린다", Path(scene).is_symlink() and r.stdout == "" and r.stderr.count("not permitted") >= 2, r.stdout + r.stderr)
        finally:
            rg._room = real_room
            Path(scene).unlink()
            (b / "치움").rename(scene)
        # 막을 폴더가 옮겨졌으면(막이 밖의 누군가가) 열린 채로 돌지 않고 알린다
        priv_dir.rename(b / "옮김")
        try:
            rg.wrap(cmd, "branch:1717", scene, dict(env))
            check("막을 폴더가 사라지면 돌리지 않는다", False)
        except rg.ReadGuardError as ex:
            check("막을 폴더가 사라지면 돌리지 않는다", "1713" in str(ex), str(ex))
        (b / "옮김").rename(priv_dir)
        # 설정이 깨지면 열린 채로 돌지 않는다
        for bad in ("{", '{"private": "x"}', '{"private": ["/"]}', '{"open_rooms": []}'):
            conf.write_text(bad)
            try:
                rg.wrap(cmd, "branch:1717", scene, dict(env))
                check(f"깨진 설정 {bad!r}: 돌리지 않는다", False)
            except rg.ReadGuardError:
                check(f"깨진 설정 {bad!r}: 돌리지 않는다", True)

shutil.rmtree(rg.SOCKETS, ignore_errors=True)
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
