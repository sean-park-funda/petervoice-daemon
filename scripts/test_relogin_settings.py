#!/usr/bin/env python3
"""설정 화면 재로그인 — DB 상태와 엔진이 어긋나는 경우 시험 (2026-12-19).

실행: python3 scripts/test_relogin_settings.py
가짜 `claude` CLI(링크를 찍고 코드를 기다리는 스크립트)를 실제 pty 로 띄운다 — 엔진·브리지 코드는 진짜가 돈다.
DB 는 메모리 안의 한 줄이고, 웹 서버의 전이 규칙(PATCH /api/bot/status)을 그대로 흉내 낸다.
어떤 자리의 실제 로그인도 건드리지 않는다.
"""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import daemon.limits as limits  # noqa: E402
import daemon.relogin as relogin  # noqa: E402
import daemon.relogin_settings as rs  # noqa: E402

fails = []


def check(name, got, want):
    ok = got == want
    print(("OK  " if ok else "FAIL") + f" {name}: {got!r}" + ("" if ok else f" (기대 {want!r})"))
    if not ok:
        fails.append(name)


# ── 가짜 CLI ────────────────────────────────────────────────────
GOOD_CODE = "A" * 24 + "#" + "b" * 12
BAD_CODE = "Z" * 24 + "#" + "y" * 12
fake_dir = tempfile.mkdtemp(prefix="pv-fake-cli-")
fake = os.path.join(fake_dir, "claude")
pidlog = os.path.join(fake_dir, "pids")
with open(fake, "w") as f:
    f.write(f'''#!/usr/bin/env python3
import os, sys, time
if sys.argv[1:3] == ["auth", "status"]:
    print('{{"loggedIn": false}}'); sys.exit(0)
with open({pidlog!r}, "a") as fh:
    fh.write(str(os.getpid()) + "\\n")
n = sum(1 for _ in open({pidlog!r}))
sys.stdout.write("Opening browser...\\r\\nhttps://claude.com/cai/oauth/authorize?code=true&state=st%d&n=%d\\r\\nPaste code here if prompted > " % (n, n))
sys.stdout.flush()
code = sys.stdin.readline().strip()
if code == {GOOD_CODE!r}:
    print("Login successful."); sys.exit(0)
print("Invalid code"); sys.exit(1)
''')
os.chmod(fake, 0o755)
relogin.CLAUDE_CMD = fake
limits._live_seat_settings = lambda: (None, {})
limits._live_accounts = lambda: {}

# ── 가짜 DB (웹 서버의 전이 규칙 포함) ────────────────────────────
IN_FLIGHT = ("requested", "starting", "url_ready", "code_submitted", "verifying")
FROM = {"starting": ("requested",), "url_ready": ("starting",), "verifying": ("code_submitted",),
        "done": IN_FLIGHT, "failed": IN_FLIGHT}
db = {"relogin_state": None, "relogin_url": None, "relogin_code": None}
history = []          # 데몬이 쓴 상태(받아들여진 것만)
rejected = []         # 서버가 거절한 상태 쓰기
api_down = {"get": False, "patch": False}
chat = []             # 채팅 모드가 보낸 글


def fake_get(user_id):
    return {} if api_down["get"] else dict(db)


def fake_patch(fields):
    if api_down["patch"]:
        return False
    if "relogin_code" in fields:
        db["relogin_code"] = fields["relogin_code"]
    if "relogin_state" in fields:
        new = fields["relogin_state"]
        if db["relogin_state"] in FROM.get(new, ()):
            db["relogin_state"] = new
            if "relogin_url" in fields:
                db["relogin_url"] = fields["relogin_url"]
            history.append(new)
        else:
            rejected.append((db["relogin_state"], new))
    return True


rs.get_relogin_status = fake_get
rs.patch_relogin = fake_patch
chat_to = []          # 그 글이 간 프로젝트
relogin._session._reply = lambda text, project=None: (chat.append(text), chat_to.append(project))
# 성공 뒤 사용량 새로고침(실제 API 호출)은 시험에서 띄우지 않는다 — 결과 알림(_publish_result)은 진짜 코드가 돈다
import types  # noqa: E402
_hb = types.ModuleType("daemon.heartbeat")
_hb.collect_and_store_usage = lambda: None
sys.modules["daemon.heartbeat"] = _hb
RESULT_WORDS = ("재로그인 완료", "재로그인에 실패")     # 채팅 모드가 결과를 알릴 때의 문구


