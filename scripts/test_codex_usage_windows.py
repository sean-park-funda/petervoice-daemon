#!/usr/bin/env python3
"""코덱스 한도 창 가르기 시험 (2026-12-20).

실행: python3 scripts/test_codex_usage_windows.py   (네트워크 없음 · 임시 폴더만 씀 · 1초 안팎)
배경: 코덱스가 주는 rate_limits 의 primary/secondary 를 자리로 「5시간/주간」에 넣었더니, 7일 창 하나만 주는 Pro 계정의
      주간 한도가 「5시간」 칸에 표시됐다(Sean 신고 — 20일인데 5시간 한도 리셋이 22일). 창 길이(window_minutes)로 가른다.
      아래 rate_limits 모양은 이 맥 ~/.codex/sessions 의 실제 기록에서 본 네 가지다(값은 합성).
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import queue  # noqa: F401,E402  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

# 실제 ~/.claude-daemon 을 건드리지 않도록 임시 설정 폴더로 띄운다
_TMP = tempfile.mkdtemp(prefix="pv-codex-usage-test.")
sys.argv = [sys.argv[0], "--config-dir", _TMP]

from daemon import claude_runner as cr  # noqa: E402
from daemon import codex_seats as cs  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


R5H, RWEEK, RMONTH = 1797750000, 1797900704, 1799900000
W = cr._codex_usage_windows

# ── 1. Pro · Business: 7일 창 하나(primary), secondary 없음 — 신고된 경우
got = W({"primary": {"used_percent": 8.0, "window_minutes": 10080, "resets_at": RWEEK}, "secondary": None})
check("7일 창 하나 → week 칸", got["week_pct"] == 8 and got["week_reset"] == iso(RWEEK) and got["week_window_min"] == 10080, got)
check("7일 창 하나 → session 칸은 빔", got["session_pct"] is None and got["session_reset"] is None and got["session_window_min"] is None, got)

# ── 2. 옛 Team: 5시간 + 7일
got = W({"primary": {"used_percent": 17.4, "window_minutes": 300, "resets_at": R5H},
         "secondary": {"used_percent": 2, "window_minutes": 10080, "resets_at": RWEEK}})
check("5시간+7일 → 각자 칸", (got["session_pct"], got["session_window_min"], got["session_reset"]) == (17, 300, iso(R5H))
      and (got["week_pct"], got["week_window_min"], got["week_reset"]) == (2, 10080, iso(RWEEK)), got)

# ── 3. 자리가 뒤집혀 와도 길이로 가른다
got = W({"primary": {"used_percent": 2, "window_minutes": 10080, "resets_at": RWEEK},
         "secondary": {"used_percent": 17, "window_minutes": 300, "resets_at": R5H}})
check("7일+5시간(역순) → 길이대로", (got["session_pct"], got["session_window_min"]) == (17, 300)
      and (got["week_pct"], got["week_window_min"]) == (2, 10080), got)

# ── 4. 무료: 30일 창 하나 — 버리지 않고 week 칸에, 길이는 그대로
got = W({"primary": {"used_percent": 40, "window_minutes": 43200, "resets_at": RMONTH}, "secondary": None})
check("30일 창 하나 → week 칸 · 길이 43200", (got["week_pct"], got["week_window_min"]) == (40, 43200) and got["session_pct"] is None, got)

# ── 5. 막힘: 창이 둘 다 null
got = W({"primary": None, "secondary": None, "rate_limit_reached_type": "workspace_member_credits_depleted"})
check("창 없음 → 전부 None", all(v is None for v in got.values()), got)

# ── 6. 길이를 모르는 창: 값은 남기고(좌석 기준용) 길이 칸은 비운다
got = W({"primary": {"used_percent": 73, "resets_at": R5H}, "secondary": {"used_percent": 91, "resets_at": RWEEK}})
check("길이 없음 → 자리대로 담고 길이는 None", (got["session_pct"], got["session_window_min"]) == (73, None)
      and (got["week_pct"], got["week_window_min"]) == (91, None), got)

# ── 7. 긴 창 둘(7일 + 30일): 둘 다 남긴다 — 뒤의 것은 남은 칸에, 길이는 자기 것
got = W({"primary": {"used_percent": 10, "window_minutes": 10080, "resets_at": RWEEK},
         "secondary": {"used_percent": 95, "window_minutes": 43200, "resets_at": RMONTH}})
check("긴 창 둘 → 둘 다 남음", (got["week_pct"], got["week_window_min"]) == (10, 10080)
      and (got["session_pct"], got["session_window_min"]) == (95, 43200), got)

# ── 8. 실제 0% 는 값이다 · 사용률 없는 창은 칸을 차지하지 않는다 · 이상한 자료형은 무시
got = W({"primary": {"window_minutes": 300, "resets_at": R5H},
         "secondary": {"used_percent": 0, "window_minutes": 300, "resets_at": R5H}})
check("0% 유지 · 사용률 없는 창 무시", got["session_pct"] == 0 and got["session_window_min"] == 300 and got["week_pct"] is None, got)
got = W({"primary": "x", "secondary": {"used_percent": True, "window_minutes": 300}})
check("자료형이 어긋난 창 → 전부 None", all(v is None for v in got.values()), got)
got = W({"primary": {"used_percent": 5, "window_minutes": "300", "resets_at": "soon"}})
check("길이 · 리셋 자료형이 어긋나면 그 칸만 비움", (got["session_pct"], got["session_window_min"], got["session_reset"]) == (5, None, None), got)

# ── 8b. 유한하지 않은 값 — 예외 없이 그 칸만 비운다 (이 함수는 턴 마무리 구간에서 불린다)
got = W({"primary": {"used_percent": float("nan"), "window_minutes": 300, "resets_at": R5H},
         "secondary": {"used_percent": 7, "window_minutes": float("inf"), "resets_at": 1e20}})
check("nan 사용률은 무시 · inf 길이와 달력 밖 리셋은 비움", got["session_pct"] is None
      and (got["week_pct"], got["week_window_min"], got["week_reset"]) == (7, None, None), got)
got = W({"primary": {"used_percent": 7, "window_minutes": 10080, "resets_at": -1e20}})
check("달력 밖(음수) 리셋 → 사용률만 남김", (got["week_pct"], got["week_reset"]) == (7, None), got)

# ── 9. 로그용 이름
check("로그 이름", [cr._codex_window_name(m) for m in (300, 10080, 43200, 90, None, 0, float("inf"))] == ["5h", "7d", "30d", "1.5h", "?", "?", "?"])

# ── 10. 세션 기록 파일에서 읽기 — 마지막 rate_limits 줄을 쓴다
home = tempfile.mkdtemp(prefix="pv-codex-home.")
sid = "01a28f4c-56a3-7350-8674-74fc654d3c01"
day = Path(home) / "sessions" / "2026" / "12" / "20"
day.mkdir(parents=True)


def event(rate_limits, total=None):
    return json.dumps({"timestamp": "2026-12-19T20:27:15.415Z", "type": "event_msg", "payload": {
        "type": "token_count", "info": {"total_token_usage": total} if total else None, "rate_limits": rate_limits}})


(day / f"rollout-2026-12-20T02-14-34-{sid}.jsonl").write_text("\n".join([
    event({"primary": {"used_percent": 7.0, "window_minutes": 10080, "resets_at": RWEEK}, "secondary": None, "plan_type": "pro"}),
    json.dumps({"type": "response_item", "payload": {"type": "message"}}),
    event({"primary": {"used_percent": 8.0, "window_minutes": 10080, "resets_at": RWEEK}, "secondary": None,
           "plan_type": "pro", "rate_limit_reached_type": None}, total={"input_tokens": 11, "output_tokens": 3}),
]) + "\n", encoding="utf-8")
limits, tokens = cr._read_codex_usage(sid, home)
check("파일 읽기 → 주간 8%", limits and (limits["week_pct"], limits["week_window_min"], limits["week_reset"]) == (8, 10080, iso(RWEEK))
      and limits["session_pct"] is None and limits["plan_type"] == "pro" and limits["blocked_reason"] is None, limits)
check("파일 읽기 → 토큰 그대로", tokens == {"input_tokens": 11, "output_tokens": 3}, tokens)
check("세션 없음 → (None, None)", cr._read_codex_usage("no-such-session", home) == (None, None))

# rate_limits 가 객체가 아니어도(꼴이 어긋난 기록) 예외가 밖으로 나가지 않는다
sid_bad = "01a28f4c-0000-7350-8674-000000000bad"
(day / f"rollout-2026-12-20T03-00-00-{sid_bad}.jsonl").write_text(
    json.dumps({"payload": {"type": "token_count", "rate_limits": ["primary", "secondary"]}}) + "\n", encoding="utf-8")
check("꼴이 어긋난 rate_limits → (None, None)", cr._read_codex_usage(sid_bad, home) == (None, None))

# 한도 보고가 예외를 내도 턴 마무리(칸 반납)를 막지 않게 호출부가 감싸져 있다
src = (ROOT / "daemon" / "claude_runner.py").read_text(encoding="utf-8")
tail = src[src.index("# 성공·실패 어느 쪽으로 끝나든 한도를 갱신한다."):]
check("호출부: 한도 보고는 try 안 · 칸 반납은 그 뒤", "try:\n            _report_codex_usage(" in tail[:600]
      and tail.index("_release_semaphore()") > tail.index("except Exception as e:"))

# ── 11. 좌석 기록: 칸이 바뀌어도(옛 기록은 7일 창이 0번 칸) 기준 판정이 풀리지 않는다
os.makedirs(os.path.dirname(cs.STATE_PATH), exist_ok=True)
now = RWEEK - 3 * 86400
cs.record("game1", {"session_pct": 92, "session_reset": iso(RWEEK), "week_pct": None, "week_reset": None}, now=now)   # 옛 데몬이 적은 꼴
cs.record("game1", {**W({"primary": {"used_percent": 93.0, "window_minutes": 10080, "resets_at": RWEEK}, "secondary": None})}, now=now + 60)
pct, blocked_until = cs._known("game1", now + 120)
check("좌석: 옛 기록 뒤 새 꼴이 와도 93% 를 안다", pct == 93 and blocked_until is None, (pct, blocked_until))
pct, _ = cs._known("game1", RWEEK + 60)
check("좌석: 창이 끝나면 옛 값을 믿지 않는다", pct is None, pct)

print("\nALL OK" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)
