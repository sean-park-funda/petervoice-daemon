#!/usr/bin/env python3
"""헛깨움 안내 시험 (2026-12-16) — 정찰이 깨운 회차가 「할 일 없음」으로 많이 끝난 담당에게만, 하루 한 번, 절이 생길 때까지.
실행: python3 scripts/test_scout_check_hint.py
"""
import json
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import queue  # noqa: F401,E402  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

from daemon import heartbeat as hb  # noqa: E402
from daemon import scout  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


tmp = Path(tempfile.mkdtemp(prefix="pv-wakes-"))
scout.WAKES_PATH = tmp / "heartbeat-wakes.jsonl"
scout.config = {}
P = "branch:9999"
HB = "# 체크리스트\n- 매 회차 결제 조회"


def fill(quiet, work, project=P, days_ago=0.0, hint_hours_ago=None, reset=True):
    ts = (datetime.now() - timedelta(days=days_ago)).isoformat(timespec="seconds")
    rows = [{"ts": ts, "project": project, "quiet": True}] * quiet + [{"ts": ts, "project": project, "quiet": False}] * work
    if hint_hours_ago is not None:
        rows.append({"ts": (datetime.now() - timedelta(hours=hint_hours_ago)).isoformat(timespec="seconds"), "project": project, "hint": True})
    with scout.WAKES_PATH.open("w" if reset else "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


def hint(text=HB):
    return scout.check_command_hint(P, "HEARTBEAT-branch-9999.md", text)


# ── 「할 일 없음」 판정(웹 heartbeat-quiet.ts 와 같은 규칙)
for t, want in [("할 일 없음", True), ("**할 일 없음** — 새 결제 없음", True), ("할 일 없음입니다.\n- 점검 3건", True),
                ("체크리스트를 확인하겠습니다.\n\n할 일 없음", True), ("할 일 없음 아님 — 새 주문 1건", False), ("할 일 없음이 아닙니다", False),
                ("처리 1건: 견적 발송. 나머지는 할 일 없음.", False), ("새 결제 1건 보고", False), ("", False)]:
    check(f"quiet {t[:20]!r} → {want}", scout.is_quiet_reply(t) is want)

# ── 세는 대상: 정찰이 깨운 하트비트만
woken = "[heartbeat] HEARTBEAT.md를 확인하고 …\n\n(정찰 결과: 새 결제 조회 필요)"
scout.note_wake_result(P, woken, "할 일 없음")
scout.note_wake_result(P, woken, "새 결제 1건 보고")
scout.note_wake_result(P, "[heartbeat] HEARTBEAT.md를 확인하고 …", "할 일 없음")      # 강제 회차
scout.note_wake_result(P, "[relay from:x] (정찰 결과: 인용)", "할 일 없음")            # 릴레이
scout.note_wake_result(P, woken, "")                                                # 빈 답
scout.note_wake_result(P, None, None)
check("정찰이 깨운 회차만 센다", scout.wake_stats(P)[:2] == (2, 1), scout.wake_stats(P))

# ── 문턱
scout.WAKES_PATH.unlink()
check("기록 파일 없음 → 안내 없음", hint() == "")
fill(9, 0)
check("9번 → 없음(문턱 10)", hint() == "")
fill(10, 15)
h = hint()
check("10/25(40%) → 안내", h.startswith("\n\n" + scout.HINT_MARK) and "25번 중 10번" in h, h[:80])
check("안내에 파일명 · 절 이름 · QUIET/WORK/ERROR", all(x in h for x in ("HEARTBEAT-branch-9999.md", "## 정찰 점검 명령", "QUIET", "WORK", "ERROR")))
check("안내가 정찰 결과 표식을 품지 않는다(강제 회차가 세어지지 않게)", scout.WAKE_MARK not in h)
fill(10, 16)
check("10/26(38%) → 없음", hint() == "")
fill(30, 0, days_ago=8)
check("8일 전 기록만 → 없음", hint() == "")
fill(30, 0, project="branch:1")
check("다른 담당 기록 → 없음", hint() == "")
fill(30, 0)
check("절이 이미 있으면 없음", hint(HB + "\n## 정찰 점검 명령\n묶을 수 없음 — 이유") == "")
check("HEARTBEAT 를 못 읽으면 없음", hint(None) == "")
fill(30, 0, hint_hours_ago=5)
check("5시간 전에 안내했으면 없음", hint() == "")
fill(30, 0, hint_hours_ago=25)
check("25시간 전 안내 → 다시 안내", hint() != "")
scout.config = {"heartbeat_scout": {"check_hint": False}}
check("check_hint=false → 없음", hint() == "")
scout.config = {"heartbeat_scout": False}
check("정찰이 꺼져 있으면 없음", hint() == "")
scout.config = {"heartbeat_scout": {"model": "claude-haiku-5-5"}}
check("다른 설정만 있으면 기본값으로 켜짐", hint() != "")
scout.config = {}
with scout.WAKES_PATH.open("a") as f:
    f.write("깨진 줄\n{\"project\": \"branch:9999\"}\n")
check("깨진 줄은 건너뛴다", hint() != "")


# ── 하트비트 경로: 붙이고, 주입한 뒤에만 안내 시각을 적는다
def run(forced, size_hint="", inject_ok=True):
    injected = []
    t = object.__new__(hb.HeartbeatThread)
    t._pending, t._scouting, t._scouting_lock, t._scout_sem = {}, set(), threading.Lock(), threading.BoundedSemaphore(2)
    t._check_heartbeat_md = lambda project: None
    t._update_task = lambda tid, body: None
    t._heartbeat_filename = lambda project: "HEARTBEAT.md"
    t._heartbeat_size_hint = lambda project, name: size_hint
    t._read_heartbeat_text = lambda project, name: HB
    hb.inject_system_message = lambda project, msg, prefix="": ((injected.append(msg) or 777) if inject_ok else None, "ts")
    scout.should_force_main = lambda run_count, force_every: forced
    scout.account_in_cooldown = lambda project: False
    scout.run_scout = lambda *a, **k: {"work": True, "reason": "새 결제 조회 필요"}
    t._process_task({"id": "t1", "project": P, "interval_min": 120, "run_count": 1, "max_runs": 365, "active_hours": None,
                     "warning": None, "next_run_at": datetime.now(timezone.utc).isoformat()})
    for th in threading.enumerate():
        if th.name == f"scout-{P}":
            th.join(timeout=5)
    return injected


for forced in (False, True):
    fill(12, 3)
    m = run(forced)
    check(f"forced={forced}: 안내가 붙는다", len(m) == 1 and scout.HINT_MARK in m[0], m)
    check(f"forced={forced}: 안내 시각을 적는다", scout.wake_stats(P)[2] is not None)
    m = run(forced)
    check(f"forced={forced}: 바로 다음 회차에는 안 붙는다", len(m) == 1 and scout.HINT_MARK not in m[0], m)
fill(12, 3)
m = run(False)
check("정찰 결과 줄은 안내 뒤에 그대로", m[0].endswith("(정찰 결과: 새 결제 조회 필요)"), m[0][-60:])
fill(12, 3)
m = run(False, size_hint="\n\n(주의: 크기)")
check("크기 안내가 있으면 그것만", "(주의: 크기)" in m[0] and scout.HINT_MARK not in m[0] and scout.wake_stats(P)[2] is None)
fill(12, 3)
run(True, inject_ok=False)
check("주입 실패면 안내 시각을 적지 않는다", scout.wake_stats(P)[2] is None)

print(f"\n{'ALL PASS' if not fails else str(fails) + ' FAIL'}")
sys.exit(1 if fails else 0)