def chat_results():
    return [c for c in chat if any(w in c for w in RESULT_WORDS)]


# ── 도우미 ──────────────────────────────────────────────────────
def poll(n=1):
    for _ in range(n):
        rs.poll_relogin(1)


def wait_for(cond, timeout=8.0):
    # 맥이 바쁠 때(부하 100 안팎) 가짜 CLI 하나 뜨는 데 몇 초가 걸린다 — 기다리는 상한만 넉넉히(통과할 때는 곧바로 돌아온다)
    end = time.time() + timeout * 4
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def web_start():
    db.update(relogin_state="requested", relogin_url=None, relogin_code=None)


def web_cancel():
    db.update(relogin_state=None, relogin_url=None, relogin_code=None)


def web_code(code):
    assert db["relogin_state"] == "url_ready", db
    db.update(relogin_state="code_submitted", relogin_code=code)


def alive(pid):
    """그 pid 가 아직 도는 프로세스인가(거둔 좀비는 False)."""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:
        return False


def pids():
    try:
        return [int(x) for x in open(pidlog).read().split()]
    except FileNotFoundError:
        return []


def reset_all():
    relogin.cancel()
    wait_for(lambda: not any(alive(p) for p in pids()), 6)
    with relogin._session.lock:
        relogin._session.reset()
    web_cancel()
    time.sleep(0.2)   # 취소 알림 스레드가 끝나게
    history.clear(); rejected.clear(); chat.clear(); chat_to.clear()
    api_down.update(get=False, patch=False)
    rs._orphan_polls = 0
    rs._flow_live = False
    rs._starting_write_fails = 0


def to_url_ready():
    web_start(); poll()
    return wait_for(lambda: db["relogin_state"] == "url_ready")


# ══ 1. 평소 길 ═══════════════════════════════════════════════════
reset_all()
web_start(); poll()
check("1 시작 → starting", history[:1], ["starting"])
check("1 링크 준비", wait_for(lambda: db["relogin_state"] == "url_ready"), True)
check("1 링크가 DB 에", (db["relogin_url"] or "").startswith("https://claude.com/cai/oauth/authorize?"), True)
web_code(GOOD_CODE); poll()
check("1 코드는 넣자마자 DB 에서 지움", db["relogin_code"], None)
check("1 완료", wait_for(lambda: db["relogin_state"] == "done"), True)
check("1 거친 상태", history, ["starting", "url_ready", "verifying", "done"])
check("1 로그인 프로세스 안 남음", wait_for(lambda: not any(alive(p) for p in pids()), 6), True)

# ══ 2. 틀린 코드 → 실패, 「다시 시도」는 바로 새 링크 ═══════════════
reset_all()
check("2 링크 준비", to_url_ready(), True)
first_url = db["relogin_url"]
web_code(BAD_CODE); poll()
check("2 틀린 코드 → 실패", wait_for(lambda: db["relogin_state"] == "failed"), True)
web_start(); poll()
check("2 다시 시도 → 새 링크", wait_for(lambda: db["relogin_state"] == "url_ready") and db["relogin_url"] != first_url, True)

# ══ 3. 취소 → 로그인 프로세스가 끝나고, 뒤늦은 「실패」가 안 적힌다 ═══
reset_all()
check("3 링크 준비", to_url_ready(), True)
p3 = pids()[-1]
web_cancel(); poll()
check("3 취소 → 엔진 idle", relogin.status()["state"], "idle")
check("3 취소 → 로그인 프로세스 끝남", wait_for(lambda: not alive(p3), 6), True)
time.sleep(0.5); poll(2)
check("3 취소 뒤 DB 는 비어 있음(뒤늦은 실패 없음)", (db["relogin_state"], rejected), (None, []))

