#!/usr/bin/env python3
"""세션 기록 파일을 잃었을 때(`No conversation found`)의 인계 메모 시험 (2026-12-04).
 - 최근 대화 발췌를 메모로 남긴다(전에는 이 길만 저장 없이 리셋했다)
 - 서버에 있던 메모는 버리지 않고 뒤에 붙인다 · 길이는 묶인다
 - 남길 대화가 없거나 기존 메모를 못 읽으면 아무것도 쓰지 않는다(있던 메모를 지우지 않는다)
 - _run_claude 의 세션 못 찾음 길이 리셋 전에 저장을 부르고, 본 세션 키일 때만 부른다
실행: python3 scripts/test_lost_session_memo.py
"""
import ast
import sys
from pathlib import Path

import queue  # noqa: F401,E402  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

from daemon import sessions as ss  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


HEAD = ss.LOST_SESSION_HEAD
OLDER = "## 그 전에 저장돼 있던 인계 메모"
CONV = "[유저] 광고는 보류하자\n[클로드] 네, 광고 보류로 적어 두겠습니다."
PREV = "1. 진행 중: 영어판 문구 손질\n2. 결정: 가격은 그대로\n\n## 원본 기록\n이전 세션 대화 파일: `/x/abc.jsonl`"
NOW = "2026-12-04 05:30"

# ── compose: 앞 메모가 없으면 발췌만
m = ss.compose_lost_session_memo(CONV, "", 20, 3000, NOW)
check("앞 메모 없음 — 머리말로 시작 · 저장 시각 포함", m.startswith(f"{HEAD} (저장 {NOW})"), m[:80])
check("앞 메모 없음 — 발췌가 들어 있고 그 전 메모 절은 없다", CONV in m and OLDER not in m)
check("앞 메모 없음 — 발췌 제목에 건수 · 글자 수", "## 최근 대화 20건 (발췌 — 메시지당 앞 3,000자까지" in m)
check("앞 메모가 None 이어도 같다", ss.compose_lost_session_memo(CONV, None, 20, 3000, NOW) == m)
check("앞 메모가 너무 짧으면(20자 미만) 붙이지 않는다", ss.compose_lost_session_memo(CONV, "  짧다 \n", 20, 3000, NOW) == m)

# ── compose: 앞 메모가 있으면 발췌 뒤에 그대로 붙는다
m2 = ss.compose_lost_session_memo(CONV, PREV, 20, 3000, NOW)
check("앞 메모 있음 — 발췌가 먼저, 그 전 메모가 뒤", m2.index(CONV) < m2.index(OLDER) < m2.index(PREV))
check("앞 메모 있음 — 앞부분은 앞 메모 없는 판과 같다", m2.startswith(m))
check("앞 메모 있음 — 원문 그대로 끝에", m2.endswith(PREV))
check("앞 메모 있음 — 낡았을 수 있음 · 어긋나면 최근 대화가 맞음을 적는다", "낡았을 수 있습니다" in m2 and "최근 대화가 맞고" in m2)

# ── compose: 긴 앞 메모는 자르고 표시한다
cap = ss.LOST_SESSION_OLDER_MAX
long_prev = "가" * (cap + 5000)
m3 = ss.compose_lost_session_memo(CONV, long_prev, 20, 3000, NOW)
check("긴 앞 메모 — 상한까지만", ("가" * cap) in m3 and ("가" * (cap + 1)) not in m3)
check("긴 앞 메모 — 잘림 표시(원문 길이 포함)", m3.endswith(f"…[잘림: 그 전 메모 {cap + 5000:,}자 중 앞 {cap:,}자만 표시]"), m3[-80:])
check("상한 딱 맞는 앞 메모는 자르지 않는다", "잘림: 그 전 메모" not in ss.compose_lost_session_memo(CONV, "나" * cap, 20, 3000, NOW))

# ── compose: 세션을 거듭 잃어도 가장 오래된 요약 층이 남고, 발췌는 가장 최근 것 하나만 남는다
memo = PREV
big_conv = "[유저] " + "다" * 30000   # 발췌 하나가 상한에 가까운 크기 — 통째로 겹치면 요약 층이 밀려 잘린다
for i in range(4):
    memo = ss.compose_lost_session_memo(big_conv + f"<{i}>", memo, 20, 3000, NOW)
