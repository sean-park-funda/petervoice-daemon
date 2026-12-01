"""launchd 영역 고르기 (2026-12-01).

화면에 로그인한 OS 계정의 상주 작업은 `gui/<uid>` 영역에 산다 — 고객 맥 · 이 프로젝트의 지금까지 설치는 전부 이쪽이다.
화면에 한 번도 로그인하지 않는 계정(숨김 계정 · ssh 로만 쓰는 계정)에는 그 영역이 없고 `user/<uid>`(Background 세션)만 있다.
그런 계정에서 `launchctl bootstrap gui/<uid> …` 는 「Could not find domain」으로 실패해 포탈 · 터널 · 사이트가 하나도 안 뜬다.

규칙: `gui/<uid>` 가 있으면 그것(지금까지와 완전히 같다), 없을 때만 `user/<uid>`.
`user/<uid>` 에 올리는 등록 파일에는 `LimitLoadToSessionType = Background` 가 있어야 한다(없으면 `5: Input/output error` —
받는 맥 실측 2026-12-01). 화면 로그인 계정의 등록 파일에는 이 줄을 넣지 않는다(내용이 바뀌지 않게).
"""
import os
import subprocess
import time

_NO_GUI_CACHE_SEC = 30.0
_seen_gui: set[int] = set()            # 한 번이라도 화면 로그인 영역을 본 uid — 이 프로세스가 사는 동안 그대로 믿는다
_no_gui_at: dict[int, float] = {}      # 「없다」고 판정한 시각 — 잠깐만 기억한다


def _launchctl(*args: str) -> tuple[int, str]:
    r = subprocess.run(["launchctl", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
    return r.returncode, (r.stdout or "").strip()


def gui_available(uid: int | None = None) -> bool:
    """이 계정의 상주 작업을 화면 로그인 영역(gui/<uid>)에 올려도 되는가.

    「없다」는 두 가지가 **모두** 아니라고 할 때만: ① 이 프로세스의 세션이 Aqua 가 아니고(`launchctl managername`)
    ② `launchctl print gui/<uid>` 도 실패. 하나라도 맞거나 판정 자체를 못 하면 True — 지금까지의 동작을 따른다.
    화면 로그인 맥의 데몬은 LaunchAgent 라 Aqua 세션에서 돌므로, launchctl 한 번의 일시 오류로 「없다」가 되지 않는다
    (잘못 「없다」가 되면 등록 파일에 Background 줄이 박혀 다음 로그인 때 포탈 · 터널이 안 뜬다)."""
    uid = os.getuid() if uid is None else uid
    if uid in _seen_gui:
        return True
    now = time.time()
    if now - _no_gui_at.get(uid, 0) < _NO_GUI_CACHE_SEC:
        return False
    try:
        if uid == os.getuid() and _launchctl("managername")[1] == "Aqua":
            _seen_gui.add(uid)
            return True
        if _launchctl("print", f"gui/{uid}")[0] == 0:
            _seen_gui.add(uid)
            return True
    except Exception:  # noqa: BLE001 — launchctl 이 없거나 멈춤: 판정하지 못했다
        return True
    _no_gui_at[uid] = now
    return False


def domain() -> str:
    """이 계정의 상주 작업을 올릴 영역: `gui/<uid>` 또는 (화면 로그인이 없으면) `user/<uid>`."""
    uid = os.getuid()
    return f"gui/{uid}" if gui_available(uid) else f"user/{uid}"


def target(label: str) -> str:
    """`launchctl kickstart · print` 에 쓰는 서비스 이름: `<영역>/<라벨>`."""
    return f"{domain()}/{label}"


def with_session(plist: dict) -> dict:
    """등록 파일 내용에 세션 종류를 맞춘다 — 화면 로그인이 없는 계정에서만 `LimitLoadToSessionType = Background` 를 넣는다.
    화면 로그인 계정에서는 받은 dict 를 그대로 돌려준다(한 글자도 바뀌지 않는다)."""
    if not gui_available():
        plist["LimitLoadToSessionType"] = "Background"
    return plist


def reset_cache():
    """시험용."""
    _seen_gui.clear()
    _no_gui_at.clear()