# ══ 4. 취소 직후 다시 시작 (전: 옛 로그인이 10분 뒤 끝날 때까지 「준비 중」 → 「실패」) ═══
reset_all()
check("4 링크 준비", to_url_ready(), True)
url_a = db["relogin_url"]
web_cancel(); poll()
web_start()
t0 = time.time(); poll()
check("4 새 링크가 바로 준비", wait_for(lambda: db["relogin_state"] == "url_ready", 8), True)
check("4 새 링크는 다른 링크", db["relogin_url"] not in (None, url_a), True)
check("4 곧바로(전: 옛 로그인이 끝나는 10분 뒤)", time.time() - t0 < 30, True)

# ══ 5. 데몬이 취소를 보기 전에 다시 시작 (5초 폴링 사이: url_ready → 취소 → 시작) ═══
reset_all()
check("5 링크 준비", to_url_ready(), True)
url_a, p5 = db["relogin_url"], pids()[-1]
web_cancel(); web_start()         # 데몬은 null 을 한 번도 못 봤다
poll()
check("5 옛 로그인을 끝내고 새 링크", wait_for(lambda: db["relogin_state"] == "url_ready" and db["relogin_url"] != url_a, 8), True)
check("5 옛 프로세스 끝남", wait_for(lambda: not alive(p5), 6), True)
poll(3)
check("5 옛 세션의 「실패」가 새 요청을 덮지 않음", (db["relogin_state"], "failed" in history), ("url_ready", False))
web_code(GOOD_CODE); poll()
check("5 새 링크의 코드로 완료", wait_for(lambda: db["relogin_state"] == "done"), True)

# ══ 6. 채팅 재로그인이 먼저 떠 있을 때 설정 화면에서 시작 (인증 만료 뒤 — 전: 10분까지 「준비 중」) ═══
reset_all()
relogin.start("general")          # 채팅 모드(on_event 없음)
check("6 채팅 링크가 먼저 나감", wait_for(lambda: len(chat) == 1 and "https://" in chat[0]), True)
p6 = pids()[-1]
web_start(); poll()
check("6 설정 화면 링크 준비", wait_for(lambda: db["relogin_state"] == "url_ready", 8), True)
check("6 엔진 세션은 설정 화면 것", relogin.status()["mode"], "settings")
check("6 채팅 쪽 프로세스 끝남", wait_for(lambda: not alive(p6), 6), True)
check("6 채팅에 「실패」를 보내지 않음", chat_results(), [])
check("6 그 채팅에 「그 로그인은 멈췄다」 한 줄", wait_for(lambda: [c for c in chat if "멈췄어요" in c] != [], 3)
      and chat_to[-1], "general")
web_cancel(); poll()
time.sleep(0.3)
check("6 설정 화면 세션을 취소할 때는 채팅에 아무것도 안 보냄", len([c for c in chat if "멈췄어요" in c]), 1)

# 6b. 설정 화면 로그인이 「완료」를 알리기 직전에 채팅 재로그인이 새로 떠도(세션 칸이 새 세션 것으로 바뀐다),
#     설정 화면 결과는 DB 로 간다 — 채팅으로 새지 않는다
reset_all()
check("6b 링크 준비", to_url_ready(), True)
orig_warn = relogin._session._account_warning
relogin._session._account_warning = lambda flow=None: (time.sleep(0.8), None)[1]   # done 표시와 알림 사이를 벌린다
web_code(GOOD_CODE); poll()
check("6b 엔진 done(아직 알리기 전)", wait_for(lambda: relogin.status()["state"] == "done", 8) and db["relogin_state"], "verifying")
relogin.start("branch:77")        # 이 틈에 채팅 쪽이 새 세션을 띄움
check("6b 설정 화면 결과는 DB 에 done", wait_for(lambda: db["relogin_state"] == "done", 5), True)
wait_for(lambda: any("https://" in c for c in chat), 5)
check("6b 채팅에는 새 세션의 링크만(옛 세션의 결과 없음)", chat_results(), [])
relogin._session._account_warning = orig_warn