check("거듭 잃어도 — 처음의 요약 층이 그대로 끝에", memo.endswith(PREV), memo[-60:])
check("거듭 잃어도 — 발췌는 가장 최근 것만", "<3>" in memo and not any(f"<{i}>" in memo for i in range(3)))
check("거듭 잃어도 — 그 전 메모 절은 하나", memo.count(OLDER) == 1, str(memo.count(OLDER)))
once = ss.compose_lost_session_memo(big_conv + "<3>", PREV, 20, 3000, NOW)
check("거듭 잃은 메모 = 한 번 잃은 메모(길이가 자라지 않는다)", memo == once, f"{len(memo)} vs {len(once)}")

# 앞 메모가 발췌뿐인 분실 메모였으면 물려받을 층이 없다
only = ss.compose_lost_session_memo(CONV, "", 20, 3000, NOW)
again = ss.compose_lost_session_memo("[유저] 새 발췌", only, 20, 3000, NOW)
check("발췌뿐이던 분실 메모 뒤 — 새 발췌만(옛 발췌는 버린다)", OLDER not in again and CONV not in again and "새 발췌" in again)

# 잘린 층은 물려받을 때 다시 자르지 않는다(잘림 표시가 한 번, 숫자 그대로)
cut1 = ss.compose_lost_session_memo(CONV, long_prev, 20, 3000, NOW)
cut2 = ss.compose_lost_session_memo("[유저] 다음", cut1, 20, 3000, NOW)
mark_line = f"…[잘림: 그 전 메모 {cap + 5000:,}자 중 앞 {cap:,}자만 표시]"
check("잘린 층을 물려받아도 잘림 표시는 그대로 한 번", cut2.endswith(mark_line) and cut2.count("잘림: 그 전 메모") == 1, cut2[-90:])

# 발췌 안에 표지 줄과 같은 글이 있어도(이 코드를 다루는 대화) 층이 제자리에서 갈린다
tricky = f"[유저] 메모 형식 보여줘\n[클로드] 이렇게 됩니다:\n\n{OLDER}\n가짜 층 — 발췌 안의 글"
t1 = ss.compose_lost_session_memo(tricky, PREV, 20, 3000, NOW)
check("표지 인용 — 진짜 표지는 하나만 남는다", t1.count(OLDER) == 1 and "## (인용) 그 전에 저장돼 있던 인계 메모" in t1)
t2 = ss.compose_lost_session_memo("[유저] 다음 발췌", t1, 20, 3000, NOW)
check("표지 인용 — 다시 잃어도 요약 층만 물려받는다", t2.endswith(PREV) and "가짜 층" not in t2, t2[-120:])

# ── save_lost_session_memo: 바깥 의존을 가짜로
state = {"conv": CONV, "get": {"summary": PREV}, "fetch_args": None, "gets": [], "saved": []}


def fake_conv(project, limit=10, max_chars=500, none_on_error=False):
    state["fetch_args"] = (project, limit, max_chars)
    state["none_on_error"] = none_on_error
    return state["conv"]


def fake_api(api_key, method, path, body=None, timeout=30):
    state["gets"].append((method, path))
    return state["get"]


ss._fetch_recent_conversation = fake_conv
ss.api_request = fake_api
state["save_ok"] = True


def fake_save(project, summary):
    if state["save_ok"]:
        state["saved"].append((project, summary))
    return state["save_ok"]


ss._save_session_summary = fake_save


class _Log:
    def __getattr__(self, name):
        return lambda *a, **k: None


ss.logger = _Log()
ss.config["api_key"] = "k"
ss.config.pop("session_recent_turns", None)
ss.config.pop("session_recent_max_chars", None)


def run(project="branch:1480"):
    state["gets"].clear()
    state["saved"].clear()
    return ss.save_lost_session_memo(project)


