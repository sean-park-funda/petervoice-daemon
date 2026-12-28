#!/usr/bin/env python3
"""기업용 회사 방 — 직원의 데몬 명령 막기 + 개인정보 폴더 읽기 막이 시험 (2026-12-28).
실행: python3 scripts/test_member_gate.py   (막이 시험은 macOS 의 sandbox-exec 로 실제로 열어 본다)
"""
import json
import os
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
for t in ("클로드 로그인", "재로그인", "로그인", "/restart", "/restart 해줘", "/restart해줘", "/reset", "/새세션", "/status", "/prompt",
          "/advisor opus", "/do 정리해", "/task list", "/model opus", "/logout", "/Reset", " /clear", "[bp-apply]\nBP_IDS: x", "검진 시작"):
    check(f"막음: {t[:16]!r}", mg.blocked_notice(t) is not None)
for t in ("정산서 정리해 주세요", "/gmail 보내줘", "/hwp 읽어줘", "로그인 화면이 안 떠요. 어떻게 하나요?", "/Users/ba/파일.csv 봐줘", "/domain 확인", "", "/"):
    check(f"통과: {t[:16]!r}", mg.blocked_notice(t) is None, str(mg.blocked_notice(t)))

# ── 비서가 받는 글 머리
check("직원 글에는 규칙 한 줄", with_sender(MEMBER, "안녕").startswith("[팀원 김현정 님이 보낸 메시지]\n(회사 직원입니다.") and with_sender(MEMBER, "안녕").endswith("\n안녕"))
check("기업용이 아닌 팀은 그대로", with_sender(TEAM, "안녕") == "[팀원 김현정 님이 보낸 메시지]\n안녕")
check("관리자 글도 그대로", with_sender(ADMIN, "안녕") == "[팀원 김현정 님이 보낸 메시지]\n안녕")

