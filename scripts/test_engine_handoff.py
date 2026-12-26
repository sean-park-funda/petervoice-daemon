#!/usr/bin/env python3
"""엔진 전환 인계 시험 (2026-12-15) — 담당의 엔진(claude · codex · gemini)을 바꿔도, 되돌려도 직전 대화가 이어진다.
 - 엔진이 바뀐 첫 턴: 세션이 남은 엔진은 이어받고 떠나 있던 구간의 대화를 붙인다 / 세션이 없으면 인계 메모를 새로 저장하고 새 세션
 - 떠나는 엔진의 세션은 지우지 않는다 · 엔진이 돌지 못한 턴은 적지 않는다(다음 턴이 다시 준비)
 - 떠나는 claude 세션에 턴이 많으면 AI 요약(리셋 문구 없이 · 폴백 없이), 아니면 발췌
 - 코덱스 · 제미나이 브랜치 새 세션도 인계 메모를 받는다 · 코덱스 좌석 변경 · 세션 오류도 리셋 전에 발췌 메모
실행: python3 scripts/test_engine_handoff.py
"""
import json
import subprocess as _sp
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import queue  # noqa: F401,E402  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

import daemon.globals as g  # noqa: E402
from daemon import sessions as ss  # noqa: E402
from daemon import engine_handoff as eh  # noqa: E402

fails = 0


def _utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


# ── 시각 읽기
check("서버 시각 — 소수 6자리", abs(eh.server_epoch("2026-12-15T01:00:00.123456+00:00") - 1797296400.123456) < 1e-3)
check("서버 시각 — 소수 5자리(끝 0 이 떨어진 꼴)도 읽는다", abs(eh.server_epoch("2026-12-15T01:00:00.12345+00:00") - 1797296400.12345) < 1e-3)
check("서버 시각 — 소수 없음 · Z", eh.server_epoch("2026-12-15T01:00:00Z") == 1797296400.0)
check("서버 시각 — 시간대가 없으면 UTC", eh.server_epoch("2026-12-15T01:00:00") == 1797296400.0)
check("서버 시각 — 시간대 `+00` 꼴 · 공백 구분도 읽는다", eh.server_epoch("2026-12-15 01:00:00.5+00") == 1797296400.5)
check("서버 시각 — 빈 값 · 이상한 값은 None", eh.server_epoch(None) is None and eh.server_epoch("어제") is None)
_now_iso = datetime.now().isoformat()
check("세션 last_used(이 기기 시각) → 지금과 1초 안", abs(eh.local_epoch(_now_iso) - time.time()) < 1.5)
check("메시지 시각 — created_at 이 없으면 None", eh.msg_epoch({}) is None and eh.msg_epoch({"created_at": "2026-12-15T01:00:00Z"}) == 1797296400.0)

T0 = 1797296400.0   # 2026-12-15T01:00:00Z


def row(offset, kind, text):
    return {"type": kind, "text": text,
            "created_at": _utc(T0 + offset).strftime("%Y-%m-%dT%H:%M:%S") + ".5+00:00"}


# ── 구간 고르기
rows = [row(-100, "user", "옛 질문"), row(-90, "bot", "옛 답"),
        row(10, "user", "코덱스에게 물음"), row(20, "bot", "🔧 Bash: ls"), row(30, "bot", "코덱스의 답"),
        row(40, "user", "[heartbeat] 확인해"), row(50, "bot", "할 일 없음\n(점검 3건)"),
        row(60, "user", "[relay from:coo] 전달"), row(70, "bot", "릴레이 답"),
        row(200, "user", "이번 메시지")]
gp = eh.select_gap(rows, T0, T0 + 200, 150)
texts = [r["text"] for r in gp["rows"]]
check("구간 — since 이전 · until 이후 · 도구 줄은 빠진다", texts == ["코덱스에게 물음", "코덱스의 답", "[relay from:coo] 전달", "릴레이 답"], str(texts))
check("구간 — 「할 일 없음」 하트비트는 질문째 빼고 센다", gp["quiet"] == 1)
check("구간 — 구간보다 앞선 메시지가 있으면 끝까지 받은 것", gp["complete"] is True)
check("구간 — 유저 · 답 구분", [r["type"] for r in gp["rows"]] == ["user", "bot", "user", "bot"])
inside = [row(10 + i, "user" if i % 2 == 0 else "bot", f"m{i}") for i in range(6)]
check("구간 — 조회 한도만큼 받았는데 전부 구간 안이면 덜 받은 것", eh.select_gap(inside, T0, None, 6)["complete"] is False)
check("구간 — 한도보다 적게 받았으면 끝까지 받은 것", eh.select_gap(inside, T0, None, 150)["complete"] is True)
lead = [row(1, "bot", "내 마지막 답 1"), row(2, "bot", "내 마지막 답 2"), row(10, "user", "다른 엔진에게"), row(20, "bot", "다른 엔진의 답")]
check("구간 — last_used 기준이면 맨 앞의 답(자기 것)을 뗀다",
      [r["text"] for r in eh.select_gap(lead, T0, None, 150, drop_leading_bot=True)["rows"]] == ["다른 엔진에게", "다른 엔진의 답"])
check("구간 — 떠난 시각 기준이면 떼지 않는다", len(eh.select_gap(lead, T0, None, 150)["rows"]) == 4)
check("구간 — 답 없는 하트비트 질문은 남는다",
      [r["text"] for r in eh.select_gap([row(5, "user", "[heartbeat] 확인해")], T0, None, 150)["rows"]] == ["[heartbeat] 확인해"])
