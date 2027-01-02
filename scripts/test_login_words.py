#!/usr/bin/env python3
"""「로그인」 한 단어에 클로드 인증 만료 안내가 잘못 나가지 않는지 (2026-12-30 숨고 로그인 이야기 중 「로그인?」 사고).

실행: python3 scripts/test_login_words.py   (네트워크 없음 · 임시 폴더와 가짜 CLI — 어떤 자리의 실제 로그인도 건드리지 않는다)
워커 · 러너 · 재로그인 엔진은 진짜가 돌고, 가짜 CLI 가 mode 파일에 따라 「정상 답」 또는 실제 인증 만료 문구를 낸다.
클라우드 데몬은 진짜 처리 함수(CloudWorker)를 가짜 로그인 세션 · 가짜 턴으로 돌린다.
"""
import json
import queue  # noqa: F401  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

FAILS = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  {detail!r}"))
    if not cond:
        FAILS.append(label)


import daemon.relogin as relogin  # noqa: E402
import daemon.limits as limits  # noqa: E402
import daemon.claude_runner as cr  # noqa: E402
import daemon.worker as worker  # noqa: E402
import daemon.supabase as dsupa  # noqa: E402
import daemon.team as dteam  # noqa: E402

CLEAR = ("재로그인", "재로그인?", "클로드 로그인", "클로드 로그인.", "클로드 로그인해줘", "클로드 연결", "/login", "/relogin", "relogin", "Claude 로그인")
VAGUE = ("로그인", "로그인?", "로 그 인", "연결", "연결?", "인증", "계정 연결", "로그인해줘", "로그인하기", "login", "Login?")
PLAIN = ("숨고 로그인", "로그인 화면이 안 떠요", "연결됐어?", "", None)

print("[낱말]")
for t in CLEAR:
    check(f"분명한 말: {t!r}", relogin.is_login_trigger(t) and not relogin.is_vague_login_word(t))
for t in VAGUE:
    check(f"애매한 말: {t!r}", relogin.is_vague_login_word(t) and not relogin.is_login_trigger(t))
for t in PLAIN:
    check(f"평범한 글: {t!r}", not relogin.is_vague_login_word(t) and not relogin.is_login_trigger(t))

# ── 맥 데몬 ─────────────────────────────────────────────────────
_td = tempfile.TemporaryDirectory(prefix="pv-login-words-")
tmp = Path(_td.name)
mode, prompts = tmp / "mode", tmp / "prompts"
EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"
fake_cli = tmp / "claude"
fake_cli.write_text(f'''#!{sys.executable}
import json, sys
out = lambda e: print(json.dumps(e), flush=True)
if sys.argv[1:3] == ["auth", "login"]:
    sys.stdout.write("https://claude.com/cai/oauth/authorize?code=true&state=st1\\r\\nPaste code here if prompted > "); sys.stdout.flush()
    sys.stdin.readline(); sys.exit(1)
if sys.argv[1:3] == ["auth", "status"]:
    print('{{"loggedIn": true}}'); sys.exit(0)   # 실제 CLI 도 만료 뒤에 true 라고 답한다
open({str(prompts)!r}, "a").write(json.dumps(sys.argv[-1]) + "\\n")
out({{"type": "system", "subtype": "init", "session_id": "s1"}})
if open({str(mode)!r}).read() == "dead":
    out({{"type": "assistant", "message": {{"model": "<synthetic>", "content": [{{"type": "text", "text": {EXPIRED!r}}}]}}, "session_id": "s1"}})
    out({{"type": "result", "subtype": "success", "is_error": True, "result": {EXPIRED!r}, "session_id": "s1"}})
    sys.exit(1)
out({{"type": "assistant", "message": {{"model": "m", "content": [{{"type": "text", "text": "숨고는 아직 로그아웃 상태입니다"}}]}}, "session_id": "s1"}})
out({{"type": "result", "subtype": "success", "is_error": False, "result": "숨고는 아직 로그아웃 상태입니다", "session_id": "s1"}})
''')
fake_cli.chmod(0o755)

said = []


def fake_api(api_key, method, path, body=None, timeout=30, **kw):
    if path == "/api/bot/reply":
        said.append(body["text"])
    return {"success": True}


