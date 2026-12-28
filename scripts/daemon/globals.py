"""Shared state for all daemon modules.

All global variables, locks, events, and paths are declared here.
Every other daemon module imports from this file — this module must NOT
import from any other daemon.* module (it is the lowest-level dependency).
"""

import os
import sys
import logging
import threading
import argparse
import shutil
import subprocess
import time
from pathlib import Path

# ─── Platform ────────────────────────────────────────────────────
IS_WINDOWS = os.name == "nt"

# ─── Build extended PATH including nvm/local bin ────────────────
def _extended_path() -> str:
    """Return PATH augmented with common non-standard CLI locations."""
    extra = []
    home = Path.home()
    # nvm: pick the highest installed node version
    nvm_dir = home / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        versions = sorted(nvm_dir.iterdir(), reverse=True)
        if versions:
            extra.append(str(versions[0] / "bin"))
    # local bin
    local_bin = home / ".local" / "bin"
    if local_bin.is_dir():
        extra.append(str(local_bin))
    current = os.environ.get("PATH", "")
    return ":".join(extra + [current]) if extra else current


# ─── Resolve claude CLI path ────────────────────────────────────
def _find_claude_cmd() -> str:
    # 1. config.json claude_path (set during onboarding or manual fix)
    try:
        import json
        _cfg_path = Path.home() / ".claude-daemon" / "config.json"
        _cfg = json.loads(_cfg_path.read_text()) if _cfg_path.exists() else {}
        _cp = _cfg.get("claude_path", "")
        if _cp and Path(_cp).exists():
            return _cp
    except Exception:
        pass
    # 2. which() with extended PATH
    found = shutil.which("claude", path=_extended_path())
    if found:
        return found
    # 3. Windows fallback
    if IS_WINDOWS:
        npm_claude = Path.home() / "AppData" / "Roaming" / "npm" / "claude.cmd"
        if npm_claude.exists():
            return str(npm_claude)
    return "claude"

CLAUDE_CMD = _find_claude_cmd()

# ─── Resolve codex CLI path ────────────────────────────────────
def _find_codex_cmd() -> str:
    found = shutil.which("codex", path=_extended_path())
    if found:
        return found
    if IS_WINDOWS:
        npm_codex = Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd"
        if npm_codex.exists():
            return str(npm_codex)
    return "codex"

CODEX_CMD = _find_codex_cmd()

# ─── Resolve gemini CLI path (제3 엔진, 2026-10-14) ─────────────
def _find_gemini_cmd() -> str:
    found = shutil.which("gemini", path=_extended_path())
    if found:
        return found
    if IS_WINDOWS:
        npm_gemini = Path.home() / "AppData" / "Roaming" / "npm" / "gemini.cmd"
        if npm_gemini.exists():
            return str(npm_gemini)
    return "gemini"

GEMINI_CMD = _find_gemini_cmd()