# 6c. 기본 폴더가 터미널 전용이면 요청을 실패로 닫고, 살아 있는 채팅 재로그인은 끊지 않는다
reset_all()
relogin.start("general")
wait_for(lambda: relogin.status()["state"] == "waiting_code")
import daemon.limits as _lim
real_account_policy = _lim.account_policy
_lim.account_policy = lambda d=None: {"label": "kim", "relogin": "terminal", "config_dir": d}
web_start(); poll()
check("6c 터미널 전용 → 실패로 닫음", db["relogin_state"], "failed")
check("6c 채팅 재로그인은 그대로", (relogin.status()["state"], relogin.status()["mode"]), ("waiting_code", "chat"))
_lim.account_policy = real_account_policy

# ══ 7. 취소는 채팅 재로그인을 끝내지 않는다 ═════════════════════════
reset_all()
relogin.start("general")
check("7 채팅 링크", wait_for(lambda: relogin.status()["state"] == "waiting_code"), True)
poll(2)                           # DB 는 null — 설정 화면은 아무것도 안 한 상태
check("7 DB null 이어도 채팅 세션 그대로", (relogin.status()["state"], relogin.status()["mode"]), ("waiting_code", "chat"))

# ══ 8. 진행 중에 데몬이 재시작됨 (DB 는 url_ready, 엔진에는 세션 없음) ═══
reset_all()
db.update(relogin_state="url_ready", relogin_url="https://claude.com/cai/oauth/authorize?dead=1")
poll()
check("8 한 번은 넘긴다(결과를 쓰는 중일 수 있다)", db["relogin_state"], "url_ready")
poll()
check("8 두 번째에 실패로 닫음", db["relogin_state"], "failed")
reset_all()
db.update(relogin_state="url_ready", relogin_url="https://claude.com/cai/oauth/authorize?dead=1")
web_code(GOOD_CODE); poll()
check("8 죽은 링크의 코드 → 실패 + 코드 지움", (db["relogin_state"], db["relogin_code"]), ("failed", None))
reset_all()
relogin.start("general")          # 재시작 뒤 인증 만료 턴이 채팅 세션을 띄운 상태
wait_for(lambda: relogin.status()["state"] == "waiting_code")
db.update(relogin_state="url_ready", relogin_url="https://claude.com/cai/oauth/authorize?dead=1")
web_code(GOOD_CODE); poll()
check("8 죽은 링크의 코드를 채팅 세션에 넣지 않음", (db["relogin_state"], relogin.status()["state"]), ("failed", "waiting_code"))

# ══ 9. 결과를 DB 에 쓰다 통신이 끊김 (전: 「확인 중」에 영원히) ═══════
reset_all()
check("9 링크 준비", to_url_ready(), True)
web_code(GOOD_CODE); poll()
check("9 verifying", db["relogin_state"], "verifying")
api_down["patch"] = True
check("9 엔진은 완료", wait_for(lambda: relogin.status()["state"] == "done"), True)
check("9 DB 는 verifying 에 멈춤", db["relogin_state"], "verifying")
api_down["patch"] = False
poll(2)
check("9 다시 맞춤 → done", db["relogin_state"], "done")

reset_all()
web_start()
api_down["patch"] = True
n_before = len(pids())
poll()                            # starting 을 못 씀
check("9b starting 을 못 쓰면 로그인을 띄우지 않음", (relogin.status()["state"], len(pids()) - n_before, db["relogin_state"]), ("idle", 0, "requested"))
api_down["patch"] = False
poll()
check("9b 다음 폴링에 시작", wait_for(lambda: db["relogin_state"] == "url_ready"), True)
web_cancel(); poll()

reset_all()
web_start(); poll()               # starting 은 썼다
api_down["patch"] = True          # 링크(url_ready) 쓰기만 실패
check("9c 엔진은 링크를 잡음", wait_for(lambda: relogin.status()["state"] == "waiting_code"), True)
check("9c DB 는 starting 에 멈춤", db["relogin_state"], "starting")
api_down["patch"] = False
poll()
check("9c 링크를 다시 씀", (db["relogin_state"], bool(db["relogin_url"])), ("url_ready", True))