relogin.CLAUDE_CMD = cr.CLAUDE_CMD = str(fake_cli)
relogin.api_request = cr.api_request = worker.api_request = fake_api
limits._live_seat_settings = lambda: (None, {})
limits._live_accounts = lambda: {}
limits.ensure_agents_md_ignored = lambda d: None
cr.resolve_account_config_dir = lambda p: str(tmp / "seat")
cr._fetch_project_settings = dsupa._fetch_project_settings = lambda p: {}
cr.build_project_prompt = lambda p: "sys"
cr.get_project_dir = worker.get_project_dir = lambda p: str(tmp)
cr.update_session_by_key = cr.reset_session = lambda *a, **k: None
cr.get_session_id = lambda p: None
cr.resolve_user_id = worker.resolve_user_id = lambda: None
cr.config.update(api_key="k", stream_input=False)   # 본문을 인자 끝으로 넘기는 길로 고정
cr.g.claude_semaphore = threading.Semaphore(2)
worker.enqueue_message = worker.dequeue_message = worker.mark_message_processed = lambda *a: None
worker.decrypt_message = lambda m: m
worker.rewrite_for_voice = lambda s: s
dteam.is_team_project = lambda p: False

w = object.__new__(worker.Worker)   # 스레드 · 디스패처 없이 메서드만 쓴다
w.api_key, w.bot_name, w.heartbeat = "k", "test", lambda **kw: None
_mid = [910000]


def turn(text, state="live", project="zz_login_words", keep=False, wait_link=False, **extra):
    """한 메시지를 처리하고 (채팅에 나간 글, 비서가 받은 프롬프트) 를 돌려준다."""
    if not keep:
        relogin._session.cancel()
        time.sleep(0.1)
    said.clear()
    prompts.write_text("")
    mode.write_text(state)
    _mid[0] += 1
    w.process_message({"id": _mid[0], "project": project, "text": text, **extra})
    end = time.time() + (8 if wait_link else 0.3)
    while time.time() < end and not (wait_link and any("https://claude.com" in s for s in said)):
        time.sleep(0.05)
    return list(said), [json.loads(x) for x in prompts.read_text().splitlines()]


print("[맥 · 로그인이 멀쩡할 때]")
for t in ("로그인?", "연결", "인증"):
    out, got = turn(t)
    check(f"{t!r}: 비서가 답하고 링크 · 만료 안내가 없다", any("숨고는 아직" in s for s in out) and not any("만료" in s or "링크" in s for s in out), out)
    check(f"{t!r}: 비서가 원문과 안내 한 줄을 받는다", len(got) == 1 and t in got[0] and "「클로드 로그인」" in got[0], got)
    check(f"{t!r}: 로그인 창을 띄우지 않는다", relogin.status()["state"] == "idle", relogin.status())
out, got = turn("안녕")
check("평범한 글에는 안내를 붙이지 않는다", len(got) == 1 and "시스템 안내" not in got[0], got)
out, got = turn("클로드 로그인", wait_link=True)
check("분명한 말: 바로 링크가 나간다(비서를 부르지 않는다)", any("https://claude.com" in s for s in out) and not got, (out, got))
check("  만료됐다고 말하지 않는다", not any("만료되었습니다" in s for s in out), out)

print("[맥 · 링크를 보낸 뒤]")
out, got = turn("로그인", keep=True, wait_link=True)
check("같은 방의 「로그인」: 링크를 다시 보낸다", any("https://claude.com" in s for s in out) and not got, (out, got))
out, got = turn("로그인", keep=True, project="zz_other_room")
check("다른 방의 「로그인」: 평소 대화", len(got) == 1 and not any("https://claude.com" in s for s in out), (out, got))
check("도는 턴에 넣을지: 링크를 보낸 뒤면 안 넣는다", not worker._plain_chat_text("로그인"))
relogin._session.cancel()
check("도는 턴에 넣을지: 평소에는 평범한 글이다", worker._plain_chat_text("로그인?") and not worker._plain_chat_text("재로그인"))

print("[맥 · 로그인이 정말 끝났을 때]")
out, got = turn("로그인", "dead", wait_link=True)
check("「로그인」 한 단어로도 링크가 나간다", any("https://claude.com" in s for s in out), out)
check("  이때는 만료됐다고 말한다", any("인증이 만료되었습니다" in s for s in out), out)

