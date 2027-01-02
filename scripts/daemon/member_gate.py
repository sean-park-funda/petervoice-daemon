"""기업용 회사 방에서 직원(역할 member)이 보낸 글의 제한 (2026-12-28 Sean 결정 — 「기업용 전환」 2턴째).

채팅의 데몬 명령(클로드 로그인 · /restart · /reset …)은 그동안 누가 보냈는지 보지 않고 실행됐다. 회사 맥 한 대를
직원 여러 명이 같이 쓰면 한 사람의 「로그인」 · 「/reset」 이 모두의 비서를 멈추거나 대화를 비운다.

누가 직원인지는 웹이 판정해 메시지에 실어 준다(metadata.sender_role = "member", 웹 lib/enterprise.ts companySender).
기업용을 켜지 않은 팀은 이 표시가 없으므로 지금과 똑같다 — 팀원이 대표 대신 로그인해 주는 팀이 실제로 있어 거기는 막지 않는다.
"""
import re

ROLE_KEY = "sender_role"

# 데몬이 가로채는 명령 + CLI 의 계정 · 설정 명령. 스킬(/gmail 등)은 그대로 쓴다.
_BLOCKED = {
    "restart", "reset", "새세션", "rewriter", "remember", "status", "prompt", "manager", "do", "task", "advisor",
    "login", "logout", "model", "config", "settings", "clear", "permissions", "hooks", "mcp", "plugin", "agents",
}
_CMD_RE = re.compile(r"^/([^\s/]+)")
# 데몬은 `/restart` 를 앞부분만 보고 알아듣는다(startswith) — 「/restart해줘」 도 같이 막아야 새지 않는다
_PREFIXES = ("restart", "reset", "새세션", "rewriter", "remember", "status", "prompt", "manager", "task", "advisor")

LOGIN_NOTICE = "클로드 로그인은 회사 관리자만 할 수 있습니다. 비서가 답하지 않으면 관리자에게 알려 주세요."
COMMAND_NOTICE = "이 명령은 회사 관리자만 쓸 수 있습니다. 필요하면 관리자에게 부탁해 주세요."
SENDER_RULE = ("(회사 직원입니다. 비서 재시작 · 클로드 로그인 · 대화 초기화 · 비서 설정이나 프롬프트 변경 · "
               "이 사람이 초대받지 않은 방의 대화나 파일 열람을 부탁하면 하지 말고 회사 관리자에게 말해 달라고 답하세요.)")


# 직원 개인 공간(daemon/member_spaces.py)에서 막는 것 — 자기 대화의 /reset · /status 는 본인 것이라 그대로 된다
_OWN_BLOCKED = {"restart", "manager", "do", "advisor", "login", "logout", "config", "settings", "permissions", "hooks", "mcp", "plugin", "agents", "rewriter"}
OWN_NOTICE = "개인 공간에서는 쓸 수 없는 명령입니다."


def is_company_member(msg: dict) -> bool:
    """기업용 회사의 직원이 보낸 글인가. 관리자 · 주인 · 기업용이 아닌 팀의 팀원은 False."""
    meta = msg.get("metadata")
    return isinstance(meta, dict) and meta.get(ROLE_KEY) == "member" and msg.get("subtype") != "external"


def is_guest(msg: dict, project: str) -> bool:
    """비밀값까지 닫은 방(read_guard strict)에 주인 아닌 사람이 쓴 글인가 — 기업용이 아닌 팀은 sender_role 이 없어 글쓴이로 가린다.

    막이는 비서만 가둔다. 데몬이 직접 처리하는 명령(로그인 · /restart · /do · BP 적용 …)은 막이 밖에서 돌기 때문에 따로 막는다."""
    from daemon import read_guard
    if msg.get("subtype") == "external" or msg.get("from_user_id") in (None, msg.get("user_id")):
        return False
    try:
        return read_guard.strict(project)
    except (read_guard.ReadGuardError, OSError):
        return True


def strict_files(msg: dict, project: str) -> bool:
    """이 글의 첨부를 공개된 주소에서만 받을 것인가 — 직원이 쓴 글이거나 직원이 들어와 있는 방. 내려받는 것은 막이 밖에서 도는 데몬이다."""
    from daemon import globals as g, read_guard
    try:
        return g.MEMBER_SPACE or is_company_member(msg) or read_guard.guarded(project)
    except (read_guard.ReadGuardError, OSError):
        return True


STAFF_SEEN = "staff_seen"   # 홈포탈도 이 이름을 읽는다(home-portal.js isolateHtml)


def note_staff() -> None:
    """이 맥에 직원이 글을 쓴 적이 있다고 적어 둔다 — 홈포탈이 그때부터 HTML 문서를 주인의 로그인과 떼어 놓고 연다.

    직원은 비서에게 「이런 HTML 을 만들어 줘」 라고 할 수 있고, 주인이 그 문서를 「웹에서 보기」 로 열면 안의 스크립트가
    포탈 주소에서 주인으로 돈다. 직원이 없는 맥은 이 파일이 없으므로 지금과 똑같다(목업이 저장소 · 유튜브를 쓴다)."""
    from daemon import globals as g
    try:
        mark = g.DAEMON_DIR / STAFF_SEEN
        if not mark.exists():
            mark.touch()
    except OSError as e:
        g.logger.warning(f"[member-gate] could not write {STAFF_SEEN}: {e}")


def own_space_notice(text: str) -> str | None:
    """개인 공간에서 막힌 명령이면 돌려줄 안내. 회사 클로드의 로그인과 이 프로세스 자체를 건드리는 것만 막는다."""
    from daemon import bp, relogin
    if relogin.is_login_trigger(text):
        return LOGIN_NOTICE
    if bp.is_bp_task(text):
        return OWN_NOTICE
    m = _CMD_RE.match(text.strip())
    name = m.group(1).lower() if m else ""
    return OWN_NOTICE if name in _OWN_BLOCKED or name.startswith(("restart", "manager", "rewriter", "advisor")) else None


GUEST_LOGIN_NOTICE = "클로드 로그인은 이 방의 주인만 할 수 있습니다. 비서가 답하지 않으면 주인에게 알려 주세요."
GUEST_NOTICE = "이 명령은 이 방의 주인만 쓸 수 있습니다. 필요하면 주인에게 부탁해 주세요."


def guest_notice(text: str) -> str | None:
    """초대된 사람에게 막힌 명령이면 돌려줄 안내. 막이 밖에서 도는 것만 막는다 — 이 방의 /reset · /status 는 그대로 된다."""
    from daemon.checkup_trigger import is_checkup_trigger
    notice = own_space_notice(text)
    if notice is None and is_checkup_trigger(text):   # 검진은 이 계정의 30일 대화를 훑는다
        notice = OWN_NOTICE
    return GUEST_LOGIN_NOTICE if notice == LOGIN_NOTICE else GUEST_NOTICE if notice else None


def blocked_notice(text: str) -> str | None:
    """직원에게 막힌 명령이면 돌려줄 안내, 평범한 글이면 None."""
    from daemon import bp, relogin
    from daemon.checkup_trigger import is_checkup_trigger
    if relogin.is_login_trigger(text):
        return LOGIN_NOTICE
    if bp.is_bp_task(text) or is_checkup_trigger(text):   # 검진은 이 계정의 30일 대화를 훑는다
        return COMMAND_NOTICE
    m = _CMD_RE.match(text.strip())
    if not m:
        return None
    name = m.group(1).lower()
    return COMMAND_NOTICE if name in _BLOCKED or name.startswith(_PREFIXES) else None