ok = run()
check("저장 — True · 한 번 쓴다", ok is True and len(state["saved"]) == 1, str(state["saved"])[:120])
check("저장 — 발췌는 인계 메모와 같은 크기(20건 · 3,000자)", state["fetch_args"] == ("branch:1480", 20, 3000), str(state["fetch_args"]))
check("저장 — 기존 메모를 브랜치 키로 읽는다(주소 인코딩)",
      state["gets"] == [("GET", "/api/bot/session-summary?project=branch%3A1480")], str(state["gets"]))
if state["saved"]:
    proj, memo = state["saved"][0]
    check("저장 — 같은 프로젝트 키로", proj == "branch:1480")
    check("저장 — 발췌 + 그 전 메모", memo.startswith(HEAD) and CONV in memo and memo.endswith(PREV))

state["get"] = {"summary": None}
ok = run("saju")
check("기존 메모 없음 — 발췌만 저장", ok is True and len(state["saved"]) == 1 and OLDER not in state["saved"][0][1])

state["get"] = None  # 서버 읽기 실패
ok = run()
check("기존 메모를 못 읽으면 쓰지 않는다(있던 메모 보존)", ok is False and not state["saved"])

state["get"] = {"summary": PREV}
state["conv"] = ""
ok = run()
check("남길 대화가 없으면 쓰지 않고 서버도 읽지 않는다", ok is False and not state["saved"] and not state["gets"])

state["conv"] = CONV
ss.config["api_key"] = ""
ok = run()
check("api_key 없으면 아무것도 하지 않는다", ok is False and not state["saved"] and not state["gets"])
ss.config["api_key"] = "k"

ss.config["session_recent_turns"] = 8
ss.config["session_recent_max_chars"] = 1200
run()
check("config 의 발췌 크기를 따른다", state["fetch_args"] == ("branch:1480", 8, 1200) and "## 최근 대화 8건 (발췌 — 메시지당 앞 1,200자까지" in state["saved"][0][1])

state["save_ok"] = False
ok = run()
check("서버 저장이 실패하면 False(저장됐다고 하지 않는다)", ok is False and not state["saved"])
state["save_ok"] = True
ss.config.pop("session_recent_turns", None)
ss.config.pop("session_recent_max_chars", None)

# ── 요약 없이 리셋하는 또 하나의 길: 자동 리셋의 「메시지 적은 세션」(2026-12-05)
SHEAD = ss.STALE_RESET_HEAD
intro = ss.stale_reset_intro(2, "context 357k>=250k", "/x/sid.jsonl")
check("스테일 안내 — 메시지 수 · 사유 · 대화 파일", "메시지가 2건뿐" in intro and "context 357k>=250k" in intro and "`/x/sid.jsonl`" in intro)
check("스테일 안내 — 대화 파일을 모르면 그 줄이 없다", "방금 리셋된 세션의 대화 파일" not in ss.stale_reset_intro(1, "lifetime 49.0h>=48h")
      and "방금 리셋된 세션의 대화 파일: `/x/sid.jsonl`" in intro)
sm = ss.compose_lost_session_memo(CONV, PREV, 20, 3000, NOW, head=SHEAD, intro=intro, older_note=ss.STALE_RESET_OLDER_NOTE)
check("스테일 메모 — 제 머리말로 시작하고 분실 머리말 · 분실 안내는 없다",
      sm.startswith(f"{SHEAD} (저장 {NOW})\n{intro}\n\n## 최근 대화 20건") and HEAD not in sm and "기록 파일을 찾지 못해" not in sm, sm[:160])
check("스테일 메모 — 발췌 뒤에 그 전 메모(낡았을 수 있음 안내 포함)", sm.index(CONV) < sm.index(OLDER) and sm.endswith(PREV)
      and ss.STALE_RESET_OLDER_NOTE.strip() in sm and ss.LOST_SESSION_OLDER_NOTE.strip() not in sm)
