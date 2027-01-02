"""Claude 재로그인 셀프서비스 엔진 (macOS 전용).

토큰 만료/로그아웃으로 데몬이 401을 맞으면, 채팅 파이프는 살아있다는 점을 이용해
`claude auth login`을 데몬 자식 프로세스(pty)로 띄우고, 인증 URL을 채팅으로 안내한 뒤
유저가 붙여넣은 코드를 로그인 프로세스 stdin에 주입한다.

핵심 원칙 (과거 사고 반영):
- 기존 credentials/Keychain 을 읽거나 지우거나 고치지 않는다. 정식 `claude auth login`
  플로우만 실행한다 (2026-06-20 사고 원칙: daemon-never-touch-credentials).
- URL/코드는 제어문자를 정제한다 (과거 \r 사고).
- 코드는 검증 즉시 메모리에서 소거하고, 로그에 절대 남기지 않는다.

의존성: 표준 라이브러리 pty만 사용 (pexpect 불필요). macOS 전용 1차 릴리스.
Windows(NSSM/jenn)는 pty 미지원 → 기존 수동 방식 유지.

상태머신: idle → pending_url → waiting_code → verifying → done/failed
"""

import os
import re
import pty
import time
import select
import signal
import threading

import daemon.globals as g
from daemon.globals import config, logger, CLAUDE_CMD
from daemon.api import api_request
from daemon.limits import account_policy


# ── 상수 ────────────────────────────────────────────────────────
SESSION_TTL_SEC = 600            # 10분 내 코드 미수신 시 폐기
URL_CAPTURE_TIMEOUT_SEC = 45     # login 프로세스 기동 후 URL 캡처 대기
VERIFY_TIMEOUT_SEC = 60          # 코드 주입 후 성공/실패 판정 대기

# OAuth 인증 URL: claude.ai / claude.com / console.anthropic.com 계열 모두 허용
_URL_RE = re.compile(r"https?://[^\s\x00-\x1f\"']+")
# 유저가 붙여넣는 코드: <code>#<state> (state는 URL의 state와 대조)
CODE_RE = re.compile(r"^[A-Za-z0-9_\-]{20,}#[A-Za-z0-9_\-]{8,}$")
# URL 안의 state 파라미터
_STATE_RE = re.compile(r"[?&]state=([^&\s]+)")

# 온보딩(테마 선택 등) 화면으로 추정되는 마커 — URL 전에 나오면 Enter로 진행
_ONBOARD_MARKERS = ("choose", "theme", "select", "text style", "press enter", "dark mode", "light mode")


def _norm_dir(d) -> str:
    """CLAUDE_CONFIG_DIR 비교용 정규화 ("" = 기본 ~/.claude)."""
    return os.path.expanduser(d).rstrip("/") if d else ""


def expected_email(config_dir: str = None) -> str | None:
    """이 폴더(자리)에 로그인돼야 할 계정 이메일. config.json 의 claude_seats 에 {"config_dir", "email"} 이 있는
    머신(Sean 맥미니)만 값이 있고, 고객 머신은 늘 None 이라 동작이 그대로다.
    2026-10-30: 「재로그인」이 지금 자리(claude2)에 로그인할 때 승인 브라우저가 sean@vibement.kr 이라 claude2 자리가
    조용히 다른 계정이 됐다 → 로그인 화면에 맞는 계정을 미리 채우고(--email), 끝나면 대조한다."""
    try:
        from daemon.limits import _live_seat_settings
        _, seats = _live_seat_settings()
    except Exception:
        return None
    want = _norm_dir(config_dir)
    for spec in (seats or {}).values():
        if isinstance(spec, dict) and spec.get("email") and _norm_dir(spec.get("config_dir")) == want:
            return spec["email"]
    # 자리가 없으면 accounts.<라벨>.email (2026-11-18 카드 823 — 고객 맥의 팀원 폴더에 값이 생긴다. 없으면 None 그대로)
    pol = account_policy(config_dir)
    return pol.get("email") if pol else None


def terminal_login_notice(policy: dict, expired: bool = True) -> str:
    """카드 823 ③ — 터미널 전용 폴더(팀원 방)의 로그인 안내. 채팅 재로그인 링크 대신 본인이 터미널에서 로그인하라는 문안.

    `_trigger_relogin`(만료 감지)과 worker 의 명시 트리거(「로그인」 입력)가 같은 문안을 쓴다 — 두 곳이 따로 쓰면 어긋난다.
    명령은 petervoice-biz compliance §7-4 판정 ② 「로그인 방법」 줄과 같다."""
    folder = policy.get("config_dir") or os.path.expanduser("~/.claude")
    email = policy.get("email")
    who = f"**{email}** 전용 계정으로" if email else "이 방 전용 계정으로"
    head = ("⚠️ 이 방의 Claude 로그인이 만료되었습니다.\n" if expired
            else "ℹ️ 이 방의 Claude 로그인은 채팅에서 하지 않습니다.\n")
    return (
        head +
        f"이 방은 {who} 돌기 때문에 채팅 재로그인을 쓰지 않습니다. **본인이** 이 맥의 터미널(또는 화면공유)에서 아래를 실행하고 "
        "**본인 브라우저**에서 로그인해 주세요.\n"
        f"`CLAUDE_CONFIG_DIR={folder} claude auth login`\n"
        "끝나면 이 방에 다시 말을 걸어 주세요. 다른 분 계정으로 로그인하면 이 방의 대화가 그분 사용량으로 돕니다."
    )


