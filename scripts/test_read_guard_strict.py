"""비밀값까지 닫기(read_guard strict) · 키체인 창구 · 프로젝트째 막기 (2027-01-01). 실제 sandbox-exec 로 확인한다.

    python3 scripts/test_read_guard_strict.py
진짜 키체인은 건드리지 않는다 — 창구가 부르는 `security` 를 시험용 프로그램으로 바꿔 둔다.
"""
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

sys.argv = [sys.argv[0], "--config-dir", tempfile.mkdtemp()]
Path(sys.argv[2], "config.json").write_text('{"api_key": "x"}')
import queue  # noqa: E402,F401
import logging.handlers  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parent))
import daemon.globals as g  # noqa: E402
from daemon import keychain_gate as kg, prompts, read_guard as rg, room_key, supabase as sb  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name, "" if ok else f"→ {detail}"[:1500])
    fails += not ok


# ── 창구가 받아 주는 부탁 (순수 함수)
S = "ccd3d094"
yes = [["find-generic-password", "-a", "u", "-w", "-s", f"Claude Code-credentials-{S}"], ["find-generic-password", "-a", "u", "-w", "-s", f"Claude Code-{S}"],
       ["add-generic-password", "-U", "-a", "u", "-s", f"Claude Code-credentials-{S}", "-X", "7b7d"], ["delete-generic-password", "-a", "u", "-s", f"Claude Code-{S}"],
       ["find-generic-password", "-s", f"Claude Code-credentials-{S}-2"], ["add-generic-password", "-U", "-a", "u", "-s", "Claude Code-write-check", "-X", "00"]]
no = [[], ["-i"], ["dump-keychain"], ["dump-keychain", "-d"], ["list-keychains"], ["export"], ["find-internet-password", "-s", "naver.com", "-w"],
      ["find-generic-password", "-s", "www.peter-voice.site", "-w"], ["find-generic-password", "-w"], ["find-generic-password", "-a", "u", "-w"],
      ["find-generic-password", "-s", f"Claude Code-{S}", "-s", "www.peter-voice.site", "-w"], ["find-generic-password", "-l", "x", "-s", f"Claude Code-{S}"],
      ["find-generic-password", "-s", f"Claude Code-{S}", "/Users/x/Library/Keychains/login.keychain-db"], ["find-generic-password", "-s", "Claude Code-credentials-00000000", "-w"],
      ["find-generic-password", "-s", "Claude Code-credentials", "-w"], ["find-generic-password", "-s", "petervoice-claude-accounts", "-w"], ["find-generic-password", "-s"],
      ["add-generic-password", "-U", "-A", "-s", f"Claude Code-{S}", "-X", "00"], ["add-generic-password", "-T", "/bin/x", "-s", f"Claude Code-{S}"], ["find-generic-password", "-g", "-s", "x"],
      ["find-generic-password", "-s", f"Claude Code-{S}\nfind-generic-password -s naver.com"], ["find-generic-password", "-wa", "u", "-s", f"Claude Code-{S}"]]
for a in yes:
    check(f"창구: 된다 {' '.join(a)[:70]}", kg.allowed(a, S))
for a in no:
    check(f"창구: 안 된다 {' '.join(a)[:70]!r}", not kg.allowed(a, S))
check("창구: 기본 자리는 번호 없는 로그인만", kg.allowed(["find-generic-password", "-s", "Claude Code-credentials", "-w"], "") and not kg.allowed(yes[0], ""))
check("창구: 자리 번호가 CLI 와 같다", kg._seat("/Users/sean/.claude-seats/devahn") == S and kg._seat(None) == "")
typed = lambda text: kg._answer({"args": ["-i"], "in": base64.b64encode(text.encode()).decode()}, S)
kg.SECURITY = "/bin/echo"
check("창구: 표준 입력으로 받은 명령도 한 줄씩 본다", typed(f'add-generic-password -U -a "u" -s "Claude Code-credentials-{S}" -X "00"\n')["rc"] == 0
      and typed(f'find-generic-password -s "Claude Code-{S}"\nfind-generic-password -s naver.com -w\n')["rc"] == 44 and typed("")["rc"] == 44 and typed("help\n")["rc"] == 44)