_hum = eh.select_gap([row(5, "user", "뭐 있어?"), row(6, "bot", "할 일 없음 확인했습니다")], T0, None, 150)
check("구간 — 사람에게 한 답은 「할 일 없음」으로 시작해도 남긴다", [r["text"] for r in _hum["rows"]] == ["뭐 있어?", "할 일 없음 확인했습니다"] and _hum["quiet"] == 0)

# ── 구간 안내 글
blk = eh.format_gap_block("codex", "claude", "branch:7", [{"type": "user", "text": "질문"}, {"type": "bot", "text": "가" * 50}], 2, 20, T0)
check("안내 — 데몬이 넣은 글임을 밝히고 끝 표지 뒤에 빈 줄", blk.startswith(eh.BLOCK_OPEN) and blk.endswith(eh.BLOCK_CLOSE + "\n\n"))
check("안내 — 어느 엔진에서 어느 엔진으로", "다른 엔진(codex)" in blk and "이 엔진(claude)" in blk)
check("안내 — 유저 · 다른 엔진의 답 표시", "[유저] 질문" in blk and "[다른 엔진의 답변] " + "가" * 20 in blk)
check("안내 — 긴 메시지는 자르고 원문 길이를 적는다", "…[잘림: 원문 50자 중 앞 20자만 표시]" in blk and "가" * 21 not in blk)
check("안내 — 뺀 하트비트 수 · 조회 방법(담당 키)", "하트비트 2건은 뺐습니다" in blk and "project=branch:7&limit=200" in blk)
check("안내 — 다 실었으면 「더 있다」는 말이 없다", "대화가 더 있지만" not in blk)
check("안내 — 일부만 실었으면 그렇게 적는다", "대화가 더 있지만" in eh.format_gap_block("codex", "claude", "p", [{"type": "user", "text": "q"}], 0, 20, T0, partial=True))
check("안내 — 뺀 하트비트가 없으면 그 말이 없다", "하트비트" not in eh.format_gap_block("codex", "claude", "p", [{"type": "user", "text": "q"}], 0, 20, T0))
unread = eh.format_gap_unreadable("codex", "claude", "p")
check("안내 — 대화를 못 읽었을 때도 사실과 조회 방법을 준다", unread.startswith(eh.BLOCK_OPEN) and "불러오지 못했습니다" in unread and "project=p" in unread)

# ── prepare / commit — 바깥 의존을 가짜로
_tmp = Path(tempfile.mkdtemp())
eh.STATE_PATH = _tmp / "engine_state.json"
calls = {"summary": [], "excerpt": [], "notify": [], "reset": []}
fake = {"rows": [], "summary_ok": True, "excerpt": "saved"}


def _fake_summary(project, retro=None, out=None, account_name=None, switch_to=None):
    calls["summary"].append({"project": project, "retro": retro, "switch_to": switch_to})
    if fake["summary_ok"]:
        out["kind"] = "summary"
        return True
    return False


_orig = {k: getattr(ss, k) for k in ("save_session_context", "save_engine_switch_memo", "_session_transcript_path", "save_sessions",
                                     "_save_codex_sessions", "_save_gemini_sessions")}
ss.save_session_context = _fake_summary
ss.save_engine_switch_memo = lambda project, prev, engine, transcript="": (calls["excerpt"].append((project, prev, engine, transcript)) or fake["excerpt"])
ss._session_transcript_path = lambda sid, config_dir=None: f"/t/{sid}.jsonl"
ss.save_sessions = lambda: None
ss._save_codex_sessions = lambda: None
ss._save_gemini_sessions = lambda: None
eh._fetch_rows = lambda project, limit: fake["rows"]


def fresh_world():
    for v in calls.values():
        v.clear()
    eh._state = None
    eh._pending.clear()
    if eh.STATE_PATH.exists():
        eh.STATE_PATH.unlink()
    g.sessions = {}
    ss._codex_sessions.clear()
    ss._gemini_sessions.clear()
    fake.update(rows=[], summary_ok=True, excerpt="saved")


def iso(ts):
    return datetime.fromtimestamp(ts).isoformat()


def set_claude(project, ts, count=3, sid="c-1"):
    g.sessions[f"{project}:default"] = {"session_id": sid, "last_used": iso(ts), "message_count": count}


def set_codex(project, ts, count=3, sid="x-1"):
    ss._codex_sessions[project] = {"session_id": sid, "last_used": iso(ts), "message_count": count}


def set_gemini(project, ts, sid="g-1"):
    ss._gemini_sessions[project] = {"session_id": sid, "last_used": iso(ts), "message_count": 1}


def stored():
    return json.loads(eh.STATE_PATH.read_text(encoding="utf-8")) if eh.STATE_PATH.exists() else {}


P = "branch:77"
now = float(int(time.time()))   # 정수 초 — 시험이 만드는 created_at 문자열과 float 이 정확히 같게


def just_talked(ts):
    """ts 에 답이 나간 평범한 대화 — 기록이 없는 담당에서 「그 세션이 마지막 답을 냈다」를 가릴 때 쓰인다."""
    return [{"type": "user", "text": "앞 엔진에게", "created_at": _utc(ts - 10).isoformat() + "+00:00"},
            {"type": "bot", "text": "앞 엔진의 답", "created_at": _utc(ts + 2).isoformat() + "+00:00"},
            {"type": "user", "text": "이번 메시지", "created_at": _utc(now).isoformat() + "+00:00"}]

