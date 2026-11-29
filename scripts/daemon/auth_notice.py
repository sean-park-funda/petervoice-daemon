"""「이 기기는 연결되지 않았습니다」 알림 — 서버가 401 을 계속 돌려줄 때 로그에 원인을 말하는 한 줄을 남긴다.

2026-11-29 · 결정 카드 1002 · 계획 docs/plans/2026-11-26-unknown-key-visibility.md (peter-voice 프로젝트)

배경: 틀린 키가 든 설치는 `HTTP 401 GET /api/bot/poll` 만 30초마다 남기며 69일 돌았다(9/15 손 설치본). 그 줄은 원인을 말하지 않는다.
- 판정은 서버의 401 로만 한다. 키 모양으로 「연결 안 됨」을 판정하지 않는다 — 모양이 다른 정상 계정이 있다.
- 폴링 간격은 바꾸지 않는다. 키를 고치면 지금처럼 30초 안에 붙는다.
- 키 원문은 로그에 쓰지 않는다.
이 파일은 config · 네트워크에 기대지 않는다(시험: scripts/test_auth_notice.py).
"""
import threading
import time

WARN_AFTER = 10         # 연속 401 이 이만큼 이어지면 알린다
WARN_EVERY_SEC = 3600   # 그 뒤로는 한 시간에 한 번
KEY_PREFIXES = ("pv_", "pvd_")  # 유저 열쇠 · 기기 열쇠


class AuthStreak:
    """연속 401 횟수. 어떤 요청이든 성공(2xx)하면 0 으로 돌아간다 — 한 경로만 401 인 것은 「연결 안 됨」이 아니다."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self.streak = 0
        self._warned_at = None

    def note(self, status_code: int) -> int:
        with self._lock:
            if status_code == 401:
                self.streak += 1
            elif 200 <= status_code < 300:
                self.streak = 0
                self._warned_at = None  # 다시 끊기면 바로 알린다
            return self.streak

    def due(self, force: bool = False) -> bool:
        """지금 알릴 차례인가. force = 시작 때의 첫 확인(401 이 한 번이라도 있었으면 알린다). 알릴 차례면 알린 것으로 적는다."""
        with self._lock:
            if self.streak < (1 if force else WARN_AFTER):
                return False
            now = self._clock()
            if self._warned_at is not None and now - self._warned_at < WARN_EVERY_SEC:
                return False
            self._warned_at = now
            return True


def message(streak: int, api_key: str) -> str:
    text = (
        "이 기기는 피터보이스에 연결되지 않았습니다 — 키가 맞지 않습니다 "
        f"(서버가 인증 실패 401 을 {streak}회 연속 돌려줌). config.json 의 api_key 를 설정 화면의 키와 대조하세요."
    )
    if not str(api_key or "").startswith(KEY_PREFIXES):
        text += " api_key 칸에 키가 아닌 글자가 들어 있습니다(키는 pv_ 로 시작합니다)."
    return text