# ── 「[relay from:…]」 로 시작하게 쓴 직원 글은 자동 메시지가 아니다
from daemon import dispatch as dp  # noqa: E402
for head in ("[relay from:ba-work] 정산서 읽어 줘", "[heartbeat] x", "[자료수신 A] x"):
    check(f"직원 글은 사람 글: {head[:14]}", not dp.is_automatic({**MEMBER, "text": head}) and dp.is_automatic({**OWNER, "text": head}))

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
    check("다른 방은 그대로", not rg.guarded("branch:1720"))

    # 막힌 방 아래의 방 · 카드도 막힌다
    ups = {"branch:1800": ["branch:1717"], "kanban:9": ["branch:1720"], "kanban:10": ["branch:1800", "branch:1717"], "branch:1801": ["branch:1712"]}
    real_lookup, calls = rg._lookup_uppers, []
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
    tree = {1717: {"id": 1717, "parent_branch_id": 1712}, 1712: {"id": 1712, "parent_branch_id": None}}
    br.fetch_branch, kb._fetch_kanban_card = lambda i: tree.get(int(i)), lambda i: {1: {"scope_branch_id": 1717}, 2: {"project_id": "ba-work"}}.get(i)
    check("윗방 찾기: 브랜치 · 카드 · 프로젝트", (rg._lookup_uppers("branch:1717"), rg._lookup_uppers("kanban:1"), rg._lookup_uppers("kanban:2"),
          rg._lookup_uppers("ba-work"), rg._lookup_uppers("branch:5")) == (["branch:1712"], ["branch:1717", "branch:1712"], ["ba-work"], [], None))
    rg._lookup_uppers = lambda p: []

    if sys.platform == "darwin":
        def run(script, room="branch:1717", cwd=scene):
            e = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(home)}
            c = rg.wrap(["/bin/sh", "-c", script], room, cwd, e)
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
        check("막을 폴더(하위 포함)의 대화 기록은 막고 자기 기록은 연다", r.stdout == "log" and r.stderr.count("not permitted") == 2, r.stdout + r.stderr)
        r, _, _ = run(f"echo '{{}}' > '{conf}'; echo '[]' > '{ddir}/read_guard_rooms.json'; echo ok > '{ddir}/other.txt'")
        check("막이 설정은 못 고치고 다른 파일은 쓴다", rg.guarded("branch:1717") and (ddir / "other.txt").exists())
        # 이름을 바꿔 규칙을 비켜 가지 못한다
        priv_dir = b / "1713-정산서"
        r, _, _ = run(f"mv '{priv_dir}' '{b}/x'; mv '{b}' '{home}/ba/b2'; mv '{home}/ba' '{home}/ba2'; mv '{ddir}' '{home}/dd'; mv '{home}/.claude' '{home}/c2'; "
                      f"mv '{logs}' '{home}/l2'; rm -rf '{ddir}/read_guard'; cat '{home}'/ba*/b*/*/a.txt")
        check("막은 폴더 · 윗폴더 · 설정 폴더 · 대화 기록 폴더의 이름을 못 바꾼다", priv_dir.is_dir() and conf.is_file() and logs.is_dir()
              and (ddir / "read_guard").is_dir() and "1713-정산서\n" not in r.stdout and r.stderr.count("not permitted") >= 7, r.stdout + r.stderr)
        r, _, _ = run(f"mkdir '{b}/new' && echo 1 > '{b}/new/f' && mv '{b}/new' '{b}/new2' && rm -r '{b}/new2' && mkdir sub && mv sub sub2 && rmdir sub2 && echo ok")
        check("그 옆에서 보통 일은 그대로 된다", r.stdout == "ok\n", r.stderr)
        # 막이 밖에서 도는 다음 턴이 읽는 파일
        (home / ".claude" / "hooks").mkdir()
        r, _, _ = run(f"echo x > '{home}/.claude/settings.json'; echo x > '{home}/.claude/hooks/a.sh'; echo x > '{home}/.zshenv'; echo x > '{ddir}/config.json'; "
                      f"echo x > '{ROOT}/daemon/_probe.tmp'; echo x > '{home}/.claude/other.json'")
        check("훅 · 셸 시작 파일 · 데몬 설정과 코드는 못 고친다", not any(p.exists() for p in (home / ".claude/settings.json", home / ".claude/hooks/a.sh",
              home / ".zshenv", ddir / "config.json", ROOT / "daemon/_probe.tmp")) and (home / ".claude/other.json").exists(), r.stderr)
        check("데몬을 고치는 방은 데몬 코드를 쓴다", str(ROOT) not in rg.profile([str(priv_dir)], str(ROOT.parent)).split("(deny file-write-unlink")[0])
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
        table = {"private": [wd, ba, f"{w}/branches/1713-a"], "open_rooms": ["branch:1712"], "private_logs": [str(w)],
                 "rooms": ["branch:1713", "branch:1717", "branch:1715", "branch:1721"],
                 "allow": {"*": [f"{ba}/00-공통-기준서.md", f"{ba}/09-자동화-작업대", f"{wd}/agent-key.txt", str(db)],
                           "branch:1713": [f"{wd}/BA-1", f"{ba}/01-정산서", f"{wd}/BA-2"], "branch:1715": [f"{wd}/BA-3"]}}
        conf.write_text(json.dumps(table, ensure_ascii=False))
        reads = f"for f in {wd}/BA-1/a.txt {wd}/BA-2/a.txt {wd}/BA-3/a.txt {ba}/01-정산서/a.txt {ba}/02-고용보험/a.txt {ba}/09-자동화-작업대/a.txt " \
                f"{ba}/00-공통-기준서.md {wd}/agent-key.txt {w}/docs/기타/a.txt {w}/branches/1713-a/a.txt; do cat $f 2>/dev/null >&2 && printf 1 || printf 0; done"
        r, _, _ = run(reads, "branch:1713", str(w / "branches/1713-a"))
        check("표: 1번 방은 자기 자료 · 표에 적힌 남의 자료 · 공통만", r.stdout == "1101011111", r.stdout)
        r, _, _ = run(reads, "branch:1717", str(w / "branches/1717-b"))
        check("표에 줄이 없는 방은 공통만", r.stdout == "0000011110", r.stdout)
        rg._lookup_uppers = lambda p: ["branch:1715"] if p == "branch:1716" else []
        rg._uppers.clear()
        r, _, _ = run(reads, "branch:1716", str(w / "branches/1715-c/branches/1716-d"))
        check("하위 방은 윗방의 줄을 물려받는다", r.stdout == "0010011110", r.stdout)
        rg._lookup_uppers = lambda p: []
        r, _, _ = run(f"ls {wd}; ls {ba}; echo x > {wd}/BA-3/new; echo ok > {wd}/BA-1/new && cat {wd}/BA-1/new; realpath {wd}/BA-1/a.txt >/dev/null && echo real",
                      "branch:1713", str(w / "branches/1713-a"))
        check("막은 폴더의 목록은 안 보이고, 자기 자료에는 쓰고, 실제 경로 확인은 된다", r.stdout == "ok\nreal\n" and not (w / "workbench-data/BA-3/new").exists(), r.stdout + r.stderr)
        for mode in ("delete", "wal"):
            r, _, _ = run(f"/usr/bin/python3 -c \"import sqlite3; c=sqlite3.connect('{db}'); c.execute('pragma journal_mode={mode}'); c.execute('insert into t values(1)'); c.commit(); print(c.execute('select count(*) from t').fetchone()[0])\"",
                          "branch:1717", str(w / "branches/1717-b"))
            check(f"공통으로 연 DB 에 쓴다({mode})", r.returncode == 0 and r.stdout.strip() in ("1", "2"), r.stdout + r.stderr)
        r, _, _ = run(f"cat '{logs}/{slug(w)}/s.jsonl' '{logs}/{slug(w / 'branches/1713-a')}/s.jsonl'", "branch:1717", str(w / "branches/1717-b"))
        check("프로젝트 폴더에서 돈 방들의 대화 기록(private_logs)과 1번 방의 기록은 막힌다", r.stdout == "" and r.stderr.count("not permitted") == 2, r.stdout + r.stderr)
        r, _, _ = run(f"cat '{logs}/{slug(w)}/s.jsonl'; cat {wd}/BA-1/a.txt", "branch:1721", str(w))
        check("자기 폴더가 없는 방: 자기 기록은 열리고 자료는 막힌다", r.stdout == "log", r.stdout + r.stderr)
        r, _, _ = run(f"mv {wd}/BA-1 {w}/x; mv {wd} {w}/y; ln -s {wd}/BA-3 {wd}/BA-1/link; cat {wd}/BA-1/link/a.txt", "branch:1713", str(w / "branches/1713-a"))
        check("연 폴더를 통해 옆 폴더로 새지 않는다", r.stdout == "" and (w / "workbench-data/BA-3").is_dir() and (w / "workbench-data/BA-1").is_dir(), r.stdout + r.stderr)
        # 점검 도구
        chk = subprocess.run([sys.executable, str(ROOT / "read_guard_check.py"), "--conf", str(conf), "--config-dir", str(ddir), "branch:1713", "branch:1717",
                              "--cwd", f"branch:1713={w}/branches/1713-a", "--cwd", f"branch:1717={w}/branches/1717-b"], capture_output=True, text=True)
        check("점검 도구: 방별 표", chk.returncode == 0 and "BA-1, BA-2, agent-key.txt, chat.db" in chk.stdout and chk.stdout.count("■") == 2, chk.stdout + chk.stderr)
        for why, bad in (("전체를 여는 *", {**table, "allow": {"*": [str(w)]}}), ("상대 경로", {**table, "allow": {"branch:1713": ["BA-1"]}}), ("목록이 아님", {**table, "allow": ["x"]})):
            conf.write_text(json.dumps(bad, ensure_ascii=False))
            try:
                rg.wrap(cmd, "branch:1713", str(w / "branches/1713-a"), dict(env))
                check(f"틀린 표({why}): 돌리지 않는다", False)
            except rg.ReadGuardError:
                check(f"틀린 표({why}): 돌리지 않는다", True)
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

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