# 1) 처음 보는 담당 — 전환 아님
fresh_world()
pl = eh.prepare(P, "claude", now)
check("처음 — 전환 아님 · 붙일 글 없음", pl["mode"] == "none" and pl["block"] == "" and pl["state"] == {"engine": "claude", "away": {}})
check("처음 — 세션을 남기지 않은 턴은 적지 않는다", eh.commit(pl, now) is False and stored() == {})
set_claude(P, time.time())
check("처음 — 세션을 남긴 턴은 적는다", eh.commit(pl, now) is True and stored()[P]["engine"] == "claude" and stored()[P]["away"] == {})
_m = eh.STATE_PATH.stat().st_mtime_ns
pl = eh.prepare(P, "claude", now)
set_claude(P, time.time())
check("같은 엔진 — 바뀐 것이 없으면 파일을 다시 쓰지 않는다", pl["mode"] == "none" and eh.commit(pl, now) is True and eh.STATE_PATH.stat().st_mtime_ns == _m)
check("같은 엔진 — 요약 · 발췌 · 조회를 부르지 않는다", not calls["summary"] and not calls["excerpt"])

# 2) claude → codex, 코덱스 세션 없음, 클로드 세션에 턴이 많다 → AI 요약
set_claude(P, now - 60, count=12)
t1 = now - 5
pl = eh.prepare(P, "codex", t1, notify=lambda t: calls["notify"].append(t))
check("claude→codex 새 세션 — fresh · 붙일 글 없음", pl["mode"] == "fresh" and pl["block"] == "" and pl["prev"] == "claude")
check("claude→codex — 클로드 세션에게 요약을 시킨다(회고 없이 · 전환 표시)",
      calls["summary"] == [{"project": P, "retro": False, "switch_to": ("claude", "codex")}], str(calls["summary"]))
check("claude→codex — 요약이 됐으면 발췌를 또 쓰지 않는다", calls["excerpt"] == [])
check("claude→codex — 요약 중임을 채팅에 알린다", len(calls["notify"]) == 1 and "claude" in calls["notify"][0] and "codex" in calls["notify"][0])
check("claude→codex — 떠나는 클로드 세션은 지우지 않는다", g.sessions[f"{P}:default"]["session_id"] == "c-1")
check("claude→codex — 턴이 끝나기 전에는 기록이 claude 그대로", stored()[P]["engine"] == "claude")

# 2b) 코덱스가 돌지 못했다(좌석 없음) → 적지 않고, 다음 시도는 요약을 다시 부르지 않는다
check("엔진이 못 돈 턴 — 적지 않는다", eh.commit(pl, time.time()) is False and stored()[P]["engine"] == "claude")
pl = eh.prepare(P, "codex", None)   # 타임아웃 후속 메시지처럼 시각이 없는 다시 시도
check("엔진이 못 돈 턴 뒤 — 다시 전환으로 보고, 조금 전 메모를 그대로 쓴다(요약 1회 그대로)",
      pl["mode"] == "fresh" and len(calls["summary"]) == 1 and calls["excerpt"] == [])
_ts = time.time()
set_codex(P, time.time())
check("오류 문구로 끝난 턴 — 세션 기록이 갱신됐어도 적지 않는다", eh.commit(pl, _ts, ok=False) is False and stored()[P]["engine"] == "claude")
check("claude→codex — 코덱스가 세션을 남기고 답을 냈으면 적는다", eh.commit(pl, _ts) is True and stored()[P]["engine"] == "codex")
check("claude→codex — 클로드가 떠난 때 = 다시 시도한 때가 아니라 첫 시도의 메시지 시각", stored()[P]["away"]["claude"] == t1, str(stored()[P]["away"]))
check("적은 뒤 — 다시 시도 기억을 지운다", P not in eh._pending)
check("실패 판정 — 시간 초과 · 코덱스/제미나이 오류 문구", eh.turn_failed("답", True) and eh.turn_failed("(Codex 오류: x)") and eh.turn_failed("(Gemini 응답 시간 초과)")
      and not eh.turn_failed("정상 답") and not eh.turn_failed("(작업 완료)") and not eh.turn_failed(None))

# 3) codex → claude 되돌리기, 클로드 세션이 남아 있다 → 이어받고 구간을 붙인다
away_at = stored()[P]["away"]["claude"]


def at(offset, kind, text):
    return {"type": kind, "text": text, "created_at": _utc(away_at + offset).strftime("%Y-%m-%dT%H:%M:%S.%f") + "+00:00"}


fake["rows"] = [at(-50, "user", "클로드 때 질문"), at(-40, "bot", "클로드 때 답"),
                at(0, "user", "코덱스에게 첫 질문"), at(5, "bot", "코덱스의 첫 답"),
                at(10, "user", "[heartbeat] 확인"), at(12, "bot", "할 일 없음"),
                at(20, "user", "이번 메시지")]
pl = eh.prepare(P, "claude", away_at + 20)
check("codex→claude — 세션을 이어받는다(resume)", pl["mode"] == "resume" and pl["prev"] == "codex")
check("codex→claude — 떠나 있던 구간의 대화만 붙는다(클로드 때 것 · 이번 메시지 제외)",
      "[유저] 코덱스에게 첫 질문" in pl["block"] and "[다른 엔진의 답변] 코덱스의 첫 답" in pl["block"]
      and "클로드 때" not in pl["block"] and "이번 메시지" not in pl["block"].replace(eh.BLOCK_CLOSE, ""), pl["block"])
check("codex→claude — 클로드 세션은 그대로 · 요약 · 발췌 없음", g.sessions[f"{P}:default"]["session_id"] == "c-1" and len(calls["summary"]) == 1 and calls["excerpt"] == [])
check("codex→claude — 코덱스 세션도 지우지 않는다", ss._codex_sessions[P]["session_id"] == "x-1")
_ts = time.time()
set_claude(P, time.time(), count=13)
eh.commit(pl, _ts)
check("codex→claude — 적은 뒤: 엔진 claude · 클로드의 떠남 표시는 지워지고 코덱스가 떠난 때가 남는다",
      stored()[P]["engine"] == "claude" and "claude" not in stored()[P]["away"] and abs(stored()[P]["away"]["codex"] - (away_at + 20)) < 1e-6)