def _logged_in_email(config_dir: str = None) -> str | None:
    """이 폴더에 지금 로그인된 계정 이메일 (`claude auth status` JSON → 실패 시 .claude.json). 자격증명은 읽지 않는다."""
    import json
    import subprocess
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CONFIG_DIR")}
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(config_dir)
    try:
        r = subprocess.run([CLAUDE_CMD, "auth", "status"], capture_output=True, text=True, timeout=15, env=env)
        email = (json.loads(r.stdout or "{}") or {}).get("email")
        if email:
            return email
    except Exception:
        pass
    path = os.path.join(_norm_dir(config_dir), ".claude.json") if config_dir else os.path.expanduser("~/.claude.json")
    try:
        with open(path, encoding="utf-8") as f:
            return ((json.load(f) or {}).get("oauthAccount") or {}).get("emailAddress")
    except Exception:
        return None


def _sanitize(s: str) -> str:
    """제어문자(\r \x1b 등) 제거. URL/코드 정제 필수 (과거 \r 사고)."""
    # OSC 시퀀스(터미널 하이퍼링크 ESC]8;;URL ST …)를 먼저 통째로 제거한다.
    # 아래 CSI 제거만 하면 ESC 만 빠지고 "]8;;<URL>" 이 본문에 남아 보이는 URL 과
    # 붙어버린다 → 링크가 두 번 이어진 깨진 URL 이 고객에게 그대로 나갔다
    # (2026-09-21 신세호 님: 이 링크로 재로그인 7회 연속 실패).
    s = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", s)
    # 아직 끝나지 않은(잘려 들어온) OSC 꼬리도 버린다 — pty 는 조각으로 읽힌다
    s = re.sub(r"\x1b\][^\x07\x1b]*$", "", s)
    # ANSI escape 시퀀스 제거
    s = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", s)
    # 그 외 제어문자 제거
    s = "".join(ch for ch in s if ch == "\n" or (ord(ch) >= 0x20 and ord(ch) != 0x7f))
    return s.strip()


def _trim_url(cand: str) -> str:
    """캡처한 URL 에서 뒤에 붙은 잔재를 잘라낸다 (2차 방어).

    _sanitize 가 놓친 OSC 잔재(`]8;;`)나, 같은 URL 이 한 번 더 이어붙은 경우를
    자른다. 고객은 이 문자열을 그대로 브라우저에 붙여넣으므로 한 글자라도 더
    붙으면 인증이 실패한다."""
    for marker in ("\x1b]", "]8;;", "]8;"):
        i = cand.find(marker)
        if i > 0:
            cand = cand[:i]
    # 같은 URL 이 한 번 더 이어붙은 경우만 자른다. "http" 문자열이 아니라 스킴
    # 패턴으로 찾아야 한다 — redirect_uri 안의 https%3A%2F%2F 는 잘라내면 안 된다.
    m2 = re.search(r"https?://", cand[4:])
    if m2:
        cand = cand[:4 + m2.start()]
    return cand.rstrip(").,")


# 로그인 트리거 — 공백·대소문자·문장부호를 무시하고 매칭. 클로드를 가리키는 것이 분명한 말만 바로 링크를 띄운다.
_LOGIN_TRIGGERS = {
    "재로그인", "리로그인", "relogin", "/relogin", "/login",
    "클로드로그인", "클로드재로그인", "클로드연결", "클로드계정연결",
    "클로드로그인해줘", "재로그인해줘", "클로드인증",
    "claude로그인", "claudelogin",
}
# 클로드를 가리키는지 알 수 없는 말 — 다른 사이트 이야기 중에도 나온다(2026-12-30 숨고 로그인 이야기 중 「로그인?」 에
# 「인증이 만료되었습니다」 가 나가 그 유저는 피터보이스를 못 쓰는 줄 알았다). 평소 대화로 넘긴다:
# 로그인이 정말 끝났으면 그 턴이 인증 오류로 끝나 링크가 나가고(claude_runner._trigger_relogin), 멀쩡하면 비서가 맥락대로 답한다.
_VAGUE_LOGIN_WORDS = {"로그인", "login", "로그인해줘", "로그인하기", "연결", "계정연결", "인증"}