# 9d. 코드를 넣었는데 「verifying」 쓰기가 실패 (전 판정: 다음 폴링이 실패로 닫아, 성공한 로그인이 실패로 보임)
reset_all()
check("9d 링크 준비", to_url_ready(), True)
web_code(GOOD_CODE)
api_down["patch"] = True
poll()                            # 코드는 엔진에 들어갔고, DB 는 code_submitted 그대로
check("9d DB 는 code_submitted 에 남음", (db["relogin_state"], relogin.status()["state"] in ("verifying", "done")), ("code_submitted", True))
api_down["patch"] = False
poll(); wait_for(lambda: relogin.status()["state"] == "done", 8); poll(3)
check("9d 실패로 닫지 않고 완료", (db["relogin_state"], db["relogin_code"], "failed" in history), ("done", None, False))

# 9e. 지난번에 성공한 세션(엔진 done)이 남아 있을 때, 새 요청의 「starting」 쓰기 답이 끊김(서버는 받았다)
#     → 엔진을 띄운 적이 없으므로 실패로 닫는다. 지난 세션의 done 을 새 요청의 결과로 쓰면 안 된다.
reset_all()
check("9e 링크 준비", to_url_ready(), True)
web_code(GOOD_CODE); poll()
check("9e 지난번 완료", wait_for(lambda: db["relogin_state"] == "done"), True)
check("9e 엔진의 마지막 세션은 설정 화면 것 · done", (relogin.status()["state"], relogin.status()["mode"]), ("done", "settings"))
poll()
web_start()
real_fake_patch = rs.patch_relogin
rs.patch_relogin = lambda f: (fake_patch(f), False)[1] if f.get("relogin_state") == "starting" else fake_patch(f)
poll()                            # 서버는 starting 을 받았지만 데몬은 실패로 안다 → 엔진을 띄우지 않는다
rs.patch_relogin = real_fake_patch
check("9e DB 는 starting, 엔진은 지난 세션 그대로", (db["relogin_state"], relogin.status()["state"]), ("starting", "done"))
history.clear()
poll(3)
check("9e 「완료」가 아니라 실패로 닫음", (db["relogin_state"], "done" in history), ("failed", False))
web_start(); poll()
check("9e 다시 시도하면 새 링크", wait_for(lambda: db["relogin_state"] == "url_ready"), True)

# 9f. DB 가 끝난 상태(done/failed)인데 설정 화면 로그인이 아직 살아 있으면 끝낸다
reset_all()
check("9f 링크 준비", to_url_ready(), True)
p9f = pids()[-1]
db["relogin_state"] = "failed"
poll()
check("9f 엔진 정리 + 프로세스 끝남", (relogin.status()["state"], wait_for(lambda: not alive(p9f), 6)), ("idle", True))

# ══ 10. 조회 실패는 「취소」가 아니다 ════════════════════════════════
reset_all()
check("10 링크 준비", to_url_ready(), True)
api_down["get"] = True
poll(3)
check("10 조회가 실패해도 로그인은 그대로", relogin.status()["state"], "waiting_code")
api_down["get"] = False
web_code(GOOD_CODE); poll()
check("10 이어서 완료", wait_for(lambda: db["relogin_state"] == "done"), True)

# ══ 11. 코드를 안 넣고 시간이 지남 → 실패, 프로세스 정리 ════════════
reset_all()
relogin.SESSION_TTL_SEC = 1.5
check("11 링크 준비", to_url_ready(), True)
p11 = pids()[-1]
check("11 시간 초과 → 실패", wait_for(lambda: db["relogin_state"] == "failed", 8), True)
check("11 프로세스 끝남", wait_for(lambda: not alive(p11), 6), True)
relogin.SESSION_TTL_SEC = 600

