"""방 열쇠 — 막이가 있는 방의 비서가 서버를 부를 때 쓰는 열쇠 (2026-12-28 「기업용 전환」 3턴째).

모든 비서는 config.json 의 회사 열쇠로 서버를 불러서, 폴더를 막아도 「정산 방 대화 보여 줘」 는 읽혔다. 막힌 방에서는 config.json 을
닫고(read_guard) 이 열쇠를 환경변수 PV_API_KEY 로 준다: 그 방과 아래 방 · 카드만 되고, 릴레이는 총괄(open_rooms)까지만 간다.
서버에 만들어 두는 것이 아니라 회사 열쇠로 서명한 짧은 글이다 — 확인은 웹 lib/room-key.ts · lib/devices.ts roomCallerByKey.
"""
import base64
import hashlib
import hmac
import json
import time

LIFE_SEC = 6 * 3600   # 가장 긴 턴보다 길게. 직원이 이 값을 받아 적어도 자기가 초대받은 방의 것뿐이다


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def make(secret: str, user_id: int, room: str, targets: list[str] = (), device: str | None = None, now: float | None = None, whole: bool = False) -> str:
    claims = {"u": user_id, "r": room, "e": int((time.time() if now is None else now) + LIFE_SEC)}
    if device:
        claims["d"] = device
    if whole:   # room 이 프로젝트 ID 이고, 그 안의 모든 방이 한 묶음이다
        claims["p"] = 1
    if targets:
        claims["t"] = sorted(targets)[:50]
    payload = _b64(json.dumps(claims, ensure_ascii=False, separators=(",", ":")).encode())
    return f"pvr_{payload}.{_b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())}"


def for_room(room: str, targets: list[str], whole: str = "") -> dict:
    """whole = 프로젝트째 막은 방이면 그 프로젝트 ID — 열쇠가 그 프로젝트의 모든 방을 연다. 그 방의 비서가 config.json 대신 읽을 내용. 유저 번호를 아직 모르면(서버가 안 됨) 열쇠는 빈 글이다 — 회사 열쇠로 대신하지 않는다."""
    import daemon.globals as g
    from daemon.supabase import resolve_user_id
    secret, uid = g.config.get("api_key") or "", None
    if secret:
        try:
            uid = resolve_user_id()
        except Exception as e:  # noqa: BLE001
            g.logger.warning(f"[room-key] {room}: user lookup failed: {e}")
    if g.MEMBER_SPACE:   # 직원 개인 공간 — 그 계정은 본인 것이라 계정의 열쇠를 그대로 쓴다
        return {"api_url": g.config.get("api_url") or "https://www.peter-voice.site", "api_key": secret, "username": g.config.get("username") or ""}
    return {"api_url": g.config.get("api_url") or "https://www.peter-voice.site",
            "api_key": make(secret, uid, whole or room, targets, g.DEVICE_NAME, whole=bool(whole)) if uid else "",
            "username": g.config.get("username") or ""}