def _login_word(text: str) -> str:
    return re.sub("[\\s\u200b]+", "", text or "").strip().lower().rstrip(".!?~,")


def is_login_trigger(text: str) -> bool:
    """유저 입력이 분명한 클로드 로그인 시작 요청인지. 공백/대소문자/끝문장부호 무시."""
    return _login_word(text) in _LOGIN_TRIGGERS


def is_vague_login_word(text: str) -> bool:
    """「로그인」「연결」「인증」처럼 클로드 이야기인지 알 수 없는 한 단어인지."""
    return _login_word(text) in _VAGUE_LOGIN_WORDS


def with_login_hint(text: str) -> str:
    """애매한 말을 비서에게 넘길 때 붙이는 안내 — 정말 클로드 계정을 바꾸려던 유저가 길을 잃지 않게."""
    return (f"{text}\n\n(시스템 안내: 앞 대화의 맥락대로 답하세요. "
            "유저가 클로드 계정을 바꾸거나 다시 연결하려는 뜻일 때만 「클로드 로그인」 이라고 입력하면 링크가 온다고 알려 주세요.)")


def extract_code(text: str) -> str | None:
    """붙여넣은 텍스트에서 재로그인 코드(<code>#<state>)만 추출.

    Claude 인증 코드 화면이 코드 뒤에 OAuth URL 을 바로 붙여서 보여주므로
    (예: `abc#state` + `https://claude.com/...`) 유저가 통째로 붙여넣기 쉽다.
    https:// 이후를 잘라내고 코드만 뽑는다. 코드/state 문자는 모두 영숫자라
    URL 의 `://` (콜론) 을 유일한 경계로 삼는다. 못 찾으면 None."""
    if not text:
        return None
    s = _sanitize(text)
    m = re.search(r"https?://", s)
    if m:
        s = s[:m.start()].strip()
    if CODE_RE.match(s):
        return s
    # 코드 앞뒤에 다른 텍스트가 섞여도 패턴을 중간에서 찾아본다
    m2 = re.search(r"[A-Za-z0-9_\-]{20,}#[A-Za-z0-9_\-]{8,}", s)
    return m2.group(0) if m2 else None


# 「인자를 안 줬다」와 「None 을 줬다」를 가른다 — 흐름 스레드가 쥔 값의 None(기본 폴더 · 기대 계정 없음)은 정상 값이라,
# None 일 때 세션 칸으로 되돌아가면 그 사이 바뀐 새 세션의 값을 읽는다.
_UNSET = object()


class _Proc:
    """로그인 프로세스 하나(pid + pty master fd). 그 프로세스를 띄운 흐름 스레드만 쥔다 — 거두기·닫기는 한 번씩만.

    전에는 pid/fd 를 세션 칸(self._pid/_fd)에서 읽어 끝냈다. 세션은 모듈에 하나뿐이라, 취소 뒤 새 로그인이 뜨면
    옛 스레드가 새 로그인의 프로세스를 끝낼 수 있었다 → 스레드가 자기 것을 직접 쥔다."""

    def __init__(self, pid: int, fd: int):
        self.pid, self.fd = pid, fd

    def wait(self, timeout: float):
        """끝나기를 기다려 종료 코드를 돌려준다. 시간 안에 안 끝나면 None."""
        if self.pid is None:
            return None
        deadline = time.time() + timeout
        while True:
            try:
                wpid, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                self.pid = None
                return 0
            if wpid:
                self.pid = None
                return os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else 0
            if time.time() >= deadline:
                return None
            time.sleep(0.2)

    def close(self):
        """아직 살아 있으면 끝내고(SIGTERM → 3초 → SIGKILL) 거둔 뒤 pty 를 닫는다. 여러 번 불러도 된다."""
        if self.pid is not None:
            for sig, grace in ((signal.SIGTERM, 3), (signal.SIGKILL, 2)):
                try:
                    os.kill(self.pid, sig)
                except OSError:
                    pass
                if self.wait(grace) is not None or self.pid is None:
                    break
            self.pid = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


class _Flow:
    """흐름 스레드 하나가 시작할 때 쥐는 자기 세션의 값(세대 · 알릴 곳 · 계정 폴더).

    결과를 알릴 때 세션 칸(self._on_event · self.project …)을 다시 읽으면, 그 사이 취소되거나 새 로그인이
    시작됐을 때 남의 세션 값으로 알리게 된다(설정 화면의 성공이 채팅으로 가는 등) → 시작할 때 복사해 둔다."""

    def __init__(self, gen, on_event, project, config_dir, expected_email, code_event, expired=True):
        self.gen, self.on_event, self.project = gen, on_event, project
        self.config_dir, self.expected_email, self.code_event = config_dir, expected_email, code_event
        self.expired = expired
        self.url = None