# 3b) 다시 codex — 코덱스 세션이 있으니 이어받고 클로드 구간을 붙인다
cx_away = stored()[P]["away"]["codex"]
fake["rows"] = [at(0, "user", "코덱스에게 첫 질문"), at(5, "bot", "코덱스의 첫 답"),
                at(20, "user", "클로드에게 다시"), at(25, "bot", "클로드의 답"), at(40, "user", "지금")]
pl = eh.prepare(P, "codex", away_at + 40)
check("claude→codex 재전환 — 코덱스 세션을 이어받고 클로드 구간만 붙인다",
      pl["mode"] == "resume" and "클로드에게 다시" in pl["block"] and "클로드의 답" in pl["block"] and "코덱스의 첫 답" not in pl["block"])
check("재전환 — 세션이 있는 쪽으로 돌아갈 때는 AI 요약을 부르지 않는다", len(calls["summary"]) == 1)

# 4) 턴이 적은 클로드 세션 → 발췌(LLM 호출 0), 대화 파일 경로 포함
fresh_world()
set_claude(P, now - 60, count=3)
fake["rows"] = just_talked(now - 60)
pl = eh.prepare(P, "codex", now)
check("턴 적은 claude→codex — 요약 없이 발췌 메모 · 클로드 대화 파일 경로를 넘긴다",
      pl["mode"] == "fresh" and calls["summary"] == [] and calls["excerpt"] == [(P, "claude", "codex", "/t/c-1.jsonl")], str(calls["excerpt"]))

# 5) 요약 실패 → 발췌로
fresh_world()
set_claude(P, now - 60, count=30)
fake["rows"] = just_talked(now - 60)
fake["summary_ok"] = False
pl = eh.prepare(P, "codex", now)
check("요약 실패 — 발췌 메모로 넘긴다", pl["mode"] == "fresh" and len(calls["summary"]) == 1 and len(calls["excerpt"]) == 1)

# 6) 기록이 없는 담당(이 장치 전) — 세션의 last_used 로 직전 엔진을 짐작하고, 옛 세션은 그 last_used 뒤를 구간으로
fresh_world()
set_claude(P, now - 30, count=3)
set_codex(P, now - 5000, sid="x-old")
base = now - 5000
fake["rows"] = [{"type": "bot", "text": "코덱스의 옛 마지막 답", "created_at": _utc(base + 1).isoformat() + "+00:00"},
                {"type": "user", "text": "그 뒤 클로드에게", "created_at": _utc(base + 100).isoformat() + "+00:00"},
                {"type": "bot", "text": "클로드의 답", "created_at": _utc(base + 110).isoformat() + "+00:00"}]
check("기록 없음 — 가장 나중에 쓴 세션의 엔진이 직전 엔진", eh.infer_engine(P) == "claude")
pl = eh.prepare(P, "codex", now)
check("기록 없음 claude→codex(옛 코덱스 세션) — 이어받고, 자기 마지막 답은 빼고 그 뒤 대화를 붙인다",
      pl["mode"] == "resume" and "그 뒤 클로드에게" in pl["block"] and "코덱스의 옛 마지막 답" not in pl["block"], pl["block"][:200])

# 6b) 기록 없음 · 지금 엔진에 세션이 없고 다른 엔진의 세션만 남았다 — 그 세션이 마지막 답을 낸 것일 때만 전환으로 본다
fresh_world()
set_codex(P, now - 5000, sid="x-old")           # 옛 시험의 흔적(클로드 세션은 막 리셋돼 없다)
fake["rows"] = [{"type": "user", "text": "클로드에게", "created_at": _utc(now - 900).isoformat() + "+00:00"},
                {"type": "bot", "text": "클로드의 답(세션은 그 뒤 리셋됨)", "created_at": _utc(now - 800).isoformat() + "+00:00"},
                {"type": "user", "text": "이번 메시지", "created_at": _utc(now).isoformat() + "+00:00"}]
pl = eh.prepare(P, "claude", now)
check("기록 없음 · 옛 코덱스 세션만 남은 클로드 담당 — 전환으로 보지 않는다(리셋 요약 메모를 덮지 않는다)",
      pl["mode"] == "none" and calls["excerpt"] == [] and calls["summary"] == [] and ss._codex_sessions[P]["session_id"] == "x-old")
fresh_world()
set_codex(P, now - 800, sid="x-live")           # 방금까지 코덱스로 일했다
fake["rows"] = [{"type": "user", "text": "코덱스에게", "created_at": _utc(now - 900).isoformat() + "+00:00"},
                {"type": "bot", "text": "코덱스의 답", "created_at": _utc(now - 795).isoformat() + "+00:00"},
                {"type": "user", "text": "이번 메시지", "created_at": _utc(now).isoformat() + "+00:00"}]
pl = eh.prepare(P, "claude", now)
check("기록 없음 · 방금까지 코덱스로 일한 담당을 클로드로 — 전환으로 보고 인계 메모를 남긴다",
      pl["mode"] == "fresh" and pl["prev"] == "codex" and calls["excerpt"] == [(P, "codex", "claude", "")], str(calls["excerpt"]))
fresh_world()
set_codex(P, now - 800, sid="x-live")
fake["rows"] = None
check("기록 없음 · 대화를 못 읽어 가릴 수 없으면 전환으로 보지 않는다", eh.prepare(P, "claude", now)["mode"] == "none" and calls["excerpt"] == [])

# 7) 구간이 한도를 넘으면 새 세션 — 옛 세션을 지우고 인계 메모
fresh_world()
set_claude(P, now - 30, count=3)
set_codex(P, now - 5000, sid="x-old")
fake["rows"] = [{"type": "user" if i % 2 == 0 else "bot", "text": f"m{i}",
                 "created_at": _utc(base + 10 + i).isoformat() + "+00:00"} for i in range(40)]