print("[맥 · 10분이 지났을 때]")
saved_ttl, relogin.SESSION_TTL_SEC = relogin.SESSION_TTL_SEC, 3
for t, state, want, no in (("재로그인", "live", "쓰던 클로드 로그인은 바뀌지 않았습니다", "실패"), ("안녕", "dead", "재로그인에 실패했어요", "바뀌지 않았습니다")):
    turn(t, state, wait_link=True)
    end = time.time() + 10
    while time.time() < end and not any(want in s for s in said):
        time.sleep(0.1)
    check(f"{t!r} ({state}): {want}", any(want in s for s in said) and not any(no in s for s in said), said)
relogin.SESSION_TTL_SEC = saved_ttl
relogin._session.cancel()

# ── 클라우드 데몬 ────────────────────────────────────────────────
print("[클라우드]")
try:
    import cloud_daemon as cd
except Exception as e:
    cd = None
    check("cloud_daemon 을 불러온다", False, repr(e))
if cd:
    check("낱말 목록이 맥과 같다", cd._LOGIN_TRIGGERS == relogin._LOGIN_TRIGGERS and cd._VAGUE_LOGIN_WORDS == relogin._VAGUE_LOGIN_WORDS
          and cd.with_login_hint("x") == relogin.with_login_hint("x"))
    creplies, cprompts, state = [], [], {"cred": True, "status": "ok"}

    class FakeLogin:
        def __init__(self, uid): self.state = "waiting_code"
        def start(self): return "https://claude.com/cai/x"
        def terminate(self): pass
        def expired(self): return False

    cd.LoginSession = FakeLogin
    cd.has_credentials = lambda uid: state["cred"]
    cd.provision_unix_user = cd.record_turn = cd.collect_usage_after_turn = lambda *a, **k: None
    cd.user_limits = lambda uid: None
    cd.over_disk_quota = lambda uid: False
    cd.fetch_attachments = lambda *a: []
    cd.user_api = lambda key, method, path, body=None, **k: (creplies.append(body["text"]) if path == "/api/bot/reply" else None) or {}
    cd.run_claude_turn = lambda uid, project, prompt: (cprompts.append(prompt), ("보통 답", state["status"]))[1]
    cd.roster = type("R", (), {"get": staticmethod(lambda uid: {"apiKey": "k"})})()
    c = object.__new__(cd.CloudWorker)
    c._processed = set()
    c.mark_processed = c.set_working = c.maybe_warn_quota = c.notify_external_dead_end = lambda *a, **k: None

    def cturn(text, cred=True, status="ok", keep=False):
        state.update(cred=cred, status=status)
        if not keep:
            cd.login_sessions.clear()
        creplies.clear()
        cprompts.clear()
        _mid[0] += 1
        c.process({"id": _mid[0], "user_id": 999, "project": "general", "text": text, "api_key": "k"})
        return any("https://claude.com" in s for s in creplies), list(cprompts)

    link, got = cturn("로그인?")
    check("연결된 유저의 「로그인?」: 평소 대화", not link and len(got) == 1 and "로그인?" in got[0] and "「클로드 로그인」" in got[0], (link, got))
    check("연결된 유저의 「클로드 로그인」: 링크", cturn("클로드 로그인") == (True, []))
    check("링크를 보낸 뒤의 「로그인」: 새 링크", cturn("로그인", keep=True) == (True, []))
    check("아직 연결 전의 「로그인」: 링크", cturn("로그인", cred=False) == (True, []))
    link, got = cturn("안녕", status="auth")
    check("인증 만료로 끝난 턴(시험 전제)", not link and any("만료됐어요" in s for s in creplies), creplies)
    check("  그다음 「로그인」: 링크", cturn("로그인") == (True, []))
    cturn("안녕")
    check("  턴이 다시 정상으로 돌면 「로그인」은 평소 대화", not cturn("로그인")[0])

for f in (Path.home() / ".claude-daemon" / "prompts").glob("_combined_zz_*login_words*"):
    f.unlink()
for f in (Path.home() / ".claude-daemon" / "prompts").glob("_combined_zz_other_room*"):
    f.unlink()
print("\nFAILS:", len(FAILS))
sys.exit(1 if FAILS else 0)