# ─── Gemini 가용성(설치+API 키) 감지 — 5분 캐시 ──────────────────
_gemini_avail_cache = {"ts": 0.0, "val": False}
def detect_gemini_available() -> bool:
    """gemini CLI 설치+키 여부. 설치=`gemini --version` 성공, 키=env/config 의 GEMINI_API_KEY."""
    now = time.time()
    if now - _gemini_avail_cache["ts"] < 300 and _gemini_avail_cache["ts"] > 0:
        return _gemini_avail_cache["val"]
    val = False
    try:
        r = subprocess.run([GEMINI_CMD, "--version"], capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            val = bool(os.environ.get("GEMINI_API_KEY") or config.get("gemini_api_key"))
    except Exception:
        val = False
    _gemini_avail_cache.update(ts=now, val=val)
    return val

# ─── Codex 가용성(설치+인증) 감지 — 5분 캐시 ────────────────────
# 웹 헤더가 이 값으로 Codex 모델 선택지를 활성/비활성("코덱스 미설치") 표시한다.
_codex_avail_cache = {"ts": 0.0, "val": False, "installed": False}
def detect_codex_available(seat_login=None) -> bool:
    """codex CLI 설치+인증 여부. 설치=`codex --version` 성공, 인증=~/.codex/auth.json 또는 config.openai_api_key.

    seat_login: 좌석 폴더(~/.codex-seats) 로그인을 보는 함수(codex_seats.any_logged_in). 기본 폴더에 로그인이 없는 맥(게임 맥)도
    좌석으로는 돌 수 있다. 이 모듈은 다른 daemon.* 를 import 하지 않으므로 부르는 쪽이 넘긴다. 좌석 판정은 캐시하지 않는다
    (파일 몇 개 확인이라 싸고, 좌석 로그인이 생기면 바로 보여야 한다)."""
    now = time.time()
    if now - _codex_avail_cache["ts"] < 300 and _codex_avail_cache["ts"] > 0:
        installed, authed = _codex_avail_cache["installed"], _codex_avail_cache["val"]
    else:
        installed, authed = False, False
        try:
            r = subprocess.run([CODEX_CMD, "--version"], capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                installed = True
                auth_json = Path.home() / ".codex" / "auth.json"
                authed = auth_json.exists() or bool(config.get("openai_api_key"))
        except Exception:
            installed, authed = False, False
        _codex_avail_cache.update(ts=now, val=authed, installed=installed)
    if authed or not installed or seat_login is None:
        return authed
    try:
        return bool(seat_login())
    except Exception:
        return False

# ─── Daemon version (git HEAD short) — heartbeat 로 리포트해 stale 고객 식별 ──
def _daemon_version() -> str:
    """데몬 레포의 현재 git HEAD short. 시작 시 1회 계산(재시작하면 갱신). 실패 시 'unknown'."""
    try:
        import subprocess
        d = Path(__file__).resolve().parent  # scripts/daemon/
        for _ in range(5):
            if (d / ".git").exists():
                r = subprocess.run(
                    ["git", "-C", str(d), "rev-parse", "--short", "HEAD"],
                    capture_output=True, text=True, timeout=5,
                )
                return r.stdout.strip() if r.returncode == 0 else "unknown"
            d = d.parent
    except Exception:
        pass
    return "unknown"

DAEMON_VERSION = _daemon_version()

# ─── Parse --config-dir before path setup ────────────────────────
_parser = argparse.ArgumentParser(add_help=False)
_parser.add_argument("--config-dir", default=None)
_args, _ = _parser.parse_known_args()
# 직원 개인 공간의 하위 프로세스인가 (2026-12-28, member_spaces.py) — 회사 데몬이 `--config-dir ~/.claude-daemon/members/<번호>` 로 띄운다
MEMBER_SPACE = bool(_args.config_dir) and os.environ.get("PV_MEMBER_SPACE") == "1"
member_env: dict[str, str] = {}   # 개인 공간: 본인이 등록한 비밀값. os.environ 에 넣지 않는다 — HOME · PATH 를 바꾸면 막이 밖에서 도는 이 프로세스가 속는다(syncers/secrets.py)

# ─── Paths ──────────────────────────────────────────────────────
DAEMON_DIR = Path(_args.config_dir) if _args.config_dir else Path.home() / ".claude-daemon"
CONFIG_PATH = DAEMON_DIR / "config.json"
SESSIONS_PATH = DAEMON_DIR / "sessions.json"
TASKS_PATH = DAEMON_DIR / "tasks.json"
LOG_PATH = DAEMON_DIR / "daemon.log"
PID_PATH = DAEMON_DIR / "daemon.pid"
PROMPTS_DIR = DAEMON_DIR / "prompts"
QUEUE_PATH = DAEMON_DIR / "queue.json"
PENDING_RESETS_PATH = DAEMON_DIR / "pending_resets.json"
DOWNLOADS_DIR = DAEMON_DIR / "downloads"
SECRETS_ENV_PATH = DAEMON_DIR / ".env.secrets"
MANAGER_STATE_PATH = DAEMON_DIR / "manager_state.json"
WORKFLOWS_DIR = DAEMON_DIR / "workflows"
DOCS_STATE_PATH = DAEMON_DIR / "docs_state.json"  # legacy, kept for cleanup
RESTART_TRIGGER_PATH = DAEMON_DIR / "restart_trigger.json"
CODEX_SESSIONS_PATH = DAEMON_DIR / "codex_sessions.json"
GEMINI_SESSIONS_PATH = DAEMON_DIR / "gemini_sessions.json"

# ─── Constants ──────────────────────────────────────────────────
MAX_CONTEXT_OVERFLOW_RETRIES = 2
DEFAULT_GEMINI_MODEL = "gemini-4-argon"   # engine=gemini 인데 모델 미지정/비-gemini 코드일 때
ACK_MESSAGE = "접수했습니다. 처리 중..."
SESSION_MANAGER_PROJECT = "session-manager"
SKILLS_DIR = Path.home() / ".claude" / "skills"


# ─── Runtime state ──────────────────────────────────────────────
config: dict = {}
_cached_user_id: int | None = None
# 기기 이름 — 이 데몬이 「기기 열쇠」로 붙은 추가 기기면(한 계정 · 여러 기기) 그 이름, 본기기면 None.
# 서버가 /api/bot/me 로 알려 주고, 설치 때 config.json 의 device_name 에도 적어 둔다(서버에 못 닿은 채 시작해도 기기로 돌게).
# 기기 열쇠는 자기 몫 프로젝트의 데몬용 API 만 통하므로, 계정 전체를 다루는 일(기본 프로젝트 만들기 · 포탈 터널 등)은 건너뛴다.
DEVICE_NAME: str | None = None
sessions: dict = {}       # "project:task" -> { session_id, created_at, message_count }
tasks: dict = {}          # "project" -> { current_task, tasks: { name: { created_at, description } } }
processed_ids: set = set()
restart_requested: bool = False

# ─── Thread synchronization ────────────────────────────────────
sessions_lock = threading.Lock()
turn_tl = threading.local()   # 지금 이 스레드가 처리하는 글의 번호(msg_id) — 사용량을 보낼 때 같이 싣는다
tasks_lock = threading.Lock()
queue_lock = threading.Lock()
shutdown_event = threading.Event()
claude_semaphore: threading.Semaphore | None = None
# 인증만료 진단용 — 만료 순간 동시 스폰 수를 남겨 RT 갱신 레이스 가설을 확증한다
# (2026-07-10~15 연쇄 로그아웃: 사망 시점이 전부 병렬 버스트 순간이었음)
claude_inflight: int = 0
claude_inflight_lock = threading.Lock()
# 엔진 무관 '지금 도는 턴' 수 (worker 가 올리고 내린다) — 업데이터가 CLI 교체 시점(턴 없을 때)을 고르는 데 쓴다 (2026-11-16)
turns_inflight: int = 0
turns_inflight_lock = threading.Lock()
# 업데이터가 CLI 를 npm 으로 교체하는 동안 True — 종료 드레인이 이걸 보고 기다린다(설치 중 죽으면 실행 파일이 없는 채로 남는다, 2026-11-17)
cli_install_inflight: bool = False
# 턴이 claude 를 못 띄웠을 때(없음 Errno 2 · 못 돎 Errno 8) 세운다 — 업데이터가 5분 주기를 기다리지 않고 깨졌는지 바로 본다 (2026-12-05)
cli_check_kick = threading.Event()
last_claude_ok: float = 0.0   # 마지막으로 claude 가 정상 완료한 시각(토큰 신선도 추정)
project_locks: dict = {}
project_locks_lock = threading.Lock()
active_projects: set = set()
active_projects_lock = threading.Lock()
manager_wake_event = threading.Event()
hosts_members: bool = False   # 서버가 상태 조회에 실어 준다 — 이 계정(회사)의 맥이 직원 개인 공간을 돌린다 (daemon/member_spaces.py)

# ─── Cached / singleton ────────────────────────────────────────
_project_settings_cache: dict[str, tuple[float, dict]] = {}
_manager_instance = None

# ─── Logger ─────────────────────────────────────────────────────
logger = logging.getLogger("claude-daemon")