pl = eh.prepare(P, "codex", now)
check("구간 한도 초과 — fresh · 옛 코덱스 세션을 지운다 · 메모 저장", pl["mode"] == "fresh" and P not in ss._codex_sessions and len(calls["excerpt"]) == 1)
check("구간 한도 초과 — 떠나는 클로드 세션은 그대로", g.sessions[f"{P}:default"]["session_id"] == "c-1")
check("구간 한도 초과 — 그 턴이 못 돌면(세션을 못 남김) 비운 옛 코덱스 세션을 되돌린다",
      eh.commit(pl, time.time()) is False and ss._codex_sessions[P]["session_id"] == "x-old" and ss._codex_sessions[P]["message_count"] == 3)
pl = eh.prepare(P, "codex", now)
check("되돌린 뒤 다시 시도 — 또 fresh · 메모는 조금 전 것을 그대로(저장 1회)", pl["mode"] == "fresh" and P not in ss._codex_sessions and len(calls["excerpt"]) == 1)
eh.abort(pl)
check("종료로 끊긴 턴(abort) — 비운 세션을 되돌린다", ss._codex_sessions[P]["session_id"] == "x-old")
pl = eh.prepare(P, "codex", now)
_ts = time.time()
set_codex(P, time.time(), sid="x-new", count=1)
check("새 세션이 남았으면 — 적고, 옛 세션으로 되돌리지 않는다", eh.commit(pl, _ts) is True and ss._codex_sessions[P]["session_id"] == "x-new")
eh.abort(pl)
check("적은 뒤의 abort 는 새 세션을 덮지 않는다", ss._codex_sessions[P]["session_id"] == "x-new")

# 7b) 조회 한도만큼 받았는데 전부 구간 안(더 있을 수 있다) → 새 세션
fresh_world()
set_claude(P, now - 30, count=3)
set_codex(P, now - 5000, sid="x-old")
eh_cfg = dict(g.config.get("engine_handoff") or {}) if isinstance(g.config.get("engine_handoff"), dict) else None
g.config["engine_handoff"] = {"fetch_limit": 10, "max_messages": 30}
fake["rows"] = fake_rows10 = [{"type": "user" if i % 2 == 0 else "bot", "text": f"m{i}",
                               "created_at": _utc(base + 10 + i).isoformat() + "+00:00"} for i in range(10)]
pl = eh.prepare(P, "codex", now)
check("덜 받은 구간 — 건수가 한도 안이어도 fresh", pl["mode"] == "fresh" and P not in ss._codex_sessions)
g.config.pop("engine_handoff", None)

# 8) 대화를 못 읽으면 — 세션은 이어받고 사실만 알린다
fresh_world()
set_claude(P, now - 30, count=3)
set_codex(P, now - 5000, sid="x-old")
fake["rows"] = None
pl = eh.prepare(P, "codex", now)
check("대화 조회 실패 — resume · 세션 유지 · 못 읽었다는 안내", pl["mode"] == "resume" and ss._codex_sessions[P]["session_id"] == "x-old" and "불러오지 못했습니다" in pl["block"])

# 9) 한도 초과인데 메모 저장도 실패 — 세션을 지우지 않고 최근 것만 붙인다
fresh_world()
set_claude(P, now - 30, count=3)
set_codex(P, now - 5000, sid="x-old")
fake["rows"] = [{"type": "user" if i % 2 == 0 else "bot", "text": f"m{i}",
                 "created_at": _utc(base + 10 + i).isoformat() + "+00:00"} for i in range(40)]
fake["excerpt"] = "failed"
pl = eh.prepare(P, "codex", now)
check("한도 초과 + 메모 실패 — 세션을 지우지 않고 최근 30건만 붙인다",
      pl["mode"] == "resume" and ss._codex_sessions[P]["session_id"] == "x-old" and "대화가 더 있지만" in pl["block"]
      and "] m39" in pl["block"] and "] m9\n" not in pl["block"] and "] m10\n" in pl["block"], pl["block"][-200:])

# 9b) 세션이 없는데 메모 저장 실패 — 그래도 새 세션으로 연다(막지 않는다)
fresh_world()
set_claude(P, now - 30, count=3)
fake["rows"] = just_talked(now - 30)
fake["excerpt"] = "failed"
pl = eh.prepare(P, "codex", now)
check("세션 없음 + 메모 실패 — fresh 로 진행(턴을 막지 않는다)", pl["mode"] == "fresh" and pl["block"] == "")

# 9c) 적히지 못한 전환 시도 뒤 엔진을 도로 돌려놓았다가, 나중에 다시 바꾸면 — 옛 시도의 시각을 잇지 않는다
fresh_world()
set_claude(P, now - 9000, count=3)
pl = eh.prepare(P, "claude", now - 9000); eh.commit(pl, now - 9100)
pl = eh.prepare(P, "codex", now - 8000)          # 코덱스가 못 돌았다(적지 않음)
eh.commit(pl, time.time())
pl = eh.prepare(P, "claude", now - 7000)         # 엔진을 claude 로 도로 돌려놓음
check("도로 돌려놓음 — 전환 아님 · 남은 시도 기억을 버린다", pl["mode"] == "none" and P not in eh._pending)
set_claude(P, time.time(), count=4); eh.commit(pl, now - 7000)
pl = eh.prepare(P, "codex", now - 10)            # 한참 뒤 다시 codex 로
_ts = time.time(); set_codex(P, time.time()); eh.commit(pl, _ts)
check("나중의 전환 — 클로드가 떠난 때는 이번 메시지 시각(옛 시도의 시각이 아니다)", stored()[P]["away"]["claude"] == now - 10, str(stored()[P]))

