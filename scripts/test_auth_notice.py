#!/usr/bin/env python3
"""「연결되지 않았습니다」 알림 시험 (2026-11-29, 결정 카드 1002) — 연속 401 을 세어 원인을 말하는 한 줄을 남기는지,
정상 기기에는 남기지 않는지, 키 원문이 로그에 나오지 않는지.

실행: python3 scripts/test_auth_notice.py   (네트워크 없음)
두 층: ① auth_notice.py 규칙 ② api.py 배선 — 요청 머리글에 판(X-PV-Version)이 실리고 응답 코드가 세어지는지(본문 대조,
       api.py 는 import 에 config 가 필요하다 — test_limits_detect.py 와 같은 방식).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from daemon import auth_notice as an  # noqa: E402

FAILS = []


def check(label, cond):
    print(("  ok   " if cond else "  FAIL ") + label)
    if not cond:
        FAILS.append(label)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


print("[규칙]")
clock = Clock()
s = an.AuthStreak(clock=clock)
for _ in range(an.WARN_AFTER - 1):
    s.note(401)
check("401 이 9회까지는 알리지 않는다", s.due() is False)
s.note(401)
check("10회째에 알린다", s.due() is True)
check("바로 다시 묻으면 알리지 않는다(한 시간에 한 번)", s.due() is False)
for _ in range(50):
    s.note(401)
clock.t += an.WARN_EVERY_SEC - 1
check("59분 59초 뒤에도 아직", s.due() is False)
clock.t += 2
check("한 시간이 지나면 다시 한 번", s.due() is True)
check("횟수는 계속 센다", s.streak == an.WARN_AFTER + 50)

s.note(500)
check("서버 오류(5xx)는 횟수를 올리지도 지우지도 않는다", s.streak == an.WARN_AFTER + 50)
s.note(403)
check("403 도 마찬가지", s.streak == an.WARN_AFTER + 50)
s.note(200)
check("한 번이라도 성공하면 0", s.streak == 0 and s.due() is False)
for _ in range(an.WARN_AFTER):
    s.note(401)
check("다시 끊기면 한 시간을 기다리지 않고 알린다", s.due() is True)

# 한 경로만 401 이고 폴링은 성공하는 정상 기기
s2 = an.AuthStreak(clock=clock)
for _ in range(200):
    s2.note(401)   # 기기 열쇠를 안 받는 경로
    s2.note(200)   # 폴링
check("정상 기기(폴링 성공 사이사이 401)는 알리지 않는다", s2.due() is False and s2.streak == 0)

# 시작 때의 첫 확인
s3 = an.AuthStreak(clock=clock)
check("시작 확인: 401 이 없었으면(네트워크 오류 등) 알리지 않는다", s3.due(force=True) is False)
s3.note(401)
check("시작 확인: /api/bot/me 가 401 이면 바로 알린다", s3.due(force=True) is True)
for _ in range(an.WARN_AFTER):
    s3.note(401)
check("시작 때 알렸으면 10회째에 또 알리지 않는다", s3.due() is False)

print("[문구]")
key = "pv_" + "ab12" * 12
m = an.message(12, key)
check("연결되지 않았다고 말한다", "연결되지 않았습니다" in m and "12회" in m)
check("키 원문은 싣지 않는다", key not in m and "ab12" not in m)
check("모양이 맞는 키에는 덧붙이지 않는다", "키가 아닌 글자" not in m)
check("기기 열쇠(pvd_)도 모양이 맞는 키다", "키가 아닌 글자" not in an.message(12, "pvd_" + "cd34" * 12))
check("모양이 다른 정상 길이도 pv_ 로 시작하면 덧붙이지 않는다", "키가 아닌 글자" not in an.message(12, "pv_short35"))
odd = "여기에 키를 붙여 넣으세요"
m2 = an.message(10, odd)
check("pv_ 로 시작하지 않으면 한 줄 덧붙인다", "키가 아닌 글자" in m2 and odd not in m2)
check("빈 값 · None 에도 죽지 않는다", "키가 아닌 글자" in an.message(10, "") and "키가 아닌 글자" in an.message(10, None))

print("[배선 — api.py · claude_daemon.py 본문 대조]")
api_src = (ROOT / "daemon" / "api.py").read_text(encoding="utf-8")
check("요청 머리글에 판을 싣는다", '"X-PV-Version": DAEMON_VERSION' in api_src)
check("응답 코드를 센다", "_auth_streak.note(resp.status_code)" in api_src)
note_at = api_src.index("_auth_streak.note(resp.status_code)")
check("세는 자리가 실패 로그 · 반환보다 앞이다", note_at < api_src.index("if not resp.ok:"))
check("401 일 때만 알림을 본다", "if resp.status_code == 401:\n            warn_if_not_connected(api_key)" in api_src)
main_src = (ROOT / "claude_daemon.py").read_text(encoding="utf-8")
check("시작 때 첫 확인을 한다", "warn_if_not_connected(config.get(\"api_key\", \"\"), force=True)" in main_src)
check("폴링 간격은 건드리지 않았다", "min(30, 2 ** consecutive_errors)" in (ROOT / "daemon" / "worker.py").read_text(encoding="utf-8"))

print(f"\n결과: {'전부 통과' if not FAILS else '실패 ' + str(len(FAILS)) + '건 — ' + ', '.join(FAILS)}")
sys.exit(1 if FAILS else 0)