# ══ 12. 엔진 단독: 취소한 세션의 스레드가 새 세션을 건드리지 않는다 ═══
reset_all()
ev_a, ev_b = [], []
relogin.start("general", on_event=ev_a.append)
wait_for(lambda: relogin.status()["state"] == "waiting_code")
pa = pids()[-1]
relogin.cancel()
relogin.start("general", on_event=ev_b.append)
check("12 새 세션 링크", wait_for(lambda: relogin.status()["state"] == "waiting_code" and len(ev_b) == 1), True)
pb = pids()[-1]
check("12 옛 프로세스만 끝남", (wait_for(lambda: not alive(pa), 6), alive(pb)), (True, True))
time.sleep(1.0)
check("12 옛 세션은 결과를 알리지 않음", [e["type"] for e in ev_a], ["url_ready"])
check("12 새 세션 상태 그대로", relogin.status()["state"], "waiting_code")
check("12 취소할 게 없으면 False", (relogin.cancel(settings_only=True)["cancelled"], relogin.cancel()["cancelled"]), (True, False))
relogin.start("general")          # 채팅 세션
wait_for(lambda: relogin.status()["state"] == "waiting_code")
check("12 settings_only 취소는 채팅 세션을 끝내지 않음", (relogin.cancel(settings_only=True)["cancelled"], relogin.status()["state"]), (False, "waiting_code"))

# ══ 13. 채팅 재로그인은 전과 같이 채팅으로 결과를 알린다 (회귀 확인) ══
reset_all()
relogin.start("branch:5")
wait_for(lambda: relogin.status()["state"] == "waiting_code")
check("13 채팅 링크 안내가 그 채팅으로", (len(chat), chat_to[-1:], "https://claude.com/" in chat[0]), (1, ["branch:5"], True))
check("13 코드 → 접수", relogin.submit_code(GOOD_CODE)["ok"], True)
check("13 성공을 그 채팅에 알림", wait_for(lambda: chat_results() != [], 8) and ("재로그인 완료" in chat[-1], chat_to[-1]), (True, "branch:5"))
reset_all()
relogin.start("branch:5")
wait_for(lambda: relogin.status()["state"] == "waiting_code")
relogin.submit_code(BAD_CODE)
check("13 실패도 그 채팅에 알림", wait_for(lambda: chat_results() != [], 8) and ("재로그인에 실패" in chat[-1], chat_to[-1]), (True, "branch:5"))
check("13 채팅 재로그인은 DB 를 건드리지 않음", (db["relogin_state"], history), (None, []))

# ══ 14. 취소되거나 새 요청으로 바뀐 옛 로그인이 늦게 보낸 링크·결과는 새 요청에 쓰이지 않는다 (2차 리뷰 1) ══
# 엔진은 상태를 쓴 뒤 lock 밖에서 알린다 — 그 사이 새 요청의 「starting」이 서버에 들어가면 옛 알림이 그 위에 쓰인다
reset_all()
captured = []
_orig_start = relogin.start


def _spy_start(project, config_dir=None, on_event=None):
    captured.append(on_event)
    return _orig_start(project, config_dir=config_dir, on_event=on_event)


relogin.start = _spy_start
check("14 첫 요청 링크 준비", to_url_ready(), True)
old_ev, old_url = captured[-1], db["relogin_url"]
web_cancel(); web_start(); poll()          # 데몬이 취소를 보기 전에 다시 시작 → 새 요청
old_ev({"type": "done"})
old_ev({"type": "url_ready", "url": "https://dead.example/old"})
old_ev({"type": "failed"})
check("14 옛 로그인의 늦은 완료·실패·링크는 새 요청에 안 쓰임",
      ("done" in history, "failed" in history, db["relogin_url"] == "https://dead.example/old"), (False, False, False))
check("14 새 요청은 자기 링크를 받음", wait_for(lambda: db["relogin_state"] == "url_ready") and db["relogin_url"] not in (None, old_url), True)
web_code(GOOD_CODE); poll()
check("14 새 요청은 자기 결과를 씀", wait_for(lambda: db["relogin_state"] == "done"), True)
# 취소(데몬이 봄) 뒤 아직 데몬이 못 본 새 요청(requested) 위에도 안 쓰인다
reset_all()
check("14b 링크 준비", to_url_ready(), True)
old_ev = captured[-1]
web_cancel(); poll(); web_start()
old_ev({"type": "done"})
check("14b 취소된 로그인의 늦은 완료는 새 요청(requested)에 안 쓰임", (db["relogin_state"], history.count("done")), ("requested", 0))
relogin.start = _orig_start