# 10) 대상이 아닌 키 · 끈 설정 · 모르는 엔진
fresh_world()
set_claude("kanban:5", now - 30)
for key in ("kanban:5", "demo_abc", "p:member", g.SESSION_MANAGER_PROJECT):
    pl = eh.prepare(key, "codex", now)
    check(f"대상 아님 — {key}: 아무것도 하지 않는다", pl["mode"] == "none" and pl["state"] is None and eh.commit(pl, now) is False)
g.config["engine_handoff"] = False
set_claude(P, now - 30)
pl = eh.prepare(P, "codex", now)
check("설정으로 끔 — 아무것도 하지 않는다", pl["mode"] == "none" and pl["state"] is None and calls["excerpt"] == [])
g.config.pop("engine_handoff", None)
check("모르는 엔진 — 아무것도 하지 않는다", eh.prepare(P, "llama", now)["state"] is None)
check("commit(None) 은 조용히 False", eh.commit(None, now) is False)

# 11) 세 엔진: claude → codex → gemini → claude — 클로드가 떠난 때는 코덱스의 첫 메시지
fresh_world()
set_claude(P, now - 500, count=3)
pl = eh.prepare(P, "claude", now - 500); eh.commit(pl, now - 600)
pl = eh.prepare(P, "codex", now - 400); set_codex(P, time.time()); eh.commit(pl, now - 400)
pl = eh.prepare(P, "gemini", now - 300); set_gemini(P, time.time()); eh.commit(pl, now - 300)
st = stored()[P]
check("세 엔진 — 지금 gemini · 클로드는 코덱스 첫 메시지부터, 코덱스는 제미나이 첫 메시지부터 떠나 있다",
      st["engine"] == "gemini" and abs(st["away"]["claude"] - (now - 400)) < 1e-6 and abs(st["away"]["codex"] - (now - 300)) < 1e-6, str(st))
fake["rows"] = [{"type": "user", "text": "코덱스 때", "created_at": _utc(now - 400).isoformat() + "+00:00"},
                {"type": "user", "text": "제미나이 때", "created_at": _utc(now - 300).isoformat() + "+00:00"}]
pl = eh.prepare(P, "claude", now)
check("세 엔진 — 돌아온 클로드는 두 엔진의 구간을 다 받는다", pl["mode"] == "resume" and "코덱스 때" in pl["block"] and "제미나이 때" in pl["block"])

# 12) 기록 파일은 다시 읽어도 같다(데몬 재시작)
eh._state = None
check("재시작 뒤 — 기록을 파일에서 다시 읽는다", eh.prepare(P, "gemini", now)["mode"] == "none")
eh.STATE_PATH.write_text("{깨진 json", encoding="utf-8")
eh._state = None
check("깨진 기록 파일 — 빈 기록으로 시작하고 죽지 않는다", eh.prepare("새담당", "claude", now)["mode"] == "none")

for k, v in _orig.items():
    setattr(ss, k, v)

# ── sessions: 엔진 전환 메모의 층
CONV = "[유저] 광고는 보류하자\n[클로드] 네, 보류로 적어 두겠습니다."
SUMMARY_MEMO = ss.switch_summary_head("claude", "codex", "2026-12-15 10:00") + "\n\n1. 진행 중: 영어판 문구\n2. 결정: 가격 유지"
check("요약 머리말 — 발췌 머리말로 시작하지 않는다(층을 가를 때 요약이 버려지지 않게)",
      not SUMMARY_MEMO.startswith(ss._EXCERPT_MEMO_HEADS) and SUMMARY_MEMO.startswith(ss.ENGINE_SWITCH_SUMMARY_HEAD))
check("요약 머리말 — 어느 엔진에서 어느 엔진으로 · 세션이 남아 있음을 적는다", "claude 에서 codex" in SUMMARY_MEMO and "남아 있습니다" in SUMMARY_MEMO)
m1 = ss.compose_lost_session_memo(CONV, SUMMARY_MEMO, 20, 3000, "2026-12-15 11:00", head=ss.ENGINE_SWITCH_HEAD,
                                  intro=ss.engine_switch_intro("codex", "claude"), older_note=ss.ENGINE_SWITCH_OLDER_NOTE)
check("되돌린 엔진의 새 세션 메모 — 최근 대화 뒤에 앞 엔진의 요약이 층으로 남는다",
      m1.startswith(ss.ENGINE_SWITCH_HEAD) and m1.index(CONV) < m1.index("1. 진행 중: 영어판 문구") and m1.endswith("2. 결정: 가격 유지"))
m2 = ss.compose_lost_session_memo("[유저] 그다음", m1, 20, 3000, "2026-12-15 12:00", head=ss.ENGINE_SWITCH_HEAD,
                                  intro=ss.engine_switch_intro("claude", "codex"), older_note=ss.ENGINE_SWITCH_OLDER_NOTE)
check("거듭 전환해도 — 발췌는 가장 최근 것만, 요약 층은 그대로 하나",
      CONV not in m2 and "[유저] 그다음" in m2 and m2.count("1. 진행 중: 영어판 문구") == 1 and m2.count("## 그 전에 저장돼 있던 인계 메모") == 1)
intro = ss.engine_switch_intro("claude", "codex", "/x/abc.jsonl")
check("전환 안내 — 엔진 방향 · `[클로드]` 표시의 뜻 · 대화 파일", "claude 에서 codex" in intro and "`[클로드]`" in intro and "/x/abc.jsonl" in intro)
check("전환 안내 — 대화 파일이 없으면 그 줄이 없다", "대화 파일" not in ss.engine_switch_intro("codex", "claude"))