# 두 길이 번갈아 와도 층은 하나 — 가장 오래된 요약 층만 물려받는다
mix1 = ss.compose_lost_session_memo("[유저] 분실 뒤 발췌", sm, 20, 3000, NOW)
check("스테일 → 분실: 요약 층만 물려받는다", mix1.startswith(HEAD) and mix1.endswith(PREV) and mix1.count(OLDER) == 1
      and CONV not in mix1 and SHEAD not in mix1 and ss.STALE_RESET_OLDER_NOTE.strip() not in mix1, mix1[-200:])
mix2 = ss.compose_lost_session_memo("[유저] 스테일 뒤 발췌", mix1, 20, 3000, NOW, head=SHEAD, intro=intro, older_note=ss.STALE_RESET_OLDER_NOTE)
check("분실 → 스테일: 요약 층만 물려받는다", mix2.startswith(SHEAD) and mix2.endswith(PREV) and mix2.count(OLDER) == 1
      and "분실 뒤 발췌" not in mix2 and ss.LOST_SESSION_OLDER_NOTE.strip() not in mix2, mix2[-200:])
chain = PREV
for i in range(4):
    chain = ss.compose_lost_session_memo(f"[유저] 회차<{i}>", chain, 20, 3000, NOW, head=SHEAD, intro=intro, older_note=ss.STALE_RESET_OLDER_NOTE)
check("스테일 리셋이 이어져도 길이가 자라지 않는다", chain.endswith(PREV) and chain.count(OLDER) == 1 and "<3>" in chain and "<2>" not in chain)

mp = ss.main_session_project
check("본 세션 키만 담당으로 본다", mp("coo:default") == "coo" and mp("branch:1253:default") == "branch:1253")
check("팀원 · 칸반 · 데모 · 세션 매니저 · 이상한 키는 None",
      [mp(k) for k in ("coo:u7:main", "coo:u7:branch-12", "kanban:55:default", "demo_ab:default", "session-manager:default", ":default", "branch:x:default", "coo")] == [None] * 8,
      [mp(k) for k in ("coo:u7:main", "coo:u7:branch-12", "kanban:55:default", "demo_ab:default", "session-manager:default", ":default", "branch:x:default", "coo")])

ss._session_transcript_path = lambda sid, config_dir=None: f"{config_dir or '/home'}/projects/p/{sid}.jsonl"


def run_stale(key="branch:1480:default", sid="sid9", n=2, reason="context 300k>=250k", seat=None):
    state["gets"].clear()
    state["saved"].clear()
    return ss.save_stale_reset_memo(key, sid, n, reason, seat_dir=seat)


state.update(conv=CONV, get={"summary": PREV})
res = run_stale(seat="/seats/a")
check("스테일 저장 — saved · 브랜치 키로 한 번", res == "saved" and len(state["saved"]) == 1 and state["saved"][0][0] == "branch:1480", (res, state["saved"]))
check("스테일 저장 — 발췌는 인계 메모와 같은 크기", state["fetch_args"] == ("branch:1480", 20, 3000), str(state["fetch_args"]))
if state["saved"]:
    memo = state["saved"][0][1]
    check("스테일 저장 — 머리말 · 사유 · 자리 폴더의 대화 파일 · 그 전 메모", memo.startswith(SHEAD) and "context 300k>=250k" in memo
          and "`/seats/a/projects/p/sid9.jsonl`" in memo and CONV in memo and memo.endswith(PREV), memo[:300])
for bad in ("coo:u7:main", "kanban:55:default", "demo_ab:default", "session-manager:default"):
    res = run_stale(key=bad)
    check(f"스테일 저장 — 메모를 읽지 않는 키({bad})는 서버에 닿지 않는다", res == "skip" and not state["saved"] and not state["gets"])
state["get"] = None
check("스테일 저장 — 기존 메모를 못 읽으면 failed(있던 메모 보존)", run_stale() == "failed" and not state["saved"])
state["get"] = {"summary": PREV}
state["save_ok"] = False
check("스테일 저장 — 서버 저장 실패는 failed", run_stale() == "failed" and not state["saved"])
state["save_ok"] = True
state["conv"] = ""
check("스테일 저장 — 남길 대화가 없으면 empty", run_stale() == "empty" and not state["saved"] and not state["gets"])
state["conv"] = None   # 조회 실패(서버 무응답)
check("스테일 저장 — 최근 대화를 못 읽으면 failed(대화 없음으로 보지 않는다)", run_stale() == "failed" and not state["saved"] and not state["gets"]
      and state["none_on_error"] is True)