# `security` 는 따옴표를 shlex 와 다르게 읽는다 — 우리 눈에는 클로드 항목인데 다른 것을 꺼내는 줄
check("창구: 따옴표로 속인 줄은 거절한다", typed(f'find-generic-password -s "Claude Code-{S}" -a a" -s Claude\\ Code-credentials -w -a "u\n')["rc"] == 44
      and typed(f'find-generic-password -s "Claude Code-{S}" -a "a\\"b"\n')["rc"] == 44)
check("창구: 받은 글이 아니라 새로 적은 줄을 넘긴다", kg._rebuilt(f"find-generic-password  -w -a 'u' -s Claude\\ Code-{S}", S) == f'find-generic-password -w -a "u" -s "Claude Code-{S}"\n')

with tempfile.TemporaryDirectory() as td:
    home = Path(os.path.realpath(td))
    os.environ["HOME"] = str(home)
    ddir = home / ".claude-daemon"
    ddir.mkdir()
    rg._dir = lambda: ddir
    g.SECRETS_ENV_PATH = ddir / "secrets.env"
    P, other = home / "Projects/surv", home / "Projects/money"
    sub = P / "branches/20-sub"
    for d in (P, sub, other, P / "docs"):
        d.mkdir(parents=True, exist_ok=True)
        (d / "a.txt").write_text(d.name)
    hidden = [".ssh/id", ".aws/credentials", ".config/env/global.env", ".config/gh/hosts.yml", ".pv-browser-x/Cookies", ".later/made.txt", ".cache/other/x", ".local/share/opencode/auth.json",
              ".claude/gcp-oauth.keys.json", ".claude/.credentials.json", "Library/Keychains/login.keychain-db", "Library/Application Support/Chrome/Cookies", "Library/Cookies/c", "Library/Logs/l",
              "Library/Caches/Chrome/x", ".context-mode/x", ".zsh_history",
              ".claude-archive/projects/x/old.jsonl", ".claude-daemon-old/.env.secrets", ".claude-daemon-old/projects/x", ".claude-seats/b/.claude.json", ".claude-seats/b/projects/x",
              ".zshrc", ".npmrc", ".claude.json", ".claude/settings.local.json"]
    usable = [".nvm/node", ".local/bin/tool", ".cache/whisper-cpp/m.bin", ".cache/huggingface/hub/m", ".npm/x", ".gitconfig", "Library/Fonts/f", "Library/Caches/pip/x", ".claude/skills/a.md", ".agents/skills/a.md"]
    for n in [*hidden, *usable]:
        (home / n).parent.mkdir(parents=True, exist_ok=True)
        (home / n).write_text(n)
    logs = home / ".claude/projects"
    for d in (P, sub, other):
        (logs / rg._slug(str(d))).mkdir(parents=True)
        (logs / rg._slug(str(d)) / "s1.jsonl").write_text("log")
    conf = ddir / "read_guard.json"
    base = {"wide": True, "strict": True, "rooms": ["project:surv"], "secrets": {"branch:20": ["GIVEN_TOKEN"]}}
    put = lambda **more: conf.write_text(json.dumps({**base, **more}, ensure_ascii=False))
    put()
    g.config, g.DEVICE_NAME, sb.resolve_user_id = {"api_key": "pv_company", "api_url": "https://x.invalid", "username": "o"}, None, lambda: 1
    sb.get_project_dir = lambda p: str(P if p == "surv" else other)
    from daemon import branches as br, kanban as kb
    tree = {20: {"id": 20, "project_id": "surv", "parent_branch_id": None, "title": "하위"}, 21: {"id": 21, "project_id": "surv", "parent_branch_id": 20}, 30: {"id": 30, "project_id": "money", "parent_branch_id": None}}
    br.fetch_branch = lambda i: tree.get(int(i))
    kb._fetch_kanban_card = lambda i: {1: {"project_id": "surv"}, 2: {"project_id": "surv", "scope_branch_id": 20}, 3: {"project_id": "money"}}.get(int(i))

    # ── 프로젝트째 막기
    check("프로젝트째: 본방 · 브랜치 · 손자 · 카드가 막히고 다른 프로젝트는 그대로", [rg.guarded(r) for r in ("surv", "branch:20", "branch:21", "kanban:1", "kanban:2", "money", "branch:30", "kanban:3")]
          == [True] * 5 + [False] * 3)
    key = lambda room: json.loads(base64.urlsafe_b64decode(rg._write_key(room, rg.load())["api_key"][4:].split(".")[0] + "==="))
    check("프로젝트째: 안의 방들은 프로젝트 열쇠를 같이 쓴다", [(key(r)["r"], key(r).get("p")) for r in ("surv", "branch:21", "kanban:2")] == [("surv", 1)] * 3)
    put(rooms=["branch:20"])
    check("브랜치만 막으면 열쇠도 그 방 것", (key("branch:20")["r"], key("branch:20").get("p"), rg.guarded("surv"), rg.guarded("branch:21")) == ("branch:20", None, False, True))
    put(trusted_rooms=["branch:20"])
    check("trusted_rooms: 직원이 있어도 막지 않는다(아래 방까지) · 릴레이 대상은 아니다", (rg.guarded("branch:20"), rg.guarded("branch:21"), rg.guarded("surv"), rg.note_member("branch:20"), key("surv").get("t"))
          == (False, False, True, False, None))
    put()

    # ── 막이 안에서 실제로 열어 본다
    calls = home / "calls"
    fake = Path(sys.argv[2]) / "security"   # 진짜 키체인 대신
    fake.write_text(f'#!/bin/bash\n[ "$1" = -i ] && cat >> {calls}\necho "$@" >> {calls}\necho LOGIN\n')
    fake.chmod(0o755)
    kg.SECURITY = str(fake)
    seat = home / ".claude-seats/a"
    (seat / "projects").mkdir(parents=True)
    (seat / ".credentials.json").write_text("own")
    me = kg._seat(str(seat))

    def run(room, cwd, script, **more):
        e = {"PATH": "/usr/bin:/bin", "HOME": str(home), "CLAUDE_CONFIG_DIR": str(seat), **more}
        c = rg.wrap(["/bin/bash", "-c", script], room, str(cwd), e)
        return subprocess.run(c, cwd=str(cwd), env=e, capture_output=True, text=True, timeout=60), e

    def sees(room, cwd, names):
        r, _ = run(room, cwd, "; ".join(f'head -c1 "{home / n}" >/dev/null 2>&1 && echo "{n}"' for n in names) + "; true")
        return r.stdout.splitlines()

    check("숨은 폴더 · 키체인 · 앱 자료 · 남의 프로젝트는 닫힌다", sees("surv", P, [*hidden, "Projects/money/a.txt"]) == [], sees("surv", P, [*hidden, "Projects/money/a.txt"]))
    check("도구가 쓰는 자리와 자기 폴더는 열린다", sees("surv", P, [*usable, "Projects/surv/a.txt", "Projects/surv/docs/a.txt", ".claude-seats/a/.credentials.json"]) == [*usable, "Projects/surv/a.txt", "Projects/surv/docs/a.txt", ".claude-seats/a/.credentials.json"],
          sees("surv", P, [*usable, "Projects/surv/a.txt", "Projects/surv/docs/a.txt", ".claude-seats/a/.credentials.json"]))
    near = ["Projects/surv/docs/a.txt", "Projects/surv/branches/20-sub/a.txt", f".claude/projects/{rg._slug(str(P))}/s1.jsonl"]
    check("프로젝트째: 본방과 아래 방이 프로젝트 폴더를 같이 쓰고, 다른 프로젝트의 대화는 안 보인다", sees("surv", P, near) == near and sees("branch:20", sub, near[:2]) == near[:2]
          and sees("surv", P, [f".claude/projects/{rg._slug(str(other))}/s1.jsonl"]) == [], (sees("surv", P, near), sees("branch:20", sub, near)))
    put(read={"project:surv": [str(other / "a.txt")]})
    check("표의 줄을 프로젝트째 적으면 아래 방에서도 읽힌다", sees("branch:20", sub, ["Projects/money/a.txt"]) == ["Projects/money/a.txt"])
    put()
    r, _ = run("surv", P, f'echo x > {home}/.local/bin/tool; echo x > {home}/.claude/skills/a.md; echo x > {home}/.claude/CLAUDE.md; echo ok > docs/new.txt; echo ok > {home}/.npm/new; cat docs/new.txt {home}/.npm/new')
    check("다른 방도 실행하는 프로그램 · 스킬 · 지침은 못 고치고 자기 폴더와 캐시에는 쓴다", r.stdout == "ok\nok\n" and (home / ".local/bin/tool").read_text() == ".local/bin/tool" and (home / ".claude/skills/a.md").read_text() == ".claude/skills/a.md"
          and not (home / ".claude/CLAUDE.md").exists(), r.stdout + r.stderr)

    # ── 비밀값
    (ddir / "secrets.env").write_text('BANK_PW="1"\nGIVEN_TOKEN="2"\nCLAUDE_TRICKY="3"\nbroken line\n')
    secret_env = {"BANK_PW": "1", "GIVEN_TOKEN": "2", "CLAUDE_TRICKY": "3", "NEW_SERVICE_KEY": "4", "SSH_AUTH_SOCK": "/x", "LANG": "ko", "CLAUDE_CODE_X": "5", "PV_PROJECT": "surv"}
    names = lambda text: {n for n in secret_env if f"{n}=" in text}
    r, _ = run("surv", P, "env", **secret_env)
    check("비밀값: 모르는 이름까지 전부 빠지고 도는 데 필요한 것만 남는다", names(r.stdout) == {"LANG", "CLAUDE_CODE_X", "PV_PROJECT"}, names(r.stdout))
    r, _ = run("branch:21", sub, "env", **secret_env)
    check("비밀값: 적어 준 방과 그 아래 방에는 그것만", names(r.stdout) == {"LANG", "CLAUDE_CODE_X", "PV_PROJECT", "GIVEN_TOKEN"}, names(r.stdout))
    put(secrets={"project:surv": ["*"]})
    check("비밀값: * 는 전부(지금까지와 같음)", names(run("surv", P, "env", **secret_env)[0].stdout) == set(secret_env))
    put()
    check("막지 않은 방의 환경은 그대로", (lambda e: rg.wrap(["/bin/ls"], "money", str(other), e) == ["/bin/ls"] and e == secret_env)(dict(secret_env)))
    try:
        rg.wrap(["/bin/ls"], "surv", str(P))
        check("환경을 안 넘기면 돌리지 않는다", False)
    except rg.ReadGuardError:
        check("환경을 안 넘기면 돌리지 않는다", True)

    # ── 다른 방이 막이 밖에서 실행하게 될 자리
    (home / ".claude/shell-snapshots").mkdir()
    (home / ".claude/shell-snapshots/s.sh").write_text("ok")
    (seat / ".claude.json").write_text("{}")
    r, _ = run("surv", P, f'echo x > {seat}/.claude.json; mv {P}/a.txt {seat}/.claude.json; echo x >> {home}/.claude/shell-snapshots/s.sh; echo x > {home}/.claude/shell-snapshots/new.sh; cat {seat}/.claude.json {home}/.claude/shell-snapshots/s.sh')
    check("CLI 상태 파일 · 셸 스냅숏은 읽기만", r.stdout == "{}ok" and not (home / ".claude/shell-snapshots/new.sh").exists() and (P / "a.txt").exists(), r.stdout + r.stderr)
    r, e = run("surv", P, "/bin/zsh -lc 'echo $PATH; command -v security'")
    check("로그인 셸에서도 PATH 와 창구가 그대로다", r.stdout.splitlines() == [e["PATH"], str(rg._shim(str(seat)))], r.stdout + r.stderr)

    # ── 키체인 창구
    r, e = run("surv", P, f'security find-generic-password -a u -w -s "Claude Code-credentials-{me}"; echo "rc=$?"; security find-generic-password -w -s naver.com; echo "rc=$?"; '
               f'echo "add-generic-password -U -a u -s \\"Claude Code-credentials-{me}\\" -X 00" | security -i; echo "rc=$?"; echo "find-generic-password -s naver.com -w" | security -i; echo "rc=$?"')
    check("창구: 막이 안에서 자기 로그인만 읽고 갱신한다", r.stdout == "LOGIN\nrc=0\nrc=44\nLOGIN\nrc=0\nrc=44\n", r.stdout + r.stderr)
    check("창구: 거절한 부탁은 키체인에 닿지 않는다", "naver" not in calls.read_text() and '-X "00"' in calls.read_text(), calls.read_text())
    sock, shim = kg.sock_path(str(seat)), rg._shim(str(seat))
    check("창구: 소켓 · 프로그램은 주인만", os.stat(sock).st_mode & 0o77 == 0 and os.stat(shim).st_mode & 0o277 == 0)
    r, _ = run("surv", P, f'echo x > "{shim}"; rm -f "{shim}" "{sock}"; ls "{shim.parent.parent}"; security find-generic-password -s "Claude Code-{me}"')
    check("창구: 그 방이 프로그램이나 소켓을 바꿔 놓지 못한다", r.stdout == "LOGIN\n" and "import" in shim.read_text() and os.path.exists(sock), r.stdout + r.stderr)
    junk = socket.socket(socket.AF_UNIX)
    junk.connect(sock)
    junk.sendall(b"not json\n")
    junk.close()
    check("창구: 엉뚱한 글이 와도 계속 받는다", "LOGIN" in run("surv", P, f'security find-generic-password -s "Claude Code-{me}"')[0].stdout)
    dead = Path(rg.SOCKETS) / "kc-999999-base.sock"
    dead.touch()
    kg._sweep(rg.SOCKETS)
    check("창구: 죽은 프로세스의 소켓만 치운다", not dead.exists() and os.path.exists(sock))

    # ── 같은 맥의 다른 비서에게 바로 말 걸기 · 더 닫을 포트
    os.makedirs(rg.CLI_SOCKETS, exist_ok=True)
    peer = f"{rg.CLI_SOCKETS}/test-{os.getpid()}.sock"
    a, b = socket.socket(socket.AF_UNIX), socket.socket()
    a.bind(peer)
    a.listen(1)
    b.bind(("127.0.0.1", 0))
    b.listen(1)
    put(ports=[b.getsockname()[1]])
    knock = "import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); print('in')"
    r, _ = run("surv", P, f'/usr/bin/python3 -c "{knock}" {peer}; ls {rg.CLI_SOCKETS}; nc -z -w 2 127.0.0.1 {b.getsockname()[1]} && echo port')
    check("다른 비서의 소켓 · 적어 둔 포트는 닫힌다", r.stdout == "" and "not permitted" in r.stderr, r.stdout + r.stderr)
    os.unlink(peer)
    put()

    # ── 지침
    check("공통 지침 · 전체 색인 · 명부는 막힌 방에 넣지 않는다", rg.guest_common("surv", "주인의 지침") == rg.GUEST_COMMON and rg.guest_common("money", "주인의 지침") == "주인의 지침"
          and not rg.sees_company("branch:20") and rg.sees_company("money") and "볼 수 없다" in prompts.apply_roster_placeholder("{담당자 명부}", "surv"))
    (ddir / "read_guard_common.md").write_text("우리 회사 지침")
    check("공통 지침을 회사가 따로 적을 수 있다", rg.guest_common("surv", "주인의 지침") == "우리 회사 지침")
    check("막힌 방의 설명에 비밀값 이야기와 받은 이름이 적힌다", "비밀번호 · API 열쇠" in rg.with_note("지침", "surv") and "GIVEN_TOKEN" in rg.with_note("지침", "branch:20") and "GIVEN_TOKEN" not in rg.with_note("지침", "surv")
          and rg.with_note("지침", "money") == "지침")

    # ── 예전 설정은 그대로 · 틀린 설정은 돌리지 않는다
    conf.write_text(json.dumps({"wide": True, "rooms": ["surv"]}))
    r, e = run("surv", P, f"env; head -c1 {home}/.ssh/id", **secret_env)
    check("strict 를 안 켠 회사는 전과 같다(비밀값 · 숨은 폴더 · 지침 · 키체인 도구)", names(r.stdout) == set(secret_env) and r.stdout.endswith(".") and "/read_guard/bin/" not in e["PATH"]
          and rg.guest_common("surv", "x") == "x" and "비밀번호 · API" not in rg.with_note("지침", "surv"), r.stdout[-200:] + r.stderr)
    for bad in ({"strict": True, "private": [], "rooms": ["surv"]}, {"wide": True, "secrets": {"*": ["A"]}}, {"wide": True, "strict": True, "secrets": ["A"]}, {"wide": True, "strict": True, "ports": ["5432"]}):
        conf.write_text(json.dumps(bad))
        try:
            rg.guarded("surv")
            check(f"틀린 설정 {bad}: 돌리지 않는다", False)
        except rg.ReadGuardError:
            check(f"틀린 설정 {bad}: 돌리지 않는다", rg.guest_common("surv", "x") == rg.GUEST_COMMON and not rg.sees_company("surv"))

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(bool(fails))