_saved = []
_o2 = {k: getattr(ss, k) for k in ("_save_excerpt_memo",)}
ss._save_excerpt_memo = lambda project, label, **kw: (_saved.append((project, label, kw)) or "saved")
check("전환 발췌 메모 — 본 세션 키만", ss.save_engine_switch_memo("kanban:3", "claude", "codex") == "skip" and not _saved)
check("전환 발췌 메모 — 전환 머리말 · 안내 · 층 안내로 저장",
      ss.save_engine_switch_memo("branch:9", "claude", "codex", "/t/a.jsonl") == "saved" and _saved[0][0] == "branch:9"
      and _saved[0][2]["head"] == ss.ENGINE_SWITCH_HEAD and "/t/a.jsonl" in _saved[0][2]["intro"]
      and _saved[0][2]["older_note"] == ss.ENGINE_SWITCH_OLDER_NOTE)
_saved.clear()
check("코덱스 새 세션 메모 — 칸반 카드 키는 건너뛴다", ss.save_codex_fresh_memo("kanban:3") == "skip" and not _saved)
check("코덱스 새 세션 메모 — 좌석 변경은 그 사유를 안내에 적는다",
      ss.save_codex_fresh_memo("branch:9", seat_change=True) == "saved" and "좌석" in _saved[0][2]["intro"])
check("코덱스 새 세션 메모 — 세션 오류는 분실 메모와 같은 꼴", ss.save_codex_fresh_memo("coo") == "saved" and _saved[1][2] == {})
for k, v in _o2.items():
    setattr(ss, k, v)

# ── save_session_context(switch_to=…): 리셋 문구 없이 · 머리말 붙여 · 폴백 없이


class _FakeProc:
    def __init__(self, lines, rc=0):
        self.stdout = iter((json.dumps(x, ensure_ascii=False) + "\n").encode("utf-8") for x in lines)
        self.returncode = None
        self._rc = rc

    def wait(self, timeout=None):
        self.returncode = self._rc
        return self._rc

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9


_SUM = "1. 진행 중인 작업과 상태를 충분히 길게 적은 요약 본문입니다. 2. 결정 사항."
_ok = [{"type": "result", "subtype": "success", "is_error": False, "result": _SUM, "num_turns": 1}]
_err = [{"type": "result", "subtype": "success", "is_error": True, "result": "You've hit your limit"}]
_stored, _popen = [], {}
_o3 = {k: getattr(ss, k) for k in ("_save_session_summary", "_fetch_recent_conversation", "get_project_dir", "resolve_account_name",
                                   "seat_config_dir", "summary_call_env")}
_real_popen, _keep = _sp.Popen, g.sessions
ss._save_session_summary = lambda project, text: _stored.append(text) or True
ss._fetch_recent_conversation = lambda project, limit=10, max_chars=500, none_on_error=False: "[유저] 최근 대화"
ss.get_project_dir = lambda project: tempfile.gettempdir()
ss.resolve_account_name = lambda project: "default"
ss.seat_config_dir = lambda name=None, config=None: None
ss.summary_call_env = lambda config, d: {}
try:
    g.sessions = {"zz-sw:default": {"session_id": "sid-z", "last_used": "2026-12-15T00:00:00", "message_count": 20}}
    _sp.Popen = lambda cmd, **k: _popen.update(cmd=cmd) or _FakeProc(_ok)
    out = {}
    ok = ss.save_session_context("zz-sw", retro=False, out=out, switch_to=("claude", "codex"))
    prompt = _popen["cmd"][-1]
    check("전환 요약 — 저장됨 · kind summary", ok is True and out.get("kind") == "summary" and len(_stored) == 1)
    check("전환 요약 — 지시문에 「세션이 곧 리셋됩니다」가 없고 엔진이 바뀐다고 말한다",
          "세션이 곧 리셋됩니다" not in prompt and "claude 에서 codex" in prompt and "지워지지 않고 남지만" in prompt, prompt[:120])
    check("전환 요약 — 회고 지시 · 도구 권한 없이 요약만", "회고" not in prompt and "--dangerously-skip-permissions" not in _popen["cmd"])
    check("전환 요약 — 메모가 전환 머리말로 시작하고 요약 · 최근 대화가 이어진다",
          _stored[0].startswith(ss.ENGINE_SWITCH_SUMMARY_HEAD) and _SUM in _stored[0] and "## 최근 대화 20건" in _stored[0])
    check("전환 요약 — AI 요약 저장 길의 발췌 제목은 새 모양(실린 메시지 수 · 인용 안내)이라 붙일 때 줄일 수 있다",
          ss._split_memo_layer(_stored[0])["verified"] and "· 실린 메시지 " in _stored[0], _stored[0][-300:])
    _stored.clear()
    _sp.Popen = lambda cmd, **k: _FakeProc(_err)
    out = {}
    ok = ss.save_session_context("zz-sw", retro=False, out=out, switch_to=("claude", "codex"))
    check("전환 요약 실패(한도 등) — False · 「최근 대화 원본」 폴백을 쓰지 않는다(그 전 메모를 덮지 않는다)", ok is False and _stored == [] and out.get("kind") == "none", str(_stored)[:80])
    g.sessions = {}
    check("전환 요약 — 클로드 세션이 없으면 False · 아무것도 쓰지 않는다",
          ss.save_session_context("zz-sw", retro=False, out={}, switch_to=("claude", "codex")) is False and _stored == [])
    # 전환이 아닌 평소 길은 그대로
    g.sessions = {"zz-sw:default": {"session_id": "sid-z", "last_used": "2026-12-15T00:00:00"}}
    _sp.Popen = lambda cmd, **k: _popen.update(cmd=cmd) or _FakeProc(_ok)
    ok = ss.save_session_context("zz-sw", retro=False, out={})
    check("평소 리셋 요약 — 문구 · 메모 모양 그대로", ok and "세션이 곧 리셋됩니다. 다음 세션에서" in _popen["cmd"][-1] and _stored[0].startswith(_SUM))
    _stored.clear()
    _sp.Popen = lambda cmd, **k: _FakeProc(_err)
    out = {}
    ok = ss.save_session_context("zz-sw", retro=False, out=out)
    check("평소 리셋 요약 실패 — 폴백은 그대로 쓴다", ok is True and out.get("kind") == "fallback" and _stored[0].startswith("[자동 요약 — AI 요약 실패"))