# ══ 15. 「starting」을 못 쓰면 살아 있는 채팅 재로그인을 끊지 않는다 (2차 리뷰 2) ══
# 먼저 끊고 새 로그인을 못 띄우면 둘 다 잃는다 — 그 채팅에 코드를 붙여도 「만료」만 나온다
reset_all()
relogin.start("branch:7")
wait_for(lambda: relogin.status()["state"] == "waiting_code")
chat_pid = pids()[-1]
web_start(); api_down["patch"] = True; poll(2)
check("15 starting 을 못 쓰면 채팅 재로그인은 그대로", (relogin.status()["mode"], relogin.status()["state"], alive(chat_pid)), ("chat", "waiting_code", True))
check("15 그 채팅에 멈췄다는 안내도 없음", [c for c in chat if "멈췄어요" in c], [])
api_down["patch"] = False; poll()
check("15 통신이 돌아오면 설정 화면 로그인으로 바뀜", wait_for(lambda: db["relogin_state"] == "url_ready"), True)
check("15 그때 그 채팅에 한 줄", wait_for(lambda: [c for c in chat if "멈췄어요" in c] != [], 3) and chat_to[-1], "branch:7")
check("15 채팅 쪽 프로세스는 끝남", wait_for(lambda: not alive(chat_pid), 6), True)

# ══ 16. 흐름이 쥔 값의 None(기본 폴더 · 기대 계정 없음)은 세션 칸으로 되돌아가지 않는다 (2차 리뷰 3) ══
reset_all()
s16 = relogin.ReloginSession()
s16._expected_email, s16._config_dir = "other@example.com", "/tmp/pv-other-seat"
check("16 흐름의 「기대 계정 없음」 → 예전 안내문", "본인 Claude 계정으로 로그인해 주세요" in s16._url_message("https://x", None), True)
check("16 인자를 안 주면 세션 칸의 계정", "**other@example.com**" in s16._url_message("https://x"), True)
import subprocess  # noqa: E402
seen_dirs = []
_orig_run = subprocess.run


class _Out:
    stdout, stderr = "logged in", ""


subprocess.run = lambda *a, **k: (seen_dirs.append(k.get("env", {}).get("CLAUDE_CONFIG_DIR")), _Out())[1]
try:
    s16._verify_status(None); s16._verify_status()
finally:
    subprocess.run = _orig_run
check("16 흐름의 「기본 폴더」는 세션 칸 폴더로 바뀌지 않음", seen_dirs, [os.environ.get("CLAUDE_CONFIG_DIR"), "/tmp/pv-other-seat"])

# ══ 17. 흐름이 예외로 끝나도 자기 요청에 실패를 알린다 — 그 사이 바뀐 세션 칸으로 알리지 않는다 (2차 리뷰 4) ══
reset_all()
ev17 = []


def _boom(proc, flow):
    with relogin._session.lock:      # 그 사이 세션 칸이 남의 값으로 바뀐 척(세대는 그대로)
        relogin._session._on_event, relogin._session.project = None, "branch:9"
    raise RuntimeError("boom (시험용 예외 — 로그에 traceback 이 찍히는 것이 정상)")


relogin._session._capture_and_verify = _boom
relogin.start("general", on_event=ev17.append)
check("17 예외로 끝난 흐름은 자기 요청에 실패를 알림", wait_for(lambda: ev17 != []) and [e["type"] for e in ev17], ["failed"])
time.sleep(0.3)
check("17 남의 채팅에는 알리지 않음", chat_results(), [])
del relogin._session._capture_and_verify
check("17 프로세스 안 남음", wait_for(lambda: not any(alive(p) for p in pids()), 6), True)

reset_all()
left = [p for p in pids() if alive(p)]
check("끝: 남은 가짜 CLI 프로세스 없음", left, [])
shutil.rmtree(fake_dir, ignore_errors=True)

print("ALL OK" if not fails else f"FAILED: {fails}")
sys.exit(1 if fails else 0)