class ReloginSession:
    """유저당 1개의 재로그인 세션. 데몬은 단일 유저를 서비스하므로 모듈 싱글턴."""

    def __init__(self):
        self.lock = threading.Lock()
        # 세션 세대. 새 로그인을 시작하거나 취소할 때마다 올린다 — 옛 흐름 스레드는 자기 세대가 아니면
        # 상태·결과를 쓰지 않고 자기 프로세스만 정리하고 끝난다(2026-12-19 설정 화면 「취소 → 다시 시작」 멈춤).
        self._gen = 0
        self.reset()

    def reset(self):
        self.state = "idle"            # idle|pending_url|waiting_code|verifying|done|failed
        self.project = None            # 안내/결과를 보낼 채팅 프로젝트
        self.url = None                # 캡처한 인증 URL
        self.oauth_state = None        # URL의 state 파라미터 (코드 대조용)
        self.started_at = 0.0
        self.error = None
        self._pid = None               # login 프로세스 pid
        self._fd = None                # pty master fd
        self._thread = None
        self._code_event = threading.Event()   # submit_code 가 set
        self._code_value = None                 # 주입할 코드 (일시 보관, 사용 후 즉시 소거)
        self._on_event = None                   # 설정 UI 모드 콜백 (None=채팅 모드)
        self._config_dir = None                 # 로그인 대상 계정의 CLAUDE_CONFIG_DIR (default=None)
        self._expected_email = None             # 그 자리에 로그인돼야 할 계정 (claude_seats 가 있는 머신만)
        self._expired = True                    # 인증 만료로 시작했나 (False = 유저가 입력해 시작 — 지금 로그인은 살아 있을 수 있다)

    # ── 채팅 안내 ────────────────────────────────────────────
    def _reply(self, text: str, project: str = None):
        api_key = config.get("api_key", "")
        if not api_key:
            return
        try:
            api_request(api_key, "POST", "/api/bot/reply", {
                "text": text,
                "project": project or self.project or "general",
                "is_final": True,
            })
        except Exception as e:
            logger.warning(f"[relogin] reply failed: {e}")

    # ── 상태 조회 ────────────────────────────────────────────
    def is_pending(self) -> bool:
        """코드 입력을 기다리는 중인가? (worker 가 코드 가로채기 여부 판단)"""
        with self.lock:
            if self.state != "waiting_code":
                return False
            if time.time() - self.started_at > SESSION_TTL_SEC:
                return False
            return True

    def in_progress(self, project: str) -> bool:
        with self.lock:
            return (self.state in ("pending_url", "waiting_code", "verifying") and not self._on_event
                    and self.project == project and time.time() - self.started_at <= SESSION_TTL_SEC)

    def status(self) -> dict:
        with self.lock:
            return {"state": self.state, "url": self.url, "project": self.project, "error": self.error,
                    # 누가 띄운 세션인가 — 설정 화면(on_event 있음) vs 채팅. 설정 브리지가 자기 세션만 취소·대조한다
                    "mode": "settings" if self._on_event else "chat"}

    # ── 이벤트 발행 (채팅 vs 설정UI 라우팅) ────────────────────
    # on_event 콜백이 설정되면 설정 UI 모드(URL/결과를 콜백으로) — 채팅에는 안 보냄.
    # 없으면 기존 채팅 모드(카나리 검증 완료) 그대로.
    def _publish_url(self, flow: "_Flow" = None):
        on_event = flow.on_event if flow else self._on_event
        url = flow.url if flow else self.url
        if on_event:
            try:
                on_event({"type": "url_ready", "url": url})
            except Exception as e:
                logger.warning(f"[relogin] on_event(url) failed: {e}")
        else:
            self._reply(self._url_message(url, flow.expected_email if flow else self._expected_email,
                                          flow.expired if flow else self._expired),
                        flow.project if flow else None)

    def _publish_result(self, ok: bool, warning: str = None, flow: "_Flow" = None, timed_out: bool = False):
        on_event = flow.on_event if flow else self._on_event
        project = flow.project if flow else None
        if ok:
            # 재로그인 직후 배너를 새 계정 값으로 즉시 갱신하고, 한도 쿨다운도 재판정한다
            # (다른 계정으로 갈아탔을 때 "배너는 새 계정인데 채팅은 막힘" 방지). API 프로브라 1초 내.
            def _refresh():
                try:
                    from daemon.heartbeat import collect_and_store_usage  # 순환 import 회피
                    collect_and_store_usage()
                except Exception as e:
                    logger.warning(f"[relogin] usage refresh after login failed: {e}")
            threading.Thread(target=_refresh, daemon=True, name="usage-after-login").start()
        if on_event:
            try:
                on_event({"type": "done" if ok else "failed", **({"warning": warning} if warning else {})})
            except Exception as e:
                logger.warning(f"[relogin] on_event(result) failed: {e}")
            if warning:   # 설정 화면은 결과 상태만 받는다 — 계정이 엇갈린 건 채팅으로도 알린다
                self._reply(warning, project)
        else:
            self._reply(
                warning if ok and warning else
                "✅ 재로그인 완료! 이제 정상적으로 사용하실 수 있어요." if ok else
                "로그인 링크의 10분이 지나 닫았어요. 쓰던 클로드 로그인은 바뀌지 않았습니다. "
                "다시 하려면 '클로드 로그인' 이라고 입력해 주세요." if timed_out and not (flow.expired if flow else self._expired) else
                "❌ 재로그인에 실패했어요. 코드가 정확한지 확인 후, '클로드 로그인' 이라고 입력해 다시 시도해 주세요.",
                project,
            )

    # ── 시작 ─────────────────────────────────────────────────
    def start(self, project: str, config_dir: str = None, on_event=None, expired: bool = True) -> dict:
        """재로그인 플로우 시작. 이미 진행 중이면 현재 상태를 반환(재안내).
        expired: 인증 만료를 확인하고 부르는 것인가. 유저가 입력해 시작한 것이면 False — 안내문이 「만료」 라고 말하지 않는다.
        on_event: 설정 UI 모드용 콜백. 지정 시 URL/결과를 채팅 대신 콜백으로 전달."""
        # 카드 823 가드(2026-11-18): 터미널 전용 폴더는 어느 경로(본 턴·명시 트리거·설정 화면·앞으로 생길 호출처)로 와도
        # pty 를 띄우지 않는다. 안내문은 호출처가 보낸다 — 여기서는 거절 사실만 돌려주고 로그 1줄.
        pol = account_policy(config_dir)
        if pol and pol.get("relogin") == "terminal":
            logger.warning(f"[relogin] start refused: {_norm_dir(config_dir)} is terminal-only (account {pol['label']}, project={project})")
            return {"state": "terminal_only", "label": pol["label"], "started": False}
        with self.lock:
            active = self.state in ("pending_url", "waiting_code", "verifying")
            fresh = time.time() - self.started_at <= SESSION_TTL_SEC
            if active and fresh:
                # 이미 진행 중 — 채팅 모드면 URL 재안내, 설정 모드면 상태만 반환
                if not on_event:
                    if self.state == "waiting_code" and self.url:
                        self._reply(self._url_message(), project)
                    else:
                        self._reply("재로그인을 준비하고 있어요. 잠시만요...", project)
                return {"state": self.state, "already": True, "url": self.url}

            # 새 세션 시작 — 옛 세션(끝났거나 10분을 넘긴 것)의 스레드가 남아 있으면 깨워 스스로 정리하게 한다
            self._abandon_locked()
            self.reset()
            self._gen += 1
            self.state = "pending_url"
            self.project = project
            self._config_dir = config_dir
            self._expected_email = expected_email(config_dir)
            self._on_event = on_event
            self._expired = expired
            self.started_at = time.time()
            self._thread = threading.Thread(
                target=self._run_flow, args=(config_dir, self._gen), daemon=True, name="relogin-flow"
            )
            self._thread.start()
            return {"state": self.state, "started": True}

    # ── 취소 ─────────────────────────────────────────────────
    def cancel(self, settings_only: bool = False, chat_notice: str = None) -> dict:
        """진행 중인 로그인을 끝낸다 — 「실패」를 채팅·DB 어디에도 알리지 않는다.

        settings_only=True 면 설정 화면이 띄운 세션만 끝낸다(채팅 재로그인은 그대로 둔다).
        chat_notice: 끝낸 것이 채팅 재로그인이면 그 채팅에 보낼 한 줄(그 채팅의 링크는 이제 못 쓴다).
        로그인 프로세스는 그것을 띄운 스레드가 세대가 바뀐 것을 보고 스스로 끝낸다(1초 안)."""
        with self.lock:
            if self.state not in ("pending_url", "waiting_code", "verifying"):
                return {"cancelled": False, "state": self.state}
            if settings_only and not self._on_event:
                return {"cancelled": False, "state": self.state}
            was_chat, project = not self._on_event, self.project
            self._gen += 1
            self._abandon_locked()
            self.reset()
        if was_chat and chat_notice and project:
            # 부르는 쪽(메인 루프 폴링)을 통신으로 붙잡지 않는다
            threading.Thread(target=self._reply, args=(chat_notice, project), daemon=True,
                             name="relogin-cancel-notice").start()
        return {"cancelled": True, "mode": "chat" if was_chat else "settings"}

    def _abandon_locked(self):
        """lock 보유 상태에서 호출(세대는 호출자가 올린다). 코드를 기다리는 흐름 스레드를 깨운다.
        여기서 프로세스에 신호를 보내지 않는다 — pid 는 스레드가 거둔 뒤 재사용될 수 있고, 스레드는 깨어나거나
        다음 select(≤1초)에서 세대가 바뀐 것을 보고 자기 프로세스를 직접 끝낸다(_spawn_and_capture_url 의 finally)."""
        self._code_value = None
        self._code_event.set()

    # ── 코드 제출 ────────────────────────────────────────────
    def submit_code(self, code: str) -> dict:
        """유저가 붙여넣은 코드를 검증 후 로그인 프로세스에 주입.
        코드 뒤에 붙는 OAuth URL 은 extract_code 가 잘라낸다."""
        code = extract_code(code)
        with self.lock:
            if self.state != "waiting_code":
                return {"ok": False, "reason": "no_pending"}
            if time.time() - self.started_at > SESSION_TTL_SEC:
                self._fail_locked("timeout")
                return {"ok": False, "reason": "timeout"}
            if not code or not CODE_RE.match(code):
                return {"ok": False, "reason": "bad_format"}
            # 참고: 코드의 `#뒷부분`은 URL 의 state= 파라미터와 값이 달라서
            # (Claude 코드 화면이 돌려주는 값 ≠ authorize URL state) 사전 대조는 하지 않는다.
            # 실제 state/PKCE 검증은 claude auth login 프로세스가 서버측에서 수행하므로,
            # 잘못된 코드는 로그인 자체가 실패로 판정된다. (2026-07-08 오탐 제거)
            if self.oauth_state and "#" in code:
                code_state = code.rsplit("#", 1)[1]
                if code_state != self.oauth_state:
                    logger.info("[relogin] code state differs from URL state (expected; letting CLI verify)")
            # 코드는 로그에 남기지 않는다
            self._code_value = code
            self.state = "verifying"
            self._code_event.set()
            return {"ok": True}

    # ── 내부: 로그인 플로우 ─────────────────────────────────
    def _url_message(self, url: str = None, expected=_UNSET, expired: bool = None) -> str:
        url = url or self.url
        if expired is None:
            expired = self._expired
        if expected is _UNSET:
            expected = self._expected_email
        who = (f"**{expected}** 계정으로 로그인해 주세요 (이 칸은 그 계정용입니다. "
               "브라우저가 다른 계정으로 로그인돼 있으면 먼저 바꿔 주세요):\n") if expected else \
            "본인 Claude 계정으로 로그인해 주세요:\n"
        return (
            ("⚠️ Claude 인증이 만료되었습니다. 재로그인이 필요해요.\n\n" if expired else
             "클로드 로그인 링크입니다.\n\n") +
            "1) 아래 링크를 눌러 " + who +
            f"{url}\n\n"
            "2) 로그인 후 나오는 코드를 이 채팅에 그대로 붙여넣어 주세요.\n"
            "(10분 안에 붙여넣지 않으면 만료됩니다. 다시 하려면 '클로드 로그인' 이라고 입력하세요.)"
        )

    def _run_flow(self, config_dir: str = None, gen: int = None):
        # 이 세션의 값 — 취소되면 reset 이 비우거나 새 세션 것으로 바뀌므로 맨 앞에서 쥐어 둔다(예외로 끝날 때도 이 값으로 알린다)
        with self.lock:
            if gen is None:
                gen = self._gen
            if self._gen != gen:
                return   # 뜨기도 전에 취소됨 — 프로세스를 띄우지 않는다
            flow = _Flow(gen, self._on_event, self.project, self._config_dir, self._expected_email, self._code_event, self._expired)
        try:
            self._spawn_and_capture_url(config_dir, gen, flow)
        except Exception as e:
            logger.error(f"[relogin] flow error: {e}", exc_info=True)
            # 전에는 여기서 상태만 failed 로 두고 알리지 않아, 설정 화면이 「준비 중」에 멈췄다
            if self._fail_if_current(gen, f"internal: {e}"):
                self._publish_result(False, flow=flow)

    # ── 세대 대조 (취소됐거나 새 로그인으로 바뀐 옛 스레드를 가려낸다) ──
    def _fail_if_current(self, gen: int, reason: str) -> bool:
        """아직 이 스레드의 세션이면 failed 로 표시하고 True. 아니면 아무것도 쓰지 않고 False(알리지도 않는다)."""
        with self.lock:
            if self._gen != gen:
                return False
            self._fail_locked(reason)
            return True

    def _detach(self, gen: int):
        """프로세스를 거두기 전에 세션 칸의 pid/fd(표시용)를 비운다 — 거둔 pid 가 세션에 남아 있지 않게."""
        with self.lock:
            if self._gen == gen:
                self._pid, self._fd = None, None

    def _spawn_and_capture_url(self, config_dir: str = None, gen: int = None, flow: "_Flow" = None):
        if flow is None:
            with self.lock:
                if gen is None:
                    gen = self._gen
                flow = _Flow(gen, self._on_event, self.project, self._config_dir, self._expected_email, self._code_event, self._expired)
        gen = flow.gen
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        env["LANG"] = "en_US.UTF-8"
        if config_dir:
            env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(config_dir)

        pid, fd = pty.fork()
        if pid == 0:
            # child: exec claude auth login
            try:
                os.execvpe(CLAUDE_CMD, [CLAUDE_CMD, "auth", "login", "--claudeai",
                                        *(["--email", flow.expected_email] if flow.expected_email else [])], env)
            except Exception:
                os._exit(127)

        # parent
        proc = _Proc(pid, fd)
        with self.lock:
            current = self._gen == gen
            if current:
                self._pid, self._fd = pid, fd
        try:
            if current:
                self._capture_and_verify(proc, flow)
        finally:
            # 어느 길로 끝나든(성공·실패·취소·예외) 로그인 프로세스와 pty 를 남기지 않는다
            self._detach(gen)
            proc.close()

    def _capture_and_verify(self, proc: "_Proc", flow: "_Flow"):
        fd, gen = proc.fd, flow.gen
        buf = ""
        url = None
        enter_sent = 0
        last_data = time.time()
        deadline = time.time() + URL_CAPTURE_TIMEOUT_SEC
        while time.time() < deadline:
            if self._gen != gen:
                return   # 취소됨
            try:
                r, _, _ = select.select([fd], [], [], 0.5)
            except (OSError, ValueError):
                break
            got_data = eof = False
            if fd in r:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    chunk = b""
                if chunk:
                    buf += chunk.decode("utf-8", errors="replace")
                    got_data, last_data = True, time.time()
                else:
                    eof = True
            clean = _sanitize(buf)
            # URL 캡처. pty 는 조각으로 읽힌다(CLI 가 1024바이트씩 쓴다) — 버퍼 끝에서 끝나는 URL 은 잘린 조각일 수 있어
            # 뒤에 글자가 붙거나, 1.5초 조용하거나, 출력이 끝날 때까지 기다린다. (2026-10-30: --email 로 URL 이 길어지자
            # 첫 조각이 login_hint=claude2% 에서 끊겨 깨진 링크를 잡았다. 그전엔 URL 이 첫 조각에 겨우 들어가 드러나지 않았다)
            for m in _URL_RE.finditer(clean):
                cand = _trim_url(m.group(0))
                low = cand.lower()
                if ("oauth" in low or "authorize" in low or "/login" in low
                        or "code=" in low or "claude.ai" in low or "claude.com" in low):
                    if m.end() < len(clean) or eof or time.time() - last_data >= 1.5:
                        url = cand
                    break
            if url or eof:
                break
            # 온보딩 화면이면 Enter 진행 (URL 나올 때까지 최대 2회)
            low = clean.lower()
            if got_data and enter_sent < 2 and any(mk in low for mk in _ONBOARD_MARKERS):
                try:
                    os.write(fd, b"\r")
                except OSError:
                    pass
                enter_sent += 1
                time.sleep(0.5)

        if self._gen != gen:
            return
        if not url:
            logger.warning("[relogin] URL capture timed out")
            self._detach(gen)
            proc.close()
            if self._fail_if_current(gen, "url_capture_timeout"):
                self._publish_result(False, flow=flow)
            return

        oauth_state = None
        sm = _STATE_RE.search(url)
        if sm:
            oauth_state = sm.group(1)

        with self.lock:
            if self._gen != gen:
                return
            self.url = flow.url = url
            self.oauth_state = oauth_state
            self.state = "waiting_code"
            self.started_at = time.time()   # 코드 대기 TTL 리셋
        logger.info("[relogin] URL captured, waiting for code")
        self._publish_url(flow)

        # 코드 대기 → 주입 → 검증
        self._wait_and_verify(proc, flow)

    def _wait_and_verify(self, proc: "_Proc", flow: "_Flow"):
        fd, gen = proc.fd, flow.gen
        got = flow.code_event.wait(timeout=SESSION_TTL_SEC)
        if self._gen != gen:
            return   # 취소됨 — 알리지 않는다
        if not got:
            logger.info("[relogin] code wait timed out")
            self._detach(gen)
            proc.close()
            if self._fail_if_current(gen, "code_timeout"):
                self._publish_result(False, flow=flow, timed_out=True)
            return

        # 코드 주입 (사용 즉시 소거)
        with self.lock:
            if self._gen != gen:
                return
            code = self._code_value
            self._code_value = None
        if not code:
            self._fail_if_current(gen, "no_code")
            return
        try:
            os.write(fd, code.encode("utf-8") + b"\r")
        except OSError as e:
            logger.warning(f"[relogin] code inject failed: {e}")
            self._detach(gen)
            proc.close()
            if self._fail_if_current(gen, "inject_failed"):
                self._publish_result(False, flow=flow)
            return
        finally:
            code = None   # 지역 변수 소거

        # 성공/실패 판정
        buf = ""
        success = False
        deadline = time.time() + VERIFY_TIMEOUT_SEC
        while time.time() < deadline:
            if self._gen != gen:
                return
            try:
                r, _, _ = select.select([fd], [], [], 1.0)
            except (OSError, ValueError):
                break
            if fd in r:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf += _sanitize(chunk.decode("utf-8", errors="replace")).lower()
                if ("login successful" in buf or "logged in" in buf
                        or "successfully" in buf or "you are logged in" in buf):
                    success = True
                    break
                if "invalid" in buf or "error" in buf or "failed" in buf or "expired" in buf:
                    break

        # 프로세스 종료 대기
        self._detach(gen)
        exit_ok = proc.wait(10) == 0
        # claude auth status 로 최종 확인 (거짓보고 가능성 있으나 성공쪽 참고용)
        if not success and exit_ok:
            success = self._verify_status(flow.config_dir)

        if success:
            with self.lock:
                if self._gen != gen:
                    return
                self.state = "done"
            logger.info("[relogin] login successful")
            self._publish_result(True, self._account_warning(flow), flow=flow)
        elif self._fail_if_current(gen, "verify_failed"):
            logger.warning("[relogin] login verification failed")
            self._publish_result(False, flow=flow)

    def _account_warning(self, flow: "_Flow" = None) -> str | None:
        """기대 계정이 있는 자리면 들어온 계정을 대조해, 다르면 경고문. 토큰은 이미 저장됐으므로(자격증명은 건드리지 않는다)
        성공 대신 경고로 알린다 — 이 자리로 도는 대화가 다른 계정 몫을 쓰게 되기 때문."""
        want = flow.expected_email if flow else self._expected_email
        if not want:
            return None
        got = _logged_in_email(flow.config_dir if flow else self._config_dir)
        if not got or got.lower() == want.lower():
            return None
        logger.warning(f"[relogin] account mismatch: seat expects {want}, got {got}")
        return (f"⚠️ 로그인은 됐지만 **{got}** 계정이 들어왔어요. 이 칸은 **{want}** 용이라, 지금부터 이 칸으로 "
                f"도는 대화가 {got} 의 사용량을 씁니다.\n"
                f"브라우저를 {want} 로 바꾼 뒤 '재로그인' 이라고 입력해 다시 해 주세요.")

    def _verify_status(self, config_dir=_UNSET) -> bool:
        import subprocess
        try:
            env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
            # 로그인을 띄운 계정(config_dir)과 같은 곳을 확인해야 한다.
            # (없으면 default 계정 상태를 보고 오판정 — 멀티계정 버그)
            cfg = getattr(self, "_config_dir", None) if config_dir is _UNSET else config_dir
            if cfg:
                env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(cfg)
            r = subprocess.run(
                [CLAUDE_CMD, "auth", "status"],
                capture_output=True, text=True, timeout=15, env=env,
            )
            out = (r.stdout + r.stderr).lower()
            return "logged in" in out or "loggedin" in out or "authenticated" in out
        except Exception:
            return False

    def _fail_locked(self, reason: str):
        """lock 보유 상태에서 호출. 세션을 failed 로 표시하고 코드 소거."""
        self.state = "failed"
        self.error = reason
        self._code_value = None
        self._code_event.set()


# ── 모듈 싱글턴 + 헬퍼 ──────────────────────────────────────
_session = ReloginSession()


def start(project: str, config_dir: str = None, on_event=None, expired: bool = True) -> dict:
    return _session.start(project, config_dir, on_event=on_event, expired=expired)


def is_pending() -> bool:
    return _session.is_pending()


def in_progress(project: str) -> bool:
    """이 방에서 채팅 재로그인이 진행 중인가 — 그때는 「로그인」 한 단어도 클로드 이야기다(링크를 다시 보낸다)."""
    return _session.in_progress(project)


def submit_code(code: str) -> dict:
    return _session.submit_code(code)


def status() -> dict:
    return _session.status()


def cancel(settings_only: bool = False, chat_notice: str = None) -> dict:
    return _session.cancel(settings_only=settings_only, chat_notice=chat_notice)


def looks_like_code(text: str) -> bool:
    return extract_code(text) is not None