finally:
    _sp.Popen, g.sessions = _real_popen, _keep
    for k, v in _o3.items():
        setattr(ss, k, v)

# ── 러너 · 워커 소스: 붙이는 자리
runner = (ROOT / "daemon" / "claude_runner.py").read_text(encoding="utf-8")
worker = (ROOT / "daemon" / "worker.py").read_text(encoding="utf-8")
cx = runner[runner.index("def run_codex("):runner.index("def _engine_context(") if "def _engine_context(" in runner else runner.index("def run_gemini(")]
br = cx[cx.index("if is_branch and branch_data:\n        combined = build_branch_prompt"):cx.index("elif is_kanban and kanban_card:")]
check("코덱스 브랜치 새 세션 — 인계 메모를 붙인다(새 세션일 때만)", "if not sid:" in br and "_new_session_memo(project)" in br.split("if not sid:")[1])
check("코덱스 브랜치 — 메모는 지침 해시(ctx_stable)에 넣지 않는다", br.index("ctx_stable = combined") < br.index("_new_session_memo(project)"))
kb = cx[cx.index("elif is_kanban and kanban_card:"):cx.index("    else:\n        current_task = get_current_task(project)")]
check("코덱스 칸반 카드 길 — 메모를 붙이지 않는다", "_new_session_memo" not in kb)
seat = cx[cx.index("if sid and not codex_seats.same_home("):]
check("코덱스 좌석 변경 — 리셋 전에 발췌 메모", seat.index("save_codex_fresh_memo(project, seat_change=True)") < seat.index("reset_codex_session(project, reason=f\"seat"))
inv = cx[cx.index("Invalid codex session"):]
check("코덱스 세션 오류 — 리셋 전에 발췌 메모", inv.index("save_codex_fresh_memo(project)") < inv.index("reset_codex_session(project)"))
ep = runner[runner.index("def _engine_prompts("):runner.index("def run_gemini(")]
check("제미나이 브랜치 새 세션 — 인계 메모를 붙인다", "_new_session_memo(project)" in ep[ep.index("build_branch_prompt"):ep.index("if ctx[\"is_kanban\"]")])
gm = runner[runner.index("def run_gemini("):]
check("제미나이 세션 오류 — 리셋 전에 발췌 메모", gm.index("save_codex_fresh_memo(project)") < gm.index("reset_gemini_session(project)"))
wk = worker[worker.index("# 엔진 전환 인계(2026-12-15)"):]
check("워커 — 팀 세션에는 걸지 않는다", "if not (_is_team and process_team_message):" in wk[:600])
check("워커 — 엔진을 돌리기 전에 prepare, 붙일 글은 프롬프트 맨 앞", wk.index("engine_handoff.prepare(") < wk.index("run_codex(prompt_text, project)")
      and '_handoff["block"] + prompt_text' in wk)
check("워커 — 종료로 끊긴 턴은 적지 않는다(SHUTDOWN 뒤에 commit)", wk.index("if response == SHUTDOWN_INTERRUPTED:") < wk.index("engine_handoff.commit("))
check("워커 — 종료로 끊긴 턴은 비운 세션을 되돌린다(abort)", wk.index("engine_handoff.abort(_handoff)") < wk.index("engine_handoff.commit("))
check("워커 — 시간 초과 · 오류로 끝난 턴은 적지 않는다", "ok=not engine_handoff.turn_failed(response, timed_out)" in wk)
check("워커 — 인계 준비가 실패해도 턴은 돈다", "except Exception as e:  # noqa: BLE001 — 인계 준비가 실패해도 턴은 돈다" in wk)

# ── 코덱스 세션 기록이 사라졌을 때(0.180 문구)도 세션을 비우고 새로 돈다 (2026-12-25)
_src = runner[runner.index("def _codex_session_lost("):runner.index("def run_codex(")]
_ns = {}
exec(_src, _ns)
_lost = _ns["_codex_session_lost"]
check("코덱스 — 세션 기록 없음(no rollout found)은 세션 오류다",
      _lost("Reading additional input from stdin. Close stdin to start the turn.\n"
            "Error: thread/resume: thread/resume failed: no rollout found for thread id 01a2a95d-d630-7422-8b30-1de8b6e0e2ae (code -32600)"))
check("코덱스 — 세션 생성 실패(Failed to create session)는 세션 오류다(전과 같다)",
      _lost("ERROR codex_core::session: Failed to create session: required MCP servers failed to initialize"))
check("코덱스 — 옛 문구(not found)도 세션 오류다(전과 같다)", _lost("Error: conversation not found"))
check("코덱스 — 다른 오류는 세션 오류가 아니다", not _lost("Warning: -c/--config for model_reasoning_effort is deprecated. Use --effort <LEVEL>.\nError: stream disconnected before completion"))
check("코덱스 — 빈 오류는 세션 오류가 아니다", not _lost("") and not _lost(None))
check("코덱스 — 세션 오류 판정은 함수 하나로 한다", "if _codex_session_lost(stderr_output):" in cx)

print(f"\nFAILS: {fails}")
sys.exit(1 if fails else 0)