check("분실 저장 — 최근 대화를 못 읽으면 False", run() is False and not state["saved"])
state["conv"] = CONV
res = run_stale(sid="")
check("스테일 저장 — 세션 id 를 몰라도 저장한다(대화 파일 줄만 없다)", res == "saved" and "방금 리셋된 세션의 대화 파일" not in state["saved"][0][1])

# ── _fetch_recent_conversation: none_on_error 일 때만 「못 읽음」(None)과 「대화 없음」("")을 가른다
from daemon import supabase as sb  # noqa: E402

_sb_keep = (sb.api_request, sb.config.get("api_key"))
sb.config["api_key"] = "k"
try:
    for label, resp, want_default, want_strict in (
            ("서버 무응답", None, "", None), ("messages 없는 응답", {"error": "x"}, "", None),
            ("빈 대화", {"messages": []}, "", ""), ("목록 아닌 응답", ["x"], "", None)):
        sb.api_request = lambda *a, _r=resp, **k: _r
        check(f"최근 대화 조회 — {label}: 기본은 \"\"", sb._fetch_recent_conversation("p") == want_default)
        check(f"최근 대화 조회 — {label}: none_on_error", sb._fetch_recent_conversation("p", none_on_error=True) == want_strict,
              repr(sb._fetch_recent_conversation("p", none_on_error=True)))
    sb.config["api_key"] = ""
    check("최근 대화 조회 — api_key 없음: 기본 \"\" · none_on_error None",
          sb._fetch_recent_conversation("p") == "" and sb._fetch_recent_conversation("p", none_on_error=True) is None)
finally:
    sb.api_request = _sb_keep[0]
    if _sb_keep[1] is None:
        sb.config.pop("api_key", None)
    else:
        sb.config["api_key"] = _sb_keep[1]

# ── _run_claude 의 세션 못 찾음 길(소스 검사): 저장 → 리셋 순서, 본 세션 키일 때만, 저장 실패가 재시도를 막지 않는다
src = (ROOT / "daemon" / "claude_runner.py").read_text(encoding="utf-8")
tree = ast.parse(src)
run_fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_run_claude")
blocks = [n for n in ast.walk(run_fn) if isinstance(n, ast.If) and "no conversation found" in ast.unparse(n.test)]
check("세션 못 찾음 길은 한 곳", len(blocks) == 1, str(len(blocks)))
if blocks:
    body = blocks[0].body

    def pos(name):
        for idx, stmt in enumerate(body):
            if any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name for n in ast.walk(stmt)):
                return idx
        return -1

    check("저장이 리셋보다 먼저", 0 <= pos("save_lost_session_memo") < pos("reset_session"),
          f"save={pos('save_lost_session_memo')} reset={pos('reset_session')}")
    check("리셋 뒤 다시 돈다", pos("reset_session") < pos("run_claude"))
    stmt = body[pos("save_lost_session_memo")]
    cond = ast.unparse(stmt.test) if isinstance(stmt, ast.If) else ""
    check("메모를 읽는 세션만 저장(팀 세션 키 · 칸반 · 데모 제외)",
          all(part in cond for part in ("session_key_override is None", "not is_kanban", "not is_demo")) and " or " not in cond, cond)
    tries = [n for n in ast.walk(stmt) if isinstance(n, ast.Try)]
    check("저장 예외는 삼킨다(재시도를 막지 않는다)",
          len(tries) == 1 and any(isinstance(h.type, ast.Name) and h.type.id == "Exception" for h in tries[0].handlers))
imported = [a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "daemon.sessions" for a in n.names]
check("claude_runner 가 daemon.sessions 에서 save_lost_session_memo 를 가져온다", "save_lost_session_memo" in imported)

print(f"\n{'OK' if not fails else 'FAILED'} — 실패 {fails}")
sys.exit(1 if fails else 0)
