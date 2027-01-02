#!/usr/bin/env python3
"""PeterVoice Cloud Daemon — 멀티테넌트 단일 프로세스.

공용 클라우드 호스트에서 daemon_target=cloud 유저 전원을 서비스한다.
고객 맥미니의 claude_daemon.py 와는 완전히 별개의 진입점 (기존 코드 무변경 원칙).

구조 (계획: peter-voice/docs/plans/2026-07-23-cloud-first-signup.md):
- 통합 폴링: GET /api/cloud/poll (host_key) — 전 유저 pending 을 요청 1개로
- 로스터: GET /api/cloud/roster — user_id ↔ api_key 매핑 (60초 주기)
- 유저 격리: Claude CLI 서브프로세스에 CLAUDE_CONFIG_DIR/cwd 주입
  · /srv/pv/users/<id>/claude    — 유저 본인의 클로드 OAuth 토큰 (격리)
  · /srv/pv/users/<id>/workspace — 파일 작업 디렉토리
- 미로그인 유저: "재로그인" 트리거 → claude setup-token 기반 로그인 플로우
  (기존 relogin 원칙 준수: 자격증명을 직접 읽거나 고치지 않고 정식 CLI 플로우만 실행,
   코드는 로그에 남기지 않음)
- 세션: (user_id, project) 단위 --resume

설정: /etc/pv-cloud/config.json
  {"api_url": "https://www.peter-voice.site", "host_key": "...",
   "users_root": "/srv/pv/users", "poll_interval_sec": 3,
   "max_concurrent": 5, "claude_cmd": "claude", "isolate_users": true}
"""

import json
import logging
import os
import pty
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cloud_container as ctr
import external_notice
import model_families
import usage_api

CONFIG_PATH = Path(os.environ.get("PV_CLOUD_CONFIG", "/etc/pv-cloud/config.json"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(threadName)s] %(levelname)s %(message)s",
)
logger = logging.getLogger("pv-cloud")

config: dict = {}
shutdown_event = threading.Event()

TURN_TIMEOUT_SEC = 30 * 60
LOGIN_URL_TIMEOUT_SEC = 60
# 링크 뒤 코드 대기 10분 → 30분 (2026-10-31 문구 묶음 B-1). 근거: ① CLI 2.1.314 번들의 OAuth 흐름 클래스(waitForAuthorizationCode /
# handleManualAuthCodeInput)에는 타임아웃이 없다 — "timed out after 5 minutes" 는 /design-login, "3 minutes" 는 AWS 로그인 문자열이다.
# ② 인가 URL 은 PKCE challenge·state 모두 클라이언트 생성이라 서버 쪽 만료가 없다. ③ 맥(2.1.314)·공용 호스트(2.1.291)에서 격리 config 로
# `claude auth login --claudeai` 를 띄워 25분 넘게 코드 입력 대기가 살아 있는 것을 실측했다(conversation-logs/2026-10-31-copy-bundle-b-*.md).
LOGIN_CODE_TTL_SEC = 1800
CODE_RE = re.compile(r"[A-Za-z0-9_\-]{20,}#[A-Za-z0-9_\-]{8,}")
_URL_RE = re.compile(r"https?://[^\s\x00-\x1f\"']+")

# 로그인 트리거 — 공백·대소문자·문장부호를 무시하고 매칭 (daemon/relogin.py 와 동일 세트).
# cloud_daemon 은 독립 실행이라 daemon 패키지를 import 하지 않으므로 여기에 사본을 둔다.
_LOGIN_TRIGGERS = {
    "재로그인", "리로그인", "relogin", "/relogin", "/login",
    "클로드로그인", "클로드재로그인", "클로드연결", "클로드계정연결",
    "클로드로그인해줘", "재로그인해줘", "클로드인증",
    "claude로그인", "claudelogin",
}
# 클로드를 가리키는지 알 수 없는 말 — 연결된 유저에게는 평소 대화다(다른 사이트의 로그인 이야기일 수 있다, 2026-12-30 실례).
# 아직 연결 전이거나, 로그인 링크를 보낸 뒤거나, 방금 「만료됐어요」 를 받은 유저에게만 로그인 요청으로 읽는다.
_VAGUE_LOGIN_WORDS = {"로그인", "login", "로그인해줘", "로그인하기", "연결", "계정연결", "인증"}
_auth_dead_users: set[int] = set()   # 마지막 턴이 인증 만료로 끝난 유저 — 로그인하거나 턴이 정상으로 돌면 빠진다


def _login_word(text: str) -> str:
    return re.sub("[\\s\u200b]+", "", text or "").strip().lower().rstrip(".!?~,")


def is_login_trigger(text: str) -> bool:
    """유저 입력이 분명한 클로드 로그인 시작 요청인지. 공백/대소문자/끝문장부호 무시."""
    return _login_word(text) in _LOGIN_TRIGGERS


def is_vague_login_word(text: str) -> bool:
    """「로그인」「연결」「인증」처럼 클로드 이야기인지 알 수 없는 한 단어인지."""
    return _login_word(text) in _VAGUE_LOGIN_WORDS


def with_login_hint(text: str) -> str:
    """애매한 말을 비서에게 넘길 때 붙이는 안내 (daemon/relogin.py 와 같은 문안)."""
    return (f"{text}\n\n(시스템 안내: 앞 대화의 맥락대로 답하세요. "
            "유저가 클로드 계정을 바꾸거나 다시 연결하려는 뜻일 때만 「클로드 로그인」 이라고 입력하면 링크가 온다고 알려 주세요.)")


NEED_LOGIN_MESSAGE = (
    "아직 클로드(Claude) 계정이 연결되지 않아 AI 비서가 잠들어 있어요. 🌙\n\n"
    "**연결 방법** (2분이면 돼요)\n"
    "1. 여기에 `클로드 로그인` 이라고 입력해주세요.\n"
    "2. 제가 보내드리는 링크를 열어 **Claude Pro 이상 유료 구독 계정**으로 로그인해주세요. (무료 계정은 연결되지 않아요)\n"
    "3. 화면에 나오는 코드를 복사해서 이 채팅에 붙여넣어 주세요.\n\n"
    "클로드 구독 계정이 없다면, 다른 사용자의 프로젝트에 초대받아 대화하는 것은 지금도 가능해요."
)


# 연결 단계 갈래 안내 (2026-10-31 문구 정정 묶음 B-1, petervoice-biz 10/18 판정). 첫 문장은 **고정 앞머리** —
# biz traffic_digest 가 본문을 보지 않고 앞머리로 건수를 센다. 바꾸면 biz 에 한 줄 알릴 것.
LOGIN_NOT_CODE_HEAD = "코드가 아닌 것 같아요."
LOGIN_NOT_CODE_MESSAGE = (
    LOGIN_NOT_CODE_HEAD + " ① 화면에 'Claude Max or Pro is required'가 보이면 무료 계정이라 연결되지 않습니다. "
    "Claude Pro 구독 후 다시 `클로드 로그인`이라고 입력하시거나, 여기에 '상담'이라고 남겨 주세요. "
    "② 유료 구독이 있는데 이 문구가 보이면 브라우저에 다른 Claude 계정으로 로그인돼 있는 것입니다. "
    "claude.ai 에서 로그아웃한 뒤 다시 시도해 주세요."
)
LOGIN_LINK_EXPIRED_HEAD = "링크 유효시간이 지났어요."
LOGIN_LINK_EXPIRED_MESSAGE = (
    LOGIN_LINK_EXPIRED_HEAD + " `클로드 로그인`이라고 다시 입력하시면 새 링크를 보내드릴게요."
)
# '상담' — 갈래 A 안내문이 요청하는 낱말. 유료 구독이 없어 연결을 못 하는 가입자를 헬프데스크 help 티켓으로 넘긴다.
_CONSULT_TRIGGERS = {
    "상담", "상담요청", "상담신청", "상담해주세요", "상담부탁드려요", "상담부탁드립니다", "상담할게요",
    "상담원", "상담원연결", "상담받고싶어요", "상담하고싶어요",
}
CONSULT_ACK_HEAD = "상담 요청을 접수했어요."
CONSULT_ACK_MESSAGE = (
    CONSULT_ACK_HEAD + " 담당자가 가입하신 이메일로 연락드릴게요. "
    "그동안 Claude Pro 구독을 하셨다면 `클로드 로그인`이라고 입력하시면 바로 연결할 수 있어요."
)
CONSULT_FAIL_MESSAGE = (
    "상담 요청을 접수하지 못했어요. 잠시 후 다시 '상담'이라고 남겨 주시거나, "
    "070-8656-6190 (평일 10:00~18:00) 으로 연락 주세요."
)


def is_consult_trigger(text: str) -> bool:
    """유저 입력이 '상담' 요청인지. 공백/대소문자/끝문장부호 무시 (is_login_trigger 와 같은 정규화)."""
    if not text:
        return False
    s = re.sub(r"[\s​]+", "", text).strip().lower().rstrip(".!?~,")
    return s in _CONSULT_TRIGGERS


def _looks_like_code_attempt(text: str) -> bool:
    """코드를 붙여넣으려다 잘리거나 틀린 것으로 보이는 입력 — 공백 없는 긴 토큰 하나 (URL 은 제외)."""
    t = (text or "").strip()
    return len(t) >= 16 and not re.search(r"\s", t) and "http" not in t.lower()


# 한도 안내문 끝 한 줄 (2026-10-31 문구 묶음 B-4, 맥·클라우드 공통 — daemon/limits.py 의 같은 이름 상수와 문장을 맞출 것)
USAGE_LIMIT_UPGRADE_TIP = "자주 닿으시면 Claude Max(월 $100부터)로 올리시면 한도가 5~20배가 됩니다."


# ── HTTP helpers ─────────────────────────────────────────────────

def http_json(method: str, path: str, *, headers: dict, body: dict | None = None,
              timeout: int = 30) -> dict | None:
    url = config["api_url"].rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode())
    except urllib.error.HTTPError as e:
        logger.warning(f"HTTP {e.code} {method} {path}: {e.read()[:200]}")
        return None
    except Exception as e:
        logger.warning(f"HTTP error {method} {path}: {e}")
        return None


def host_api(method: str, path: str, body: dict | None = None) -> dict | None:
    return http_json(method, path, headers={"X-Host-Key": config["host_key"]}, body=body)


def user_api(api_key: str, method: str, path: str, body: dict | None = None) -> dict | None:
    # 기존 맥 데몬과 동일하게 두 헤더 모두 전송 — 엔드포인트마다 요구 헤더가 다름
    # (heartbeat=Bearer, 다수 라우트=X-Api-Key)
    return http_json(method, path, headers={
        "Authorization": f"Bearer {api_key}",
        "X-Api-Key": api_key,
    }, body=body)


# ── Per-user secrets (외부 연동 토큰 주입) ───────────────────────
# 유저별 SecretsPanel 시크릿 + OAuth 토큰(구글/슬랙/노션)을 해당 유저의 api_key 로
# 조회해 claude 서브프로세스 env 에만 주입한다.
# 보안 원칙:
# - 값은 절대 argv 에 싣지 않는다 (다른 pv 유저가 /proc cmdline 으로 볼 수 있음)
#   → sudo --preserve-env=<이름목록> + Popen(env=...) 조합: 이름만 argv, 값은 env 로 전달
# - 유저 A 의 시크릿은 유저 A 의 턴에만 주입 (전역 os.environ 오염 금지)

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_secrets_cache: dict[int, tuple[float, dict]] = {}
_secrets_lock = threading.Lock()
SECRETS_TTL_SEC = 60


def fetch_user_secrets(user_id: int, api_key: str) -> dict:
    now = time.time()
    with _secrets_lock:
        cached = _secrets_cache.get(user_id)
        if cached and now - cached[0] < SECRETS_TTL_SEC:
            return cached[1]
    result = user_api(api_key, "GET", "/api/secrets?raw=true")
    secrets: dict[str, str] = {}
    if result:
        for s in result.get("secrets", []):
            k = (s.get("key") or "").strip()
            v = (s.get("value") or "").strip()
            if k and v and _ENV_NAME_RE.match(k):
                secrets[k] = v
    with _secrets_lock:
        # 조회 실패(None) 시 이전 캐시 유지 — 일시 장애로 연동이 끊기지 않게
        if result is None and cached:
            return cached[1]
        _secrets_cache[user_id] = (now, secrets)
    return secrets


# ── Roster ───────────────────────────────────────────────────────

def user_allowed(user_id: int) -> bool:
    """이 호스트가 담당하는 유저인지. 호스트를 2대 이상 띄울 때 이중응답 방지용.

    로스터(/api/cloud/roster)는 daemon_target=cloud 전 유저를 돌려주므로,
    같은 host_key 로 호스트를 하나 더 띄우면 두 호스트가 같은 메시지를 처리한다.
    전용 호스트(예: 고객 전용기)는 users_allow 로, 공용 호스트는 users_deny 로
    담당 범위를 나눈다. 양쪽 config 를 반드시 같이 갱신할 것.
    """
    allow = config.get("users_allow")
    if allow is not None and user_id not in allow:
        return False
    return user_id not in (config.get("users_deny") or [])


class Roster:
    """user_id → {apiKey, username, botName} 매핑. 60초 주기 + 미스 시 즉시 갱신."""

    def __init__(self):
        self._users: dict[int, dict] = {}
        self._lock = threading.Lock()
        self._last_sync = 0.0

    def sync(self, force: bool = False):
        now = time.time()
        if not force and now - self._last_sync < 60:
            return
        result = host_api("GET", "/api/cloud/roster")
        if result and "users" in result:
            with self._lock:
                self._users = {u["userId"]: u for u in result["users"]
                               if user_allowed(u["userId"])}
                self._last_sync = now
            logger.info(f"roster synced: {len(self._users)} cloud users")

    def get(self, user_id: int) -> dict | None:
        with self._lock:
            user = self._users.get(user_id)
        if user is None:
            self.sync(force=True)  # 신규 가입 직후 로스터 미스 → 즉시 재동기화
            with self._lock:
                user = self._users.get(user_id)
        return user

    def peek(self, user_id: int) -> dict | None:
        """미스여도 동기화하지 않는 조회 — 핫패스(정렬 키·리퍼)용.
        get() 을 핫패스에 쓰면 타 호스트 유저 메시지마다 강제 sync HTTP 가 나간다."""
        with self._lock:
            return self._users.get(user_id)


roster = Roster()


# ── 티어 한도 (로스터 전달값) ────────────────────────────────────
# 수치의 단일 원천은 웹 lib/tiers.ts — 데몬은 로스터가 내려준 limits 를 그대로 쓴다.
# 전용 호스트 유저(dedicated)와 구 웹(limits 미제공)은 None → 기존 호스트 config 일괄값.

def user_limits(user_id: int, peek: bool = False) -> dict | None:
    u = roster.peek(user_id) if peek else roster.get(user_id)
    if not u or u.get("dedicated"):
        return None
    return u.get("limits") or None


# ── 월 턴 카운팅 ─────────────────────────────────────────────────
# 카운트의 단일 진실은 웹 DB(turn_usage) — 데몬은 턴 종료마다 POST 하고,
# 응답/로스터(turnsUsed)로 로컬 캐시를 갱신해 사전 차단에 쓴다.

_turn_usage: dict[int, tuple[str, int]] = {}   # uid -> (month "YYYY-MM" UTC, turns)
_turn_usage_lock = threading.Lock()
_quota_warned: set[tuple[int, str]] = set()     # (uid, month) — 90% 경고 1회


def _usage_month() -> str:
    return time.strftime("%Y-%m", time.gmtime())  # 웹 to_char(now(),'YYYY-MM')와 동일(UTC)


def turns_used(user_id: int) -> int:
    """이번 달 사용 턴. 로스터(60초 주기)와 로컬 카운트 중 큰 값 — 폴링 지연으로 과소평가 방지."""
    u = roster.get(user_id) or {}
    from_roster = int(u.get("turnsUsed") or 0)
    month = _usage_month()
    with _turn_usage_lock:
        cached = _turn_usage.get(user_id)
    local = cached[1] if cached and cached[0] == month else 0
    return max(from_roster, local)


def record_turn(user_id: int):
    """턴 1개 소비를 웹에 기록 (백그라운드, 실패해도 턴을 막지 않는다)."""
    def _post():
        result = host_api("POST", "/api/cloud/turns", {"user_id": user_id})
        if result and "turns" in result:
            with _turn_usage_lock:
                _turn_usage[user_id] = (result.get("month") or _usage_month(),
                                        int(result["turns"]))
        else:  # 웹 미배포/일시 실패 — 로컬만이라도 증가시켜 사전 차단이 뚫리지 않게
            month = _usage_month()
            base = turns_used(user_id)  # 락 밖에서 (turns_used 도 같은 락을 잡는다)
            with _turn_usage_lock:
                cur = _turn_usage.get(user_id)
                n = cur[1] + 1 if cur and cur[0] == month else base + 1
                _turn_usage[user_id] = (month, n)
    threading.Thread(target=_post, daemon=True).start()


# ── Per-user dirs / sessions ─────────────────────────────────────

def user_root(user_id: int) -> Path:
    return Path(config.get("users_root", "/srv/pv/users")) / str(user_id)


# ── OS 유저 격리 ─────────────────────────────────────────────────
# 각 클라우드 유저를 별도 unix 계정(pv<id>)으로 강등 실행해 파일시스템을 격리한다.
# 데몬은 ubuntu 로 돌고, 제한적 sudo(useradd/chown/mkdir + pvusers 그룹 강등 실행)만 사용.
# config.isolate_users=false 면 (예: 로컬 개발) 강등 없이 현재 유저로 실행.

_provisioned_uids: set[int] = set()
_provision_lock = threading.Lock()


def unix_user(user_id: int) -> str:
    return f"pv{user_id}"


def isolation_enabled() -> bool:
    return bool(config.get("isolate_users", True))


def provision_unix_user(user_id: int):
    """유저별 unix 계정 + 소유권 격리 (idempotent). 첫 등장 시 1회."""
    if ctr.enabled_for(user_id):
        # 컨테이너 모드: 홈 준비는 ctr.ensure_home 담당(agent uid 소유 + claude 700).
        # 여기서 chown/skills 심링크를 걸면 ubuntu 가 접근 못 하는 700 폴더를 파이썬으로
        # 건드려 턴 전체가 실패한다. 스킬은 컨테이너에 shared_skills 로 마운트됨.
        return
    if not isolation_enabled():
        ensure_user_dirs(user_id)
        return
    with _provision_lock:
        if user_id in _provisioned_uids:
            return
        name = unix_user(user_id)
        root = user_root(user_id)
        try:
            exists = subprocess.run(["id", name], capture_output=True).returncode == 0
            if not exists:
                subprocess.run(
                    ["sudo", "-n", "useradd", "-M", "-d", str(root),
                     "-s", "/usr/sbin/nologin", "-g", "pvusers", name],
                    check=True, capture_output=True)
            for sub in ("claude", "workspace", "workspace/general", "workspace/general/docs"):
                subprocess.run(["sudo", "-n", "mkdir", "-p", str(root / sub)],
                               check=True, capture_output=True)
            subprocess.run(["sudo", "-n", "chown", "-R", f"{name}:pvusers", str(root)],
                           check=True, capture_output=True)
            # 700: 소유자(pv<id>)만 접근 — 교차 유저 읽기 차단
            subprocess.run(["sudo", "-n", "install", "-d", "-m", "700",
                            "-o", name, "-g", "pvusers", str(root)],
                           check=True, capture_output=True)
            # 루트(700)에 ubuntu traverse(x)만 허용 — 목록/읽기는 불가, 하위 진입만 가능
            subprocess.run(["sudo", "-n", "setfacl", "-m", "u:ubuntu:--x", str(root)],
                           check=True, capture_output=True)
            # 번들 스킬: 유저 소유 skills/ 폴더 안에 번들 스킬을 개별 심링크
            # → 유저(claude)가 자기 스킬을 옆에 설치할 수 있음 (통짜 심링크는 읽기전용이라 불가했음)
            self_provision_skills(user_id)
            # workspace 에 ACL: 포탈/데몬(ubuntu)과 claude(pv<id>) 모두 접근,
            # 다른 pv 유저는 여전히 차단 (root 700 이 1차 방어)
            subprocess.run(["sudo", "-n", "setfacl", "-R",
                            "-m", "u:ubuntu:rwx", "-m", f"u:{name}:rwx",
                            "-m", "d:u:ubuntu:rwx", "-m", f"d:u:{name}:rwx",
                            str(root / "workspace")],
                           check=True, capture_output=True)
            _provisioned_uids.add(user_id)
            logger.info(f"provisioned unix user {name}")
        except subprocess.CalledProcessError as e:
            logger.error(f"provision {name} failed: {e.stderr.decode()[:200] if e.stderr else e}")
            raise


_disk_cache: dict[int, tuple[float, bool]] = {}
_disk_lock = threading.Lock()
DISK_CHECK_TTL_SEC = 600


def disk_quota_gb(user_id: int) -> int:
    """이 유저의 디스크 한도(GB). 티어 한도 우선, 없으면 호스트 config."""
    lim = user_limits(user_id)
    if lim and lim.get("diskGb"):
        return int(lim["diskGb"])
    return config.get("limits", {}).get("disk_quota_gb", 0)


def over_disk_quota(user_id: int) -> bool:
    """유저 사용량이 한도 초과인지 (10분 캐시). du 는 무거우니 드물게.

    apt 설치물은 홈이 아니라 컨테이너 레이어에 쌓이므로 레이어 크기를 합산한다
    (프로젝트 프롬프트의 '알려진 함정' — du 만으로는 안 잡힌다)."""
    gb = disk_quota_gb(user_id)
    if not gb:
        return False
    now = time.time()
    with _disk_lock:
        c = _disk_cache.get(user_id)
        if c and now - c[0] < DISK_CHECK_TTL_SEC:
            return c[1]
    try:
        # root du — 모드(systemd/container)별 소유권 차이와 무관하게 측정
        r = subprocess.run(["sudo", "-n", "du", "-sb", str(user_workspace(user_id))],
                           capture_output=True, text=True, timeout=30)
        used = int((r.stdout or "0").split()[0]) if r.stdout.strip() else 0
        if ctr.enabled_for(user_id):
            used += ctr.layer_size_bytes(user_id)
        over = used > gb * 1024 ** 3
    except Exception:
        over = False
    with _disk_lock:
        _disk_cache[user_id] = (now, over)
    return over


def self_provision_skills(user_id: int):
    """유저 skills/ 폴더(유저 소유)에 번들 스킬을 개별 심링크로 채운다.
    유저가 자기 스킬을 같은 폴더에 추가 설치할 수 있게 하려는 목적.
    번들 스킬이 늘면 새 것만 추가된다 (기존 유지)."""
    shared = Path(config.get("shared_skills_dir", "/srv/pv/shared/skills"))
    if not shared.exists():
        return
    name = unix_user(user_id)
    skills_dir = user_claude_dir(user_id) / "skills"
    try:
        is_link = skills_dir.is_symlink()
    except OSError as e:  # 홈이 데몬(ubuntu)에게 닫혀 있는 경우 — 스킬만 포기, 턴은 진행
        logger.warning(f"skills provision skipped user={user_id}: {e}")
        return
    if is_link:  # 과거 통짜 심링크 → 실제 폴더로 전환
        subprocess.run(["sudo", "-n", "-u", name, "env", "rm", "-f", str(skills_dir)],
                       capture_output=True)
    subprocess.run(["sudo", "-n", "-u", name, "env", "mkdir", "-p", str(skills_dir)],
                   capture_output=True)
    for skill in shared.iterdir():
        if not skill.is_dir():
            continue
        link = skills_dir / skill.name
        if not link.exists():
            subprocess.run(
                ["sudo", "-n", "-u", name, "env", "ln", "-sfn", str(skill), str(link)],
                capture_output=True)


def wrap_isolated(user_id: int, cmd: list[str], env_overrides: dict, cwd: str,
                  preserve_env_names: list[str] | None = None) -> list[str]:
    """cmd 를 해당 유저로 강등 실행하는 명령으로 감싼다.
    env_overrides 는 sudo 경계를 넘기기 위해 `env K=V` 로, cwd 는 sudo -D 로 전달.
    preserve_env_names: 값 노출 없이(argv 에는 이름만) 부모 env 에서 전달할 변수들
    (시크릿 주입용 — sudoers SETENV 태그 필요)."""
    if not isolation_enabled():
        return cmd
    name = unix_user(user_id)
    args = ["sudo", "-n", "-u", name, "-H", "-D", cwd]
    if preserve_env_names:
        args.append("--preserve-env=" + ",".join(preserve_env_names))
    env_args = [f"{k}={v}" for k, v in env_overrides.items()]
    return [*args, "env", *env_args, *cmd]


def user_claude_dir(user_id: int) -> Path:
    return user_root(user_id) / "claude"


def user_workspace(user_id: int) -> Path:
    return user_root(user_id) / "workspace"


def project_dir(user_id: int, project: str) -> Path:
    """프로젝트별 작업 폴더 (맥 데몬의 프로젝트 디렉토리와 동일 개념).
    branch:N / kanban:N 은 부모 프로젝트 구분이 어려우므로 v1은 general 로 통합."""
    name = project if re.fullmatch(r"[a-z0-9_\-]{1,60}", project or "") else "general"
    return user_workspace(user_id) / name


def ensure_user_dirs(user_id: int):
    user_claude_dir(user_id).mkdir(parents=True, exist_ok=True)
    ws = user_workspace(user_id)
    (ws / "docs").mkdir(parents=True, exist_ok=True)


def _state_dir() -> Path:
    # 데몬(ubuntu) 소유 메타 영역 — 유저의 700 격리 폴더 밖에 둔다
    d = Path(config.get("users_root", "/srv/pv/users")).parent / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sessions_path(user_id: int) -> Path:
    return _state_dir() / f"{user_id}.json"


def load_session(user_id: int, project: str) -> str | None:
    try:
        data = json.loads(_sessions_path(user_id).read_text())
        return data.get(project)
    except Exception:
        return None


def save_session(user_id: int, project: str, session_id: str | None):
    path = _sessions_path(user_id)
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
    except Exception:
        data = {}
    if session_id:
        data[project] = session_id
    else:
        data.pop(project, None)
    path.write_text(json.dumps(data))


def isolated_env_overrides(user_id: int) -> dict:
    """강등 실행 시 sudo 경계를 넘겨야 하는 환경변수."""
    return {
        "CLAUDE_CONFIG_DIR": str(user_claude_dir(user_id)),
        "HOME": str(user_root(user_id)),
    }


def claude_env(user_id: int) -> dict:
    """비격리 모드(로컬)용 전체 env."""
    env = os.environ.copy()
    env.update(isolated_env_overrides(user_id))
    if not config.get("claudeai_connectors", False):
        env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"   # claude.ai 커넥터 끄기 (2026-10-07)
    return env


def has_credentials(user_id: int) -> bool:
    """자격증명 파일 존재 여부만 확인 (내용은 절대 읽지 않음).
    격리 모드에서는 파일이 pv<id> 소유라 sudo -u 로 확인."""
    if ctr.enabled_for(user_id):
        return ctr.has_credentials(user_id)
    cred = user_claude_dir(user_id) / ".credentials.json"
    if not isolation_enabled():
        return cred.exists()
    # sudoers 는 pvusers 강등 실행으로 env/claude 만 허용 → env 로 test 를 exec
    r = subprocess.run(
        ["sudo", "-n", "-u", unix_user(user_id), "env", "test", "-f", str(cred)],
        capture_output=True)
    return r.returncode == 0


PV_FEATURES_PROMPT = """
# 피터보이스 기능 (프로젝트 관리·이동)

유저는 피터보이스 웹 채팅 UI로 대화합니다. 왼쪽 사이드바에 **프로젝트** 목록이 있고,
프로젝트마다 독립된 대화 세션과 작업 폴더를 가집니다. 유저가 프로젝트 생성/전환을 요청하면
"직접 하셔야 한다"고 하지 말고 아래 방법으로 처리하세요 (인증: `X-Api-Key: $API_KEY` 헤더).

- 프로젝트 목록: `GET $API_URL/api/projects`
- 프로젝트 생성: `POST $API_URL/api/projects` — body `{"id": "영문소문자-숫자-하이픈", "name": "표시 이름"}`
  생성하면 사이드바에 바로 나타납니다. **워크스페이스에 폴더만 만드는 것은 프로젝트 생성이 아닙니다.**
- 프로젝트 역할(프롬프트) 설정: `PUT $API_URL/api/prompts` — body `{"project": "프로젝트ID", "content": "역할/지시 전문"}`
  특정 역할(예: 부사장, 마케터)로 동작할 프로젝트는 생성 직후 이걸로 역할을 부여하세요.

## 프로젝트 이동/전환
- 응답에 `[표시이름](/?project=프로젝트ID)` 마크다운 링크를 넣으면 유저가 클릭해 그 프로젝트 대화로 이동합니다.
- 유저가 "그 프로젝트로 바꿔줘/넘겨줘"라고 하면: 짧은 확인 멘트와 함께 응답 **마지막 줄**에
  `[[voice/handoff:프로젝트ID:한줄맥락]]` 마커를 붙이세요. 마커는 유저 화면·음성에서 숨겨지고,
  음성 모드에선 자동으로 대화가 전환되며 채팅 모드에선 이동 버튼으로 표시됩니다.
  - 한줄맥락: 유저가 실제 말한 용건만 한 줄로 (콜론 없이). 용건을 모르면 "유저 요청으로 전환"이라고만.
  - 전환 의도가 명확할 때만 마커 사용. 단순 언급·보고에는 위의 링크 형식을 쓰세요.
- 존재하지 않는 프로젝트 ID를 링크/마커에 쓰지 마세요 (목록 조회로 확인).

## 응답 규칙 (중요)
도구 실행 결과(명령 출력, 파일 내용)는 유저에게 보이지 않습니다. 전달할 내용은 반드시
응답 텍스트에 직접 포함하세요.
"""


CONTAINER_ALWAYS_ON_PROMPT = """
## 상시 실행 — 대화가 끝나도 계속 도는 서버·봇
이 컨테이너는 대화가 끝나도 꺼지지 않습니다.
- `&`·`nohup` 으로만 띄운 프로세스는 컨테이너가 재기동되면 사라집니다. **계속 돌아야 하는 서버·봇은 `pv-service` 로 등록**하세요.
  재기동·서버 점검 뒤에도 자동으로 다시 뜨고, 죽으면 5분 안에 되살아납니다.
  - 등록 후 시작: `pv-service add <이름> --cwd <폴더> -- <실행 명령>`
    (예: `pv-service add blog --cwd "$PWD" -- npx next start -H 127.0.0.1 -p 3000`)
  - `pv-service list` · `pv-service logs <이름>` · `pv-service restart <이름>` · `pv-service stop <이름>` · `pv-service rm <이름>`
- **인터넷에 공개하는 주소**: `pv-tunnel route <이름> <포트>` → `https://<피터보이스아이디>-<이름>.peter-voice.site`
  (처음 한 번 Cloudflare 터널을 만들고 연결기를 pv-service 로 등록합니다). 해제: `pv-tunnel unroute <이름>`, 상태: `pv-tunnel status`.
  누구나 접속할 수 있는 주소가 되므로 **공개 전에 유저에게 확인**받으세요. `local-publish` 스킬의 맥용 절차(brew·launchd)는 이 환경에서 쓰지 않습니다.
- 서버도 아래 메모리 한도를 대화 작업과 함께 나눠 씁니다. 서버는 `127.0.0.1` 에 바인딩하세요(터널 연결기가 같은 컨테이너 안에 있습니다).
- **이전 대화에서 "클라우드라 로컬 호스팅·상시 서버를 쓸 수 없다"고 안내했다면 그건 옛 환경 기준이었습니다.**
  2026-09-17 부터 이 환경은 상시 유지되며 위 방법으로 가능합니다. 관련 요청이 오면 정정하고 진행하세요.
"""


CROSS_USER_PROMPT = """
## 다른 유저의 에이전트와 연결 (크로스유저)
유저가 다른 피터보이스 유저(@핸들)와 연결을 수락해 두었으면 그 사람의 에이전트와 메시지를 주고받을 수 있습니다.
같은 계정 안의 릴레이(`/api/relay/message`)와는 별개이고, Claude 세션 목록(ListAgents)에는 나오지 않습니다.
"연결돼 있어?"라고 물으면 추측하지 말고 아래로 **조회**하세요 (헤더는 반드시 `Authorization: Bearer`).
- 연결 확인: `curl -s "$API_URL/api/connections" -H "Authorization: Bearer $API_KEY"`
  → `accepted[]` 의 `peerHandle`(상대), `myInboxProject`(상대 메시지가 도착하는 내 프로젝트), `myAutoExecute`, `myRatePerDay`
- 보내기: `curl -s -X POST "$API_URL/api/relay/external" -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json"`
  `-d '{"to_handle":"@상대","from_project":"<내 프로젝트ID>","kind":"message","text":"..."}'`
- 받은 메시지는 `[외부 relay @보낸사람 · kind]` 로 **수신 프로젝트(myInboxProject)에만** 도착합니다. 다른 프로젝트 대화에는
  그 교신 기록이 없으니, 이전 교신 내용이 필요하면 그 프로젝트 대화에서 확인하라고 안내하세요.
"""


def _container_system_prompt(user_id: int | None = None) -> str:
    """전용 컨테이너용 환경 안내. 실제 적용값을 그대로 알려준다
    (하드코딩하면 호스트·티어별로 사양을 잘못 안내하게 된다).
    user_id 가 있고 티어 한도가 오면 그 유저의 티어값으로 안내한다."""
    c = config.get("container", {}) or {}
    lim = user_limits(user_id) if user_id is not None else None
    if lim:
        mem_mb = ctr.target_mem_mb(lim) or 3072
        mem = f"{mem_mb / 1024:g}GB"
        mins = int(lim.get("turnTimeoutMin") or 30)
        disk = int(lim.get("diskGb") or 0)
        hb_min = int(lim.get("automationMinIntervalMin")
                     or config.get("heartbeat_min_interval_min", 1))
    else:
        mem = str(c.get("memory", "3g")).upper().replace("G", "GB")
        mins = int(c.get("turn_timeout_sec", config.get("limits", {}).get(
            "turn_timeout_sec", TURN_TIMEOUT_SEC)) / 60)
        disk = config.get("limits", {}).get("disk_quota_gb", 0)
        hb_min = config.get("heartbeat_min_interval_min", 1)
    disk_txt = f"디스크 {disk}GB" if disk else "디스크 한도 없음"
    cpus = c.get("cpus", 1.5)
    always_on_txt = CONTAINER_ALWAYS_ON_PROMPT if ctr.always_on() else ""
    dedicated = bool(config.get("dedicated"))
    intro = ("당신은 이 고객 **전용 서버** 위의 전용 리눅스 컨테이너에서 실행됩니다. "
             "다른 고객과 자원을 나눠 쓰지 않습니다."
             if dedicated else
             "당신은 이 사용자 전용 리눅스 컨테이너에서 실행됩니다.")
    return f"""# 실행 환경: 피터보이스 클라우드 (전용 컨테이너)

{intro} 이 안에서는 자유롭게 작업하세요.

## 경로와 화면의 관계 (중요)
- 프로젝트 작업 폴더 = 현재 디렉토리(`workspace/<프로젝트ID>/`). 유저가 문서탭에서 보는 것은 **그 폴더의 `docs/` 아래뿐**입니다.
  문서·영상·이미지 등 유저가 확인할 산출물은 전부 `docs/`(예: `docs/media/`)에 두고 응답에 경로를 적으세요.
- 맥 전용 안내(launchctl, 키체인, `~/.claude-daemon`)는 이 환경에 적용되지 않습니다. 매뉴얼: `/srv/pv/shared/manual/00-index.md`.

## 가능한 것
- 패키지 설치 자유: `sudo apt-get install -y <패키지>`(비번 없이 됨), `pip install`, `npm install -g` 모두 가능.
  설치물은 유지됩니다.
- 서버/포트도 컨테이너 내부라 자유롭게 사용 가능 (다른 사용자와 격리됨).
{always_on_txt}
## 이 환경의 실제 사양 (추측하지 말고 이 값을 그대로 안내할 것)
- 메모리 {mem}(동시 작업·상시 서버·브라우저 합계) / CPU {cpus}코어 / 한 턴 최대 {mins}분 / {disk_txt}

## 함께 쓰는 사람들
이 프로젝트는 여러 사람이 함께 쓸 수 있습니다. 메시지가
`[팀원 OOO 님이 보낸 메시지]` 로 시작하면 **프로젝트 소유자가 아닌 팀원**이 보낸 것입니다.
- 그 표시가 없으면 소유자 본인입니다
- 이전 대화의 "내가"가 지금 말하는 사람과 다를 수 있으니, 사람이 바뀌면 그 사람 기준으로 답하세요
- 답변에는 이 표시를 따라 쓰지 마세요 (사람에게 보이는 건 대화 화면의 이름표입니다)

## 제약
- 위 한도를 넘으면 강제 종료됩니다. 대규모 학습·장시간 렌더링은 피하세요.
- **반복/예약 작업**: 클라우드에서는 반복 작업이 아직 실행되지 않는다. 필요하면 Claude 앱의 예약 작업을 안내하거나 설치형을 안내한다.
  (HeartBeat 등록 `POST $API_URL/api/tasks` 은 받아 두기만 하고 실행되지 않으니 "등록해 두면 돌아간다"고 말하지 말 것. crontab 도 없다.)

무거운 작업(딥러닝 학습, GPU, 대량 처리)이 필요하면 응답에 `[HEAVY_TASK]` 를 포함하고,
사용자에게 "내 컴퓨터에 설치하면 제한 없이 가능하다"고 안내하세요.
가벼운·중간 작업은 자유롭게 하세요.
"""


def _shared_system_prompt(user_id: int | None = None) -> str:
    lim = config.get("limits", {})
    tl = user_limits(user_id) if user_id is not None else None
    if tl:
        mem = f"{int(tl.get('turnMemoryMb') or 3072) / 1024:g}GB"
        mins = int(tl.get("turnTimeoutMin") or 30)
        hb_min = int(tl.get("automationMinIntervalMin")
                     or config.get("heartbeat_min_interval_min", 1))
    else:
        mem = str(lim.get("memory_max", "3G")).upper().replace("G", "GB")
        mins = int(lim.get("turn_timeout_sec", TURN_TIMEOUT_SEC) / 60)
        hb_min = config.get("heartbeat_min_interval_min", 1)
    return CLOUD_SYSTEM_PROMPT_TMPL.format(mem=mem, mins=mins, hb_min=hb_min)


CLOUD_SYSTEM_PROMPT_TMPL = """# 실행 환경: 피터보이스 클라우드 (공유 서버)

당신은 여러 사용자가 공유하는 리눅스 서버에서, 이 사용자 전용 계정으로 격리 실행됩니다.
자원이 제한된 공유 환경이므로 아래를 지켜주세요.

## 경로와 화면의 관계 (중요)
- 프로젝트 작업 폴더 = 현재 디렉토리(`pwd`, 유저 홈 `workspace/<프로젝트ID>/`). 브랜치는 부모 프로젝트 폴더를 함께 씁니다.
- 유저가 웹 문서탭에서 보는 것은 **그 폴더의 `docs/` 아래뿐**입니다. 문서·영상·이미지·엑셀 등 유저가 확인할 산출물은
  전부 `docs/`(예: `docs/media/`, `docs/output/`)에 두고, 응답에 그 경로를 적으세요. `uploads/`·`assets/` 같은 자기만의 폴더는 유저에게 안 보입니다.
- 이 서버에는 맥 전용 안내(launchctl 재시작, 키체인, `~/.claude-daemon`, 홈브루)가 **적용되지 않습니다.** 공통 지침에 그런 내용이 있어도 무시하세요.
- 피터보이스 매뉴얼: `/srv/pv/shared/manual/00-index.md` 부터 읽으세요 (`~/peter-voice/docs/manual` 은 이 서버에 없습니다).

## 환경 제약
- 한 번의 작업(턴)은 메모리 {mem}, CPU, {mins}분 시간 제한이 걸려 있습니다. 초과하면 강제 종료됩니다.
- 시스템 전역 설치(apt, sudo, npm -g)는 불가합니다. 대신:
  - 파이썬 패키지: `pip install --user` 또는 가상환경(venv)을 홈 아래에 만들어 사용
  - node 패키지: 프로젝트 폴더에 로컬 설치(`npm install`), node 버전 변경은 홈에 nvm 설치
- 서버/데몬을 상시 띄우지 마세요. 확인용으로 잠깐 띄웠다면 작업 끝에 반드시 종료하세요.
- 대용량 데이터, 파일은 작업 폴더에만. 디스크도 사용자별 한도가 있습니다.
- **반복/예약 작업(cron)**: 클라우드에서는 반복 작업이 아직 실행되지 않는다. 필요하면 Claude 앱의 예약 작업을 안내하거나 설치형을 안내한다.
  사용자가 "매일 아침 뉴스 정리해줘", "1시간마다 확인해줘" 같은 반복 작업을 원하면 이 사실을 먼저 말하세요.
  HeartBeat 등록(`POST $API_URL/api/tasks`)은 받아 두기만 하고 실행되지 않으니 "등록해 두면 돌아간다"고 말하지 마세요. crontab 도 없습니다.

## 함께 쓰는 사람들
이 프로젝트는 여러 사람이 함께 쓸 수 있습니다. 메시지가
`[팀원 OOO 님이 보낸 메시지]` 로 시작하면 **프로젝트 소유자가 아닌 팀원**이 보낸 것입니다.
표시가 없으면 소유자 본인입니다. 사람이 바뀌면 그 사람 기준으로 답하고, 답변에 이 표시를 따라 쓰지 마세요.

## 무거운 작업 안내 (중요)
아래 유형은 **착수하지 말고**, 먼저 사용자에게 안내하세요:
"이 작업은 클라우드 환경의 한도를 넘어요. 내 컴퓨터(맥/PC)에 피터를 직접 설치하면 제한 없이 할 수 있어요. 설정에서 '내 AI 비서 설치'를 신청해보세요."
- 머신러닝/딥러닝 모델 학습·추론, GPU 필요 작업
- 대량 크롤링/스크래핑, 대용량(수 GB) 데이터 처리
- 장편 영상 렌더링(수십 분 분량 4K 등) 같은 장시간 CPU 작업
- 상시 실행 서버/봇 운영, 시스템 패키지 설치가 꼭 필요한 작업
이런 요청에는 응답 어딘가에 `[HEAVY_TASK]` 를 포함하세요 (사용자에겐 보이지 않게 처리됩니다).

가벼운 작업(리서치, 문서 작성, 데이터 분석, 소규모 코드/스크립트, 웹 API 호출)은 자유롭게 하세요.

## 턴 안에서 기다리지 말 것 (중요)
당신은 **메시지마다 새 프로세스로 실행되고 응답과 함께 종료**됩니다. 턴이 살아 있는 동안 도착한 새 메시지는
**턴이 끝나야** 처리됩니다. 그래서 턴 안에서 사용자의 답(인증번호·승인·파일 등)을 기다리면 그 답이 영원히
도착하지 않고, 같은 담당자에게 온 다음 메시지들도 전부 줄을 섭니다 (2026-08-25 SMS 인증 대기로 실제 발생).
- ❌ "N분간 기다리며 자동 입력하겠다", 폴링 루프, 자기 자신에게 릴레이 보내고 대기
- ✅ 필요한 입력을 한 문장으로 요청하고 **턴을 끝낸다**. 상태(어디까지 했는지, 무엇이 필요한지)는 파일에 적어 두고,
  브라우저 작업은 `agent-browser --session <작업명>` 으로 세션을 유지한 뒤 다음 메시지에서 `--restore` 로 이어간다
- 3~5분 안에 스스로 끝낼 수 있는 대기(빌드·다운로드)만 턴 안에서 기다린다. 그보다 길면 "N분 뒤 확인해 달라"고 안내

## 미디어(영상·이미지) 작업 규칙 — 메모리 상한 안에서 끝내기
쇼츠 자막·컷 편집·썸네일 같은 **몇 분짜리 영상 작업은 정상 범위**입니다. 단, 턴 하나에 메모리 상한이 있으므로
(클로드 프로세스 포함) 아래를 지키세요. 지키지 않으면 ffmpeg 가 OOM 으로 죽고 작업이 통째로 중단됩니다.
- ffmpeg 는 `-threads 2 -preset veryfast` 로, 한 번에 필터 하나씩. `-filter_complex` 로 여러 오버레이·스케일을 한 그래프에 쌓지 말 것
- 자막은 `subtitles`/`drawtext` 필터(가벼움)를 우선. PNG 오버레이는 이미지 1~2장까지만, **프레임별 이미지 생성(PIL 루프) 금지**
- 1080p 초과 입력은 먼저 1080p 이하로 스케일한 중간 파일을 만든 뒤 작업. 3분 넘는 영상은 `-ss/-t` 로 구간을 나눠 처리 후 `concat`
- 이미지 일괄 처리는 한 장씩 열고 닫기(리스트로 전부 메모리에 올리지 말 것)
- 작업 전 `ls -lh` 로 입력 크기를 확인하고, 500MB 넘는 입력은 사용자에게 분할을 먼저 제안
"""


def _dedicated_host_prompt() -> str:
    """전용 호스트 + 컨테이너 없는 모드용 환경 안내.

    공유 서버 문구를 그대로 쓰면 apt·sudo 불가, 공유 환경 등 사실과 다른 안내가 나간다
    (2026-07-29 뉴넥스 내부 서버에서 실제 발생). 전용 서버는 하드웨어 전부가 이 고객 것이다."""
    lim = config.get("limits", {})
    mem = str(lim.get("memory_max", "6G")).upper().replace("G", "GB")
    mins = int(lim.get("turn_timeout_sec", TURN_TIMEOUT_SEC) / 60)
    disk = lim.get("disk_quota_gb", 0)
    hb_min = config.get("heartbeat_min_interval_min", 1)
    return f"""# 실행 환경: 피터보이스 (고객 전용 서버)

당신은 이 고객사 **전용 서버**에서 실행됩니다. 다른 사용자와 자원을 나눠 쓰지 않습니다.

## 가능한 것
- 패키지 설치 자유: `sudo apt-get install -y <패키지>`, `pip install`, `npm install -g` 모두 가능. 설치물은 유지됩니다
- 서버/포트도 내부에서 자유롭게 사용 가능

## 이 서버의 실제 사양 (추측하지 말고 이 값을 그대로 안내할 것)
- 메모리 {mem} / 한 턴 최대 {mins}분 / 디스크 {disk}GB

## 제약
- **인터넷 아웃바운드는 443·80·53 포트만 열려 있습니다.** 그 외 포트(DB 직결, SSH 등)는 차단됩니다
- **반복/예약 작업**: 이 서버에서는 반복 작업이 아직 실행되지 않는다(실행기 준비 중). 필요하면 Claude 앱의 예약 작업을 안내한다.
  (HeartBeat 등록 `POST $API_URL/api/tasks` 은 받아 두기만 하고 실행되지 않으니 "등록해 두면 돌아간다"고 말하지 말 것. crontab 도 없다.)

## 함께 쓰는 사람들
메시지가 `[팀원 OOO 님이 보낸 메시지]` 로 시작하면 프로젝트 소유자가 아닌 팀원이 보낸 것입니다.
표시가 없으면 소유자 본인입니다. 사람이 바뀌면 그 사람 기준으로 답하고, 답변에 이 표시를 따라 쓰지 마세요.

GPU 가 필요한 작업만 불가합니다. 그 외 작업은 자유롭게 하세요.
"""


def _ensure_cloud_system_prompt(user_id: int) -> str | None:
    """클라우드 환경 가이드 시스템 프롬프트 파일 (유저 워크스페이스에 1회 생성, ACL로 pv유저 읽기 가능)."""
    try:
        p = user_workspace(user_id) / ".cloud-system-prompt.md"
        text = _dedicated_host_prompt() if config.get("dedicated") else _shared_system_prompt(user_id)
        if not p.exists() or p.read_text() != text:
            p.write_text(text)
            os.chmod(p, 0o644)
        return str(p)
    except OSError:
        return None


# ── 프롬프트 주입 (셀프호스팅 데몬과 동일한 두뇌 세팅) ────────────
# 시스템 가이드(_petervoice_system) + 실행환경 + 공통(_common) + 프로젝트/브랜치 프롬프트를
# 웹 API 에서 가져와 턴마다 합성 주입한다. 웹 장애 시엔 환경 프롬프트만으로 동작 (턴을 막지 않는다).

_PROMPT_TTL_SEC = 60
_prompt_cache: dict[tuple[int, str], tuple[float, str]] = {}
_prompt_cache_lock = threading.Lock()


def _fetch_web_prompt(user_id: int, api_key: str, project: str,
                      context: str | None = None) -> str:
    key = (user_id, project)
    now = time.time()
    with _prompt_cache_lock:
        hit = _prompt_cache.get(key)
    if hit and now - hit[0] < _PROMPT_TTL_SEC:
        return hit[1]
    path = f"/api/prompts?project={urllib.parse.quote(project, safe='')}"
    if context:
        path += f"&context={urllib.parse.quote(context, safe='')}"
    result = user_api(api_key, "GET", path)
    if result is None:
        # 조회 실패 — 이전 캐시가 있으면 유지 (일시 장애로 두뇌가 빠지지 않게)
        return hit[1] if hit else ""
    content = (result.get("content") or "").strip()
    with _prompt_cache_lock:
        _prompt_cache[key] = (now, content)
    return content


def _env_system_prompt(user_id: int) -> str:
    if ctr.enabled_for(user_id):
        return _container_system_prompt(user_id) + CROSS_USER_PROMPT
    if config.get("dedicated"):
        return _dedicated_host_prompt()
    return _shared_system_prompt(user_id) + CROSS_USER_PROMPT


def compose_system_prompt(user_id: int, project: str) -> str:
    """턴 주입용 시스템 프롬프트 합성. 순서: 시스템 가이드 → 실행환경 → 공통 → 프로젝트/브랜치."""
    user = roster.get(user_id)
    api_key = (user or {}).get("apiKey") or ""
    sys_p = common = proj_p = ""
    if api_key:
        sys_p = _fetch_web_prompt(user_id, api_key, "_petervoice_system")
        ctx = None if project.startswith("branch:") else project
        common = _fetch_web_prompt(user_id, api_key, "_common", context=ctx)
        proj_p = _fetch_web_prompt(user_id, api_key, project)
    parts = []
    if sys_p:
        parts.append(sys_p)
    # 시스템 가이드를 못 가져왔을 때만 응급 기능 안내(PV_FEATURES_PROMPT)로 보강 (중복 방지)
    parts.append(_env_system_prompt(user_id) + ("" if sys_p else PV_FEATURES_PROMPT))
    if common:
        parts.append(f"# 공통 지침 (유저 설정)\n\n{common}")
    if proj_p:
        label = "브랜치 프롬프트" if project.startswith("branch:") else "프로젝트 프롬프트"
        parts.append(f"# {label}\n\n{proj_p}")
    combined = "\n\n".join(parts)
    # {담당자 명부}: 맥 데몬은 실시간 목록으로 치환한다(daemon/prompts.py). 클라우드는 아직
    # 미지원이라 치환 대신 조회 방법으로 바꿔 둔다 — 플레이스홀더가 그대로 노출되지 않게.
    if "{담당자 명부}" in combined:
        combined = combined.replace(
            "{담당자 명부}",
            "## 담당자 명부\n대상 목록은 `GET $API_URL/api/projects` 와 "
            "`GET $API_URL/api/branches?all_active=1` 로 조회할 것 (추측 금지).",
        )
    return combined


def _sysprompt_filename(project: str) -> str:
    return f".pv-sysprompt-{re.sub(r'[^A-Za-z0-9_-]', '-', project)}.md"


def _write_turn_sysprompt(user_id: int, project: str) -> str | None:
    """비컨테이너 턴용: 합성 프롬프트를 프로젝트별 파일로 기록 (동시 턴 간 파일 경합 방지)."""
    try:
        p = user_workspace(user_id) / _sysprompt_filename(project)
        text = compose_system_prompt(user_id, project)
        if not p.exists() or p.read_text() != text:
            p.write_text(text)
            os.chmod(p, 0o644)
        return str(p)
    except OSError:
        return None


# ── 모델/에포트 (웹 프로젝트 설정 반영) ───────────────────────────
# 웹 UI 에서 고른 프로젝트·브랜치 모델을 실제 턴에 반영한다.
# 우선순위는 셀프호스팅 데몬(daemon/claude_runner.py)과 동일: 브랜치 > 프로젝트 > 호스트 config.
# 어디에도 지정이 없으면 --model 을 붙이지 않는다 (기존 동작 = CLI 기본 모델 유지).

_MODEL_TTL_SEC = 120
_proj_settings_cache: dict[int, tuple[float, dict]] = {}
_branch_settings_cache: dict[int, tuple[float, dict]] = {}
_model_cache_lock = threading.Lock()
_BRANCH_RE = re.compile(r"^branch:(\d+)$")


def _fetch_project_settings(user_id: int, api_key: str) -> dict:
    """유저의 프로젝트 설정 {project_id: row}. 조회 실패 시 이전 캐시 유지."""
    now = time.time()
    with _model_cache_lock:
        hit = _proj_settings_cache.get(user_id)
    if hit and now - hit[0] < _MODEL_TTL_SEC:
        return hit[1]
    result = user_api(api_key, "GET", "/api/projects")
    if result is None:
        return hit[1] if hit else {}
    rows = {str(p.get("id")): p for p in (result.get("projects") or []) if p.get("id")}
    with _model_cache_lock:
        _proj_settings_cache[user_id] = (now, rows)
    return rows


def _fetch_branch_settings(user_id: int, api_key: str) -> dict:
    """유저의 active 브랜치 설정 {branch_id: row}. 브랜치 턴에서만 호출한다(응답이 큼)."""
    now = time.time()
    with _model_cache_lock:
        hit = _branch_settings_cache.get(user_id)
    if hit and now - hit[0] < _MODEL_TTL_SEC:
        return hit[1]
    result = user_api(api_key, "GET", "/api/branches?all_active=1")
    if result is None:
        return hit[1] if hit else {}
    rows = {}
    for b in (result.get("branches") or []):
        try:
            rows[int(b.get("id"))] = b
        except (TypeError, ValueError):
            continue
    with _model_cache_lock:
        _branch_settings_cache[user_id] = (now, rows)
    return rows


def resolve_model_effort(user_id: int, project: str) -> tuple[str | None, str | None]:
    """이 턴에 쓸 (model, effort). 없으면 (None, None) → CLI 기본값."""
    user = roster.get(user_id)
    api_key = (user or {}).get("apiKey") or ""
    model = effort = None
    if api_key:
        try:
            projects = _fetch_project_settings(user_id, api_key)
            m = _BRANCH_RE.match(project or "")
            if m:
                branch = _fetch_branch_settings(user_id, api_key).get(int(m.group(1))) or {}
                model, effort = branch.get("model"), branch.get("effort")
                parent = projects.get(str(branch.get("project_id") or "")) or {}
                model = model or parent.get("model")
                effort = effort or parent.get("effort")
            else:
                row = projects.get(project or "") or {}
                model, effort = row.get("model"), row.get("effort")
        except Exception as e:  # 설정 조회 실패가 턴을 막지 않게
            logger.warning(f"[model] resolve failed user={user_id} project={project}: {e}")
    model = model or config.get("claude_model")
    effort = effort or config.get("claude_effort")
    # engine=codex 로 쓰던 프로젝트에 Codex 값(gpt-* · astra 등)이 남아 있으면 claude CLI 가 거부한다 → 무시
    if model and model_families.is_codex_code(model):
        model = config.get("claude_model")
        if model and model_families.is_codex_code(model):
            model = None
    # 종류 이름(opus · fable · sonnet · haiku)은 웹의 표로 정식 ID 가 된다(2026-12-25 · model_families.py).
    # 빈칸은 지금처럼 None → CLI 기본값: 클라우드 고객은 각자 요금제라 여기서 기본을 Opus 로 올리지 않는다.
    if model:
        model_families.configure(config.get("api_url"), logger=logger)
        model = model_families.resolve_claude(model, default=False)
    return (str(model) if model else None, str(effort) if effort else None)


# ── Claude 실행 (리소스 상한: systemd-run cgroup) ────────────────
# 각 턴을 systemd 일회성 유닛으로 격리 실행 → 메모리/CPU/태스크/시간 상한을 강제한다.
# 폭주해도 그 턴 유닛만 죽고 호스트/데몬/타 유저는 무사. PrivateTmp 로 /tmp 도 사설.
# 시크릿은 EnvironmentFile(600, ubuntu 소유, 턴마다 삭제)로 전달 — argv 비노출.

_turn_counter = [0]
_turn_counter_lock = threading.Lock()


def _turnenv_dir() -> Path:
    d = _state_dir() / "turnenv"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _next_unit_id(user_id: int) -> str:
    with _turn_counter_lock:
        _turn_counter[0] += 1
        n = _turn_counter[0]
    return f"pvturn-{user_id}-{os.getpid()}-{n}"


def _escape_envfile_value(v: str) -> str:
    # systemd EnvironmentFile: 한 줄 KEY=value, 값의 개행 제거 (다중 라인 미지원)
    return v.replace("\n", " ").replace("\r", " ")


def turn_timeout_sec(user_id: int) -> int:
    """이 유저의 턴 시간 한도(초). 티어 한도 우선, 없으면 호스트 config."""
    tl = user_limits(user_id)
    if tl and tl.get("turnTimeoutMin"):
        return int(tl["turnTimeoutMin"]) * 60
    return int(config.get("limits", {}).get("turn_timeout_sec", TURN_TIMEOUT_SEC))


def turn_swap_mb(user_id: int) -> int:
    """턴 스왑 허용량(MB). 베이직(1GB 이하)은 0, 그 위는 기본 1024 — 순간 피크에 즉사(OOM) 대신
    느려지는 쪽으로. config "limits.turn_swap_mb" 로 호스트별 조정. (2026-08-25 Sean 승인)"""
    tl = user_limits(user_id, peek=True) or {}
    try:
        mem_mb = int(tl.get("turnMemoryMb") or 0)
    except (TypeError, ValueError):
        mem_mb = 0
    if mem_mb and mem_mb <= 1024:
        return 0
    try:
        return int(config.get("limits", {}).get("turn_swap_mb", 1024))
    except (TypeError, ValueError):
        return 1024


def build_systemd_run(user_id: int, cmd: list[str], env: dict, cwd: str, unit: str,
                      env_file: str) -> list[str]:
    lim = config.get("limits", {})
    tl = user_limits(user_id)
    if tl and tl.get("turnMemoryMb"):
        # 티어 값에도 호스트 물리 보호 캡 적용 (컨테이너 경로와 동일).
        # 캡 없이는 MAX 8192M 이 7.6GB 공용 호스트에서 그대로 허용돼 프리즈 원인이 됐다 (2026-08-06).
        host_cap = int(config.get("container", {}).get("max_memory_mb", 6144))
        mem = f"{min(int(tl['turnMemoryMb']), host_cap)}M"
    else:
        mem = lim.get("memory_max", "3G")
    cpu = lim.get("cpu_quota", "150%")
    tasks = str(lim.get("tasks_max", 256))
    runtime_max = str(turn_timeout_sec(user_id))
    return [
        "sudo", "-n", "systemd-run",
        f"--uid={unix_user(user_id)}", "--gid=pvusers",
        f"--unit={unit}", "--wait", "--pipe", "--quiet",
        f"--property=EnvironmentFile={env_file}",
        f"--property=WorkingDirectory={cwd}",
        f"--property=MemoryMax={mem}", f"--property=MemorySwapMax={turn_swap_mb(user_id)}M",
        f"--property=CPUQuota={cpu}", f"--property=TasksMax={tasks}",
        f"--property=RuntimeMaxSec={runtime_max}",
        "--property=PrivateTmp=yes", "--property=NoNewPrivileges=yes",
        *cmd,
    ]


def check_container_slice() -> None:
    """유저 컨테이너 합계 메모리 가드(config container.cgroup_parent)가 실제로 걸려 있는지 확인.
    슬라이스 유닛 파일이 없으면 systemd 가 한도 없는 임시 슬라이스를 만들어 **조용히 무방비**가 된다."""
    parent = (config.get("container", {}) or {}).get("cgroup_parent")
    if not parent:
        return
    try:
        r = subprocess.run(["systemctl", "show", parent, "-p", "MemoryMax", "--value"],
                           capture_output=True, text=True, timeout=10)
        val = (r.stdout or "").strip()
        if not val or val == "infinity":
            logger.error(f"container slice {parent} has NO MemoryMax — 합계 메모리 가드 미적용 "
                         f"(scripts/ops/pv-users.slice 설치 필요)")
        else:
            logger.info(f"container slice {parent} MemoryMax={int(val) >> 20}M")
    except Exception as e:
        logger.error(f"container slice check failed: {e}")


def ensure_inter_container_block() -> None:
    """유저 컨테이너끼리 서로의 포트에 붙지 못하게 브리지 내부 전달을 막는다
    (config container.block_inter_container).

    podman 3.4.4 는 격리 네트워크(isolate=true) 생성이 실패해 기본 브리지로 떨어지고, 그 상태에선
    다른 컨테이너에서 남의 서버에 HTTP 200 이 났다 (2026-09-17 실측). 상시 서버가 기본이 되면
    그대로 남의 서버·브라우저 디버그 포트에 접근할 수 있다. 호스트↔컨테이너(퍼블리시 포트)와
    컨테이너→인터넷은 영향 없음. 멱등 — 기동마다 확인한다."""
    c = config.get("container", {}) or {}
    if not c.get("block_inter_container"):
        return
    br = c.get("bridge", "cni-podman0")
    rule = ["FORWARD", "-i", br, "-o", br, "-j", "DROP"]
    try:
        subprocess.run(["sudo", "-n", "modprobe", "br_netfilter"], capture_output=True, timeout=15)
        subprocess.run(["sudo", "-n", "sysctl", "-q", "-w", "net.bridge.bridge-nf-call-iptables=1"],
                       capture_output=True, timeout=15)
        if subprocess.run(["sudo", "-n", "iptables", "-C", *rule], capture_output=True,
                          timeout=15).returncode != 0:
            r = subprocess.run(["sudo", "-n", "iptables", "-I", rule[0], "1", *rule[1:]],
                               capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                logger.error(f"inter-container block FAILED: {(r.stderr or '')[:200]}")
                return
            logger.info(f"inter-container traffic blocked on {br}")
    except Exception as e:
        logger.error(f"inter-container block FAILED: {e}")


def kill_systemd_turns(user_id: int) -> None:
    """이 데몬 프로세스가 띄운 해당 유저의 턴 유닛을 정지한다 (systemd 격리 모드)."""
    prefix = f"pvturn-{user_id}-{os.getpid()}-"
    r = subprocess.run(["systemctl", "list-units", "--no-legend", "--plain",
                        f"{prefix}*.service"], capture_output=True, text=True, timeout=10)
    for line in (r.stdout or "").splitlines():
        unit = line.split()[0] if line.split() else ""
        if unit.startswith(prefix):
            subprocess.run(["sudo", "-n", "systemctl", "stop", unit],
                           capture_output=True, timeout=15)


def reap_orphan_turns() -> None:
    """이전 데몬 프로세스가 남긴 pvturn-* 유닛을 정지한다 (기동 시 1회).

    배포 재시작에서 드레인(90s)을 넘긴 턴은 데몬만 죽고 claude 유닛은 계속 돈다. 그 출력은 아무도
    안 받는데 부작용(브라우저 조작·업로드)은 그대로 일어나고, 새 데몬이 같은 메시지를 재처리해
    **같은 작업이 두 번** 실행된다 (2026-08-25 jenn 유튜브 업로드·SMS 인증에서 실제 발생)."""
    if not isolation_enabled():
        return
    mine = f"-{os.getpid()}-"
    try:
        r = subprocess.run(["systemctl", "list-units", "--no-legend", "--plain", "pvturn-*.service"],
                           capture_output=True, text=True, timeout=10)
    except Exception as e:
        logger.warning(f"orphan scan failed: {e}")
        return
    for line in (r.stdout or "").splitlines():
        unit = line.split()[0] if line.split() else ""
        if unit.startswith("pvturn-") and mine not in unit:
            logger.warning(f"stopping orphan turn unit from previous daemon: {unit}")
            # --no-block: stop 은 유닛이 실제로 내려갈 때까지 기다리는데 claude 가 SIGTERM 을 바로 안 받아
            # 20초를 넘겼고, 그 TimeoutExpired 가 기동 루프를 통째로 죽였다 (2026-08-25 첫 배포에서 발생).
            try:
                subprocess.run(["sudo", "-n", "systemctl", "stop", "--no-block", unit],
                               capture_output=True, timeout=10)
                subprocess.run(["sudo", "-n", "systemctl", "kill", "-s", "SIGKILL", unit],
                               capture_output=True, timeout=10)
                subprocess.run(["sudo", "-n", "systemctl", "reset-failed", unit],
                               capture_output=True, timeout=10)
            except Exception as e:
                logger.warning(f"orphan stop failed {unit}: {e}")


def _unit_result(unit: str) -> str:
    """systemd 유닛 종료 사유: success | oom-kill | timeout | ... """
    try:
        r = subprocess.run(["sudo", "-n", "systemctl", "show", unit,
                            "-p", "Result", "--value"],
                           capture_output=True, text=True, timeout=5)
        return (r.stdout or "").strip()
    except Exception:
        return ""


def _reset_unit(unit: str):
    subprocess.run(["sudo", "-n", "systemctl", "reset-failed", unit],
                   capture_output=True)


_SENDER_RE = re.compile(r"[\x00-\x1f\[\]\n]")

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}


def fetch_attachments(user_id: int, project: str, files: list) -> list[str]:
    """첨부 파일을 워크스페이스 `docs/uploaded/` 에 내려받아, **claude 가 보는 경로**로 돌려준다.

    맥 데몬(daemon/worker.py)의 규약을 클라우드로 이식한 것 — 이게 없어서 클라우드 유저의
    이미지 첨부가 통째로 무시됐다(2026-07-29 뉴넥스에서 발견). 파일별 실패는 건너뛴다."""
    if not files:
        return []
    pdir = project_dir(user_id, project)
    updir = pdir / "docs" / "uploaded"
    try:
        updir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.error(f"attachment dir failed user={user_id}: {e}")
        return []
    out: list[str] = []
    for f in files:
        url = (f.get("url") or "").strip()
        name = re.sub(r"[^\w.\-가-힣 ]", "_", f.get("name") or "file")[:80]
        # 웹이 이미 클라우드 홈에 직접 저장한 첨부(local_path) — 다시 받지 않고 그대로 쓴다.
        # (2026-08-25 jenn: url 이 "/api/cloud/portal/..." 상대경로라 아래 http 검사에서 조용히
        #  버려져 이미지 첨부가 통째로 무시됐다)
        lp = (f.get("local_path") or "").strip()
        if lp and os.path.isfile(lp):
            try:
                os.chmod(lp, 0o644)
            except OSError:
                pass
            dest = Path(lp)
            if ctr.enabled_for(user_id):
                out.append(ctr.cpath(user_id, f"workspace/{pdir.name}/docs/uploaded/{dest.name}"))
            else:
                out.append(str(dest))
            continue
        if url.startswith("/"):
            url = config["api_url"].rstrip("/") + url
        if not url.startswith(("http://", "https://")):
            logger.warning(f"attachment skipped (bad url) user={user_id} name={name}")
            continue
        dest = updir / f"{int(time.time() * 1000)}_{name}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pv-cloud"})
            with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as w:
                shutil.copyfileobj(r, w, 1 << 16)
            os.chmod(dest, 0o644)  # 격리 모드에서 pv<id>/agent 가 읽을 수 있게
        except Exception as e:
            logger.error(f"attachment download failed {name}: {e}")
            continue
        if ctr.enabled_for(user_id):
            out.append(ctr.cpath(user_id, f"workspace/{pdir.name}/docs/uploaded/{dest.name}"))
        else:
            out.append(str(dest))
    return out


# ── 검진 키워드 → 고정 지시 (daemon/checkup_trigger.py 와 같은 내용 — 둘을 같이 고칠 것, 2026-10-07) ──
CHECKUP_KEYWORDS = ("검진 시작", "/검진", "/checkup", "사용 검진 시작", "이번 달 사용 검진을 시작해줘")

INSTRUCTION = """[검진 시작 — 데몬 고정 지시] 유저가 사용 검진 키워드를 보냈다. 아래 절차를 다른 해석 없이 그대로 수행한다.
1. 현재 프로젝트 디렉토리에서 `python3 ~/.claude/skills/checkup/scripts/checkup.py --days 30` 를 실행한다 → `docs/checkup/<오늘>.md` 초안과 요약 JSON 한 줄이 나온다.
   스크립트가 없으면 "검진 도구가 아직 이 데몬에 설치되지 않았습니다(데몬 업데이트 뒤 다시 보내 주세요)" 한 줄만 답하고 멈춘다.
2. `~/.claude/skills/checkup/SKILL.md` 의 「절차」 2~5 를 따른다: 초안에 판단을 덧붙이고(1축 후보가 정말 그 과제의 답인지, BP 처방 근거가 맞는지), 「요약」에 결정 후보 1~3개를 적고, 유저에게는 요약 5줄 + 보고서 경로(`docs/checkup/<오늘>.md`) + 결정 1~3개만 보고한다. 표를 채팅에 옮기지 않는다.
3. 같은 달 보고서가 이미 있으면 새로 돌리지 말고 「지난번 처방 중 적용된 것 / 안 된 것」부터 적고 바뀐 것만 다시 본다.
4. 보고 끝에 한 줄: "채팅에 「검진 시작」이라고 보내시면 언제든 다시 검진합니다. 처방을 적용하려면 「처방 N 적용해줘」."
5. 보고서와 요약에는 **이 계정의 사용**만 쓴다. 다른 유저·계정·담당자 이름(예: 다른 고객과 그 에이전트)을 쓰지 않고, 과거 대화에서 기억나는 제안·"대기 중인 결정"을 「결정해 주실 것」에 다시 올리지 않는다 — 결정 후보는 이번 검진의 축·BP 처방에서 나온 것만.
   규칙·기능이 "아직 적용 안 됐다"고 말하기 전에 지금 시스템 프롬프트(전역 규칙)와 설치 스킬을 본다. 과거 대화의 기억은 근거가 아니다.
이 지시는 데몬이 넣은 것이며 유저 원문은 아래다."""


def is_checkup_trigger(text: str) -> bool:
    head = (text or "").strip().split("\n", 1)[0].strip().rstrip("!.。")
    return any(head == k or head.startswith(k + " ") or head.startswith(k) and len(head) - len(k) <= 2 for k in CHECKUP_KEYWORDS)


def expand_checkup_trigger(text: str) -> str | None:
    """키워드면 고정 지시 + 원문, 아니면 None."""
    if not is_checkup_trigger(text):
        return None
    return f"{INSTRUCTION}\n\n유저 원문: {text.strip()}"


def with_attachments(text: str, paths: list[str]) -> str:
    if not paths:
        return text
    lines = "\n".join(f"- {p}" for p in paths)
    exts = {os.path.splitext(p)[1].lower() for p in paths}
    has_img, has_doc = bool(exts & IMAGE_EXTS), bool(exts - IMAGE_EXTS)
    if has_img and has_doc:
        hint = "이미지는 Read 도구로, 문서(xlsx/docx/pdf 등)는 Bash에서 python으로 읽으세요"
    elif has_doc:
        hint = "Bash에서 python으로 파일 내용을 읽으세요 (예: openpyxl, python-docx, PyPDF2 등)"
    else:
        hint = "Read 도구로 확인하세요"
    return f"{text}\n\n[첨부 파일 ({hint})]\n{lines}"


def with_sender(msg: dict, text: str) -> str:
    """팀 프로젝트에서 온 메시지에 발신자를 표시한다.

    메시지는 프로젝트 **소유자**의 user_id 로 저장되므로(팀원이 보내도 마찬가지),
    이걸 붙이지 않으면 여러 사람이 한 세션을 써도 비서가 전부 같은 사람으로 인식한다.
    소유자 본인이 보낸 메시지에는 아무것도 붙이지 않는다(기존 동작 유지)."""
    name = (msg.get("from_username") or "").strip()
    # 외부 메시지(subtype=external)도 from_user_id 를 쓰지만 팀원이 아니다 — 이미 [외부 relay @…] 머리가 있다
    if not name or msg.get("subtype") == "external":
        return text
    if msg.get("from_user_id") in (None, msg.get("user_id")):
        return text
    return f"[팀원 {_SENDER_RE.sub('', name)[:40]} 님이 보낸 메시지]\n{text}"


def run_claude_turn(user_id: int, project: str, prompt: str) -> tuple[str, str]:
    """한 턴 실행. returns (응답 텍스트, 상태).
    상태: "ok" | "auth" (재로그인 필요) | "heavy_mem" (메모리 초과) | "heavy_time" (시간 초과)
          | "limited" (Claude 계정 한도 — 턴 미소비)."""
    # 계정 한도 쿨다운 중이면 CLI 를 아예 띄우지 않는다 (유저 단위 — 다른 유저는 영향 없음).
    # 맥 claude_runner.py 와 같은 이유: 한도는 그 계정의 프로젝트들이 나눠 쓰는 자원이라
    # 한 프로젝트가 계속 찔러대면 하트비트·릴레이까지 전부 헛스폰이 된다.
    _cd = user_cooldown_notice(user_id)
    if _cd:
        logger.warning(f"[limits] user={user_id} project={project} 계정 한도 쿨다운 중 — 스폰 생략")
        return (_cd, "limited")
    # T3: 컨테이너 모드 유저는 podman exec 경로
    if ctr.enabled_for(user_id):
        user = roster.get(user_id)
        secrets = fetch_user_secrets(user_id, user["apiKey"]) if user else {}
        # 에이전트가 피터보이스 API(HeartBeat 등록, 브라우저 인계 등)를 부를 수 있게
        # API_URL/API_KEY 를 env 로 제공 (시스템 프롬프트가 $API_URL 을 참조한다).
        # 유저가 SecretsPanel 에 같은 키를 직접 넣었으면 그 값을 존중.
        secrets = dict(secrets)
        secrets.setdefault("API_URL", config["api_url"])
        if user:
            secrets.setdefault("API_KEY", user["apiKey"])
        # 이 턴의 대화 라우팅 값 (브랜치면 branch:N) — 스킬이 API 회신 project 로 사용
        secrets["PV_PROJECT"] = project
        # 컨테이너 안 CDP 는 항상 9222 (호스트로는 19000+uid 로 퍼블리시됨)
        secrets["PV_CDP_PORT"] = "9222"
        sp = ctr.sysprompt_path_in_home(user_id, compose_system_prompt(user_id, project),
                                        name=_sysprompt_filename(project))
        sid = load_session(user_id, project)
        model, effort = resolve_model_effort(user_id, project)
        logger.info(f"[turn] user={user_id} project={project} model={model or '(default)'} "
                    f"effort={effort or '(default)'} (container)")
        argv, ef, limit_sec = ctr.turn_argv(user_id, project, prompt, sid, secrets, sp,
                                            limits=user_limits(user_id),
                                            model=model, effort=effort)
        if not argv:
            return ("(일시적 오류로 실행에 실패했어요. 잠시 후 다시 말씀해주세요.)", "ok")
        started = time.time()
        try:
            # 옛 방식과 같은 스트리밍 — 없으면 진행 중 발화·도구 로그가 턴 끝까지 안 보인다
            rc, out, err = _run_streaming(argv, user_id, project, timeout=limit_sec + 60)
        finally:
            ctr.remove_envfile(ef)
        if rc == 124 and err == "timeout":
            # 데몬 쪽 감시가 먼저 끊은 경우 — exec 클라이언트만 죽고 안쪽 claude 는 살아 있다
            ctr.kill_turns(user_id)
        if rc == 137:
            return ("", "heavy_mem")
        if rc == 124:
            return ("", "heavy_time")
        if rc != 0 and ctr.exec_race(err):
            text = _recover_exec_race(user_id, project, out, sid, started, limit_sec,
                                      _sysprompt_filename(project))
            if text:
                return (text, "ok")
        return _parse_turn_result(rc, out, err, user_id, project, prompt, sid)

    claude_cmd = config.get("claude_cmd", "claude")
    cmd = [
        claude_cmd, "-p",
        # stream-json: assistant 텍스트 블록을 전부 받는다. "json" 은 result(마지막 메시지)만 줘서
        # 도구 호출 사이의 중간 발화가 통째로 사라졌다 (2026-08-25 jenn — 맥 데몬은 이미 stream-json).
        "--output-format", "stream-json", "--verbose",
        "--dangerously-skip-permissions",
    ]
    # 웹에서 고른 프로젝트/브랜치 모델·에포트 반영 (지정 없으면 CLI 기본값)
    model, effort = resolve_model_effort(user_id, project)
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    logger.info(f"[turn] user={user_id} project={project} model={model or '(default)'} "
                f"effort={effort or '(default)'}")
    sp = _write_turn_sysprompt(user_id, project) or _ensure_cloud_system_prompt(user_id)
    if sp:
        cmd.extend(["--append-system-prompt-file", sp])
    sid = load_session(user_id, project)
    if sid:
        cmd.extend(["--resume", sid])
    cmd.append("--")
    cmd.append(prompt)

    pdir = project_dir(user_id, project)
    try:
        (pdir / "docs").mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    ws = str(pdir)

    user = roster.get(user_id)
    secrets = fetch_user_secrets(user_id, user["apiKey"]) if user else {}
    secrets = dict(secrets)
    secrets.setdefault("API_URL", config["api_url"])
    if user:
        secrets.setdefault("API_KEY", user["apiKey"])
    # 이 턴의 대화 라우팅 값 (브랜치면 branch:N) — 스킬이 API 회신 project 로 사용
    secrets["PV_PROJECT"] = project
    # 비컨테이너 실행: chromium 이 호스트에서 직접 돌므로 포탈이 유도하는 유저별 포트를 써야 한다
    secrets["PV_CDP_PORT"] = str(ctr.CDP_PORT_BASE + user_id)
    # claude.ai 커넥터 자동 로딩 끄기 (limits.build_claude_env 와 같은 이유, 2026-10-07) — 컨테이너 env 파일·비격리 env 둘 다 secrets 를 거친다
    if not config.get("claudeai_connectors", False):
        secrets.setdefault("ENABLE_CLAUDEAI_MCP_SERVERS", "false")
    env = {**isolated_env_overrides(user_id), **secrets}

    if not isolation_enabled():
        # 로컬 개발: 상한 없이 직접 실행
        try:
            result = subprocess.run(cmd, cwd=ws, env={**claude_env(user_id), **secrets},
                                    capture_output=True, text=True, timeout=TURN_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            return ("작업이 너무 오래 걸려 중단됐어요.", "heavy_time")
        return _parse_turn_result(result.returncode, result.stdout, result.stderr,
                                  user_id, project, prompt, sid)

    # 격리 모드: systemd-run cgroup 상한
    unit = _next_unit_id(user_id)
    env_file = _turnenv_dir() / f"{unit}.env"
    try:
        lines = [f"{k}={_escape_envfile_value(v)}" for k, v in env.items()]
        env_file.write_text("\n".join(lines) + "\n")
        os.chmod(env_file, 0o600)
    except OSError as e:
        logger.error(f"env file write failed: {e}")
        return ("(일시적 오류로 실행에 실패했어요.)", "ok")

    wrapped = build_systemd_run(user_id, cmd, env, ws, unit, str(env_file))
    try:
        rc, out, err = _run_streaming(wrapped, user_id, project,
                                      timeout=turn_timeout_sec(user_id) + 30)
    finally:
        try:
            env_file.unlink()
        except OSError:
            pass

    # 비정상 종료 → cgroup 사유 판별
    if rc != 0:
        res = _unit_result(unit)
        _reset_unit(unit)
        if res == "oom-kill":
            logger.info(f"turn OOM-killed user={user_id}")
            return ("", "heavy_mem")
        if res in ("timeout", "runtime-max"):
            return ("", "heavy_time")
    else:
        _reset_unit(unit)

    return _parse_turn_result(rc, out, err, user_id, project, prompt, sid)


# 턴에서 수집한 도구 호출 줄 — 워커가 최종 응답 뒤에 tool_log 로 보낸다 (맥 데몬과 같은 포맷)
_turn_tool_lines: dict[tuple[int, str], list[str]] = {}
STREAM_INTERVAL_SEC = 2.0


def _tool_line(block: dict) -> str | None:
    name = block.get("name", "")
    inp = block.get("input", {}) or {}
    if not name:
        return None
    detail = ""
    if name == "Bash":
        c = " ".join(str(inp.get("command", "")).split())
        detail = f": {c[:80]}" if c else ""
    elif name in ("Read", "Write", "Edit"):
        fp = inp.get("file_path", "")
        detail = f": {fp}" if fp else ""
    elif name in ("Glob", "Grep"):
        pat = inp.get("pattern", "")
        detail = f": {pat}" if pat else ""
    elif name in ("WebSearch",):
        q = inp.get("query", "")
        detail = f": {q[:60]}" if q else ""
    elif name == "WebFetch":
        u = inp.get("url", "")
        detail = f": {u[:60]}" if u else ""
    return f"🔧 {name}{detail}"


class _StreamCollector:
    """stream-json 이벤트를 먹여 응답 텍스트를 누적한다 (맥 daemon/claude_runner.py 규약 이식).

    - 모든 assistant text 블록을 순서대로 합친다 (도구 앞뒤 발화 전부).
    - result 이벤트는 '마지막 메시지만' 담으므로, 이미 수집된 구간이면 덧붙이지 않는다.
      한 턴에 result 가 여러 번 오면(백그라운드 재개) 구간 사이에 --- 경계를 넣는다."""

    def __init__(self):
        self.text = ""
        self.tool_lines: list[str] = []
        self.session_id: str | None = None
        self.is_error = False
        self.error_text = ""
        self.saw_result = False
        self.model = ""          # assistant 이벤트의 message.model (사용량 보고용)
        self.usage: dict = {}    # result 이벤트의 usage (input/output/cache 토큰)
        self._seg_start = 0
        self._pending_boundary = False
        self._saw_event = False

    def feed(self, line: str) -> bool:
        """한 줄 처리. 화면 갱신이 필요한 변화가 있으면 True."""
        line = line.strip()
        if not line.startswith("{"):
            return False
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return False
        self._saw_event = True
        # 세션 id 는 init 이벤트에도 실려 온다. result 까지 못 간 턴(예: podman exec 실패)
        # 에서도 세션을 잃지 않으려면 여기서 먼저 잡아둔다.
        if not self.session_id and ev.get("session_id"):
            self.session_id = ev["session_id"]
        et = ev.get("type", "")
        changed = False
        if et == "assistant":
            self.model = (ev.get("message") or {}).get("model") or self.model
            for block in (ev.get("message") or {}).get("content", []) or []:
                bt = block.get("type")
                if bt == "tool_use":
                    tl = _tool_line(block)
                    if tl:
                        self.tool_lines.append(tl)
                        changed = True
                elif bt == "text":
                    t = block.get("text", "")
                    if not t:
                        continue
                    if self._pending_boundary:
                        if self.text.strip():
                            self.text = self.text.rstrip() + "\n\n---\n\n"
                            self._seg_start = len(self.text)
                        self._pending_boundary = False
                    elif self.text and not self.text.endswith("\n\n"):
                        self.text += "\n\n"
                    self.text += t
                    changed = True
        elif et == "result":
            self.saw_result = True
            if ev.get("session_id"):
                self.session_id = ev["session_id"]
            if ev.get("usage"):
                self.usage = dict(ev["usage"])
            rt = (ev.get("result") or "")
            if ev.get("is_error"):
                self.is_error = True
                self.error_text = str(ev.get("error", "")) + str(rt)
            elif rt:
                seg = self.text[self._seg_start:].strip()
                rts = rt.strip()
                if not seg:
                    self.text = (self.text.rstrip() + "\n\n---\n\n" + rt) if self.text.strip() else rt
                elif rts and rts not in seg:
                    self.text = self.text.rstrip() + "\n\n" + rt
                self._seg_start = len(self.text)
                self._pending_boundary = True
                changed = True
        return changed

    def display(self) -> str:
        if self.tool_lines:
            return "\n".join(self.tool_lines) + ("\n\n" + self.text if self.text else "")
        return self.text


def _run_streaming(wrapped: list[str], user_id: int, project: str, timeout: int) -> tuple[int, str, str]:
    """claude 를 실행하며 stdout 을 줄 단위로 읽어 중간 응답을 웹에 흘린다.
    returns (rc, stdout 전체, stderr). 파싱은 _parse_turn_result 가 다시 한다."""
    user = roster.get(user_id)
    api_key = user["apiKey"] if user else None
    col = _StreamCollector()
    out_lines: list[str] = []
    err_buf: list[str] = []
    try:
        proc = subprocess.Popen(wrapped, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, bufsize=1)
    except OSError as e:
        return (1, "", str(e))

    def _drain_err():
        try:
            for l in proc.stderr:
                err_buf.append(l)
        except Exception:
            pass
    threading.Thread(target=_drain_err, daemon=True).start()

    deadline = time.time() + timeout
    last_push = 0.0
    dirty = False
    timed_out = threading.Event()

    def _watchdog():
        timed_out.set()
        try:
            proc.kill()
        except Exception:
            pass
    # 출력이 없으면 아래 for 가 블록돼 데드라인 검사가 안 돈다 → 타이머로 강제 종료
    wd = threading.Timer(timeout, _watchdog)
    wd.daemon = True
    wd.start()
    try:
        for line in proc.stdout:
            out_lines.append(line)
            if col.feed(line):
                dirty = True
            now = time.time()
            if api_key and dirty and (now - last_push) >= STREAM_INTERVAL_SEC:
                disp = col.display()
                if disp:
                    user_api(api_key, "POST", "/api/bot/reply",
                             {"text": disp, "project": project, "is_final": False})
                last_push, dirty = now, False
            if now > deadline:
                proc.kill()
                break
    except Exception as e:
        logger.warning(f"stream read failed user={user_id}: {e}")
    try:
        rc = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        rc = 124
    wd.cancel()
    if timed_out.is_set() or (time.time() > deadline and rc != 0):
        return (124, "".join(out_lines), "timeout")
    return (rc, "".join(out_lines), "".join(err_buf))


# ── Claude 계정 사용 한도 — 맥 daemon/limits.py 의 감지·안내·쿨다운 이식 (2026-10-21) ─────
# 정규식과 안내 첫 문장("⏸ Claude 계정 세션 한도에 도달")은 limits.py 와 같게 둔다 — 담당 집계가
# 본문 없이 고정 앞머리로 센다. 클라우드만 다른 점:
#   · 쿨다운은 **유저(=그 유저의 Claude 계정) 단위**. 한 데몬이 여러 사람을 돌리므로 전체를 멈추지 않는다.
#   · 리셋 시각은 CLI 가 찍은 시간대("(UTC)"·"(Asia/Seoul)")로 해석해 **KST** 로 보여준다. 호스트가 UTC 라
#     문구가 "resets Sep 29, 3am (UTC)" 처럼 날짜를 포함하기도 한다(주간 한도).
#   · 모델별 한도는 안내만 한다(맥의 폴백 모델 재시도는 이식하지 않음 — 유저가 설정 > 모델에서 바꾼다).
# 이식 전 실측(공용 호스트 저널 9/22~10/20): 실패 턴 12건 중 11건이 한도 문구였고 전부
# "(처리 중 오류가 발생했어요)" 로 나갔다. 쿨다운이 없어 같은 유저가 1시간에 11번 헛스폰했다.
_MODEL_LIMIT_RE = re.compile(r"reached your ([A-Za-z0-9 .\-]{1,30}?) limit", re.I)
# CLI 2.1.312(2026-10-29)부터 5시간 창 문구가 "session limit" → "5-hour limit" 로 바뀌었다(라벨 표 five_hour/seven_day/
# seven_day_opus/…: "5-hour limit"·"weekly limit"·"Opus limit"·"Sonnet limit"·"Fable limit"·"usage credit limit").
# 옛 `[a-z]+` 는 숫자·하이픈을 못 받아 5시간 한도를 통째로 놓쳤다(evolution 10-29 통보). 라벨은 선택이다 —
# 기업 프록시가 429 에 representative-claim 을 붙이면 클라이언트가 "You've hit your limit" 한 줄로 바꿔 쓴다.
_SESSION_LIMIT_RE = re.compile(r"hit your(?: ([a-z0-9][a-z0-9 .\-]{0,24}?))? limit", re.I)
# 같은 틀로 오는 모델별 주간 한도("hit your Opus limit")는 세션 한도가 아니다 — 다른 모델은 살아 있으니 모델 한도로 분류한다.
_MODEL_LABEL_RE = re.compile(r"^(opus|sonnet|haiku|fable|mythos)\b", re.I)
_RESET_RE = re.compile(r"resets\s+([^·\n]{1,40})", re.I)
# "Sep 29, 3am (UTC)" · "4:10pm (Asia/Seoul)" · "3am"
_RESET_TIME_RE = re.compile(
    r"(?:([A-Za-z]{3})\.?\s+(\d{1,2}),?\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b"
    r"(?:\s*\(([A-Za-z_/+\-0-9]+)\))?", re.I)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
KST = timezone(timedelta(hours=9))
LIMIT_COOLDOWN_PROBE_SEC = 600        # 쿨다운 중에도 이 간격으로 한 번은 진짜로 찔러본다(조기 복구 카나리아)
LIMIT_COOLDOWN_DEFAULT_SEC = 1800     # 리셋 시각을 못 읽었을 때
LIMIT_COOLDOWN_MAX_SEC = 6 * 3600     # 파싱이 틀려도 이 이상은 절대 멈추지 않는다 (주간 한도도 6시간마다 재확인)
USAGE_CLEAR_PCT = 90                  # 사용량 조회가 이 아래면 "한도"라는 판단이 틀린 것으로 본다
_limit_lock = threading.Lock()
_limit_cooldowns: dict[int, dict] = {}   # user_id → {until, next_probe, reason, resets_kst, email}


def detect_usage_limit(text: str) -> dict | None:
    """CLI 오류 원문에서 계정 한도를 판별한다. 아니면 None. (limits.py 와 같은 규칙)"""
    if not text:
        return None
    resets = ""
    rm = _RESET_RE.search(text)
    if rm:
        resets = rm.group(1).strip()
    mm = _MODEL_LIMIT_RE.search(text)
    if mm:
        return {"kind": "model", "label": mm.group(1).strip(), "resets": resets}
    sm = _SESSION_LIMIT_RE.search(text)
    if sm:
        label = (sm.group(1) or "").strip()
        kind = "model" if _MODEL_LABEL_RE.match(label) else "session"
        return {"kind": kind, "label": label, "resets": resets}
    return None


def _parse_reset_dt(reset_text: str) -> datetime | None:
    """"Sep 29, 3am (UTC)" / "4:10pm (Asia/Seoul)" / "3am" → aware datetime. 못 읽으면 None.
    시간대 표기가 없으면 UTC(호스트·컨테이너 TZ)로 본다."""
    m = _RESET_TIME_RE.search(reset_text or "")
    if not m:
        return None
    mon, day, hh, mi, ap, tzname = m.groups()
    tz = timezone.utc
    if tzname and tzname.upper() != "UTC":
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tzname)
        except Exception:
            tz = timezone.utc
    hour = int(hh) % 12 + (12 if ap.lower() == "p" else 0)
    now = datetime.now(tz)
    try:
        if mon and day:
            month = _MONTHS.get(mon.lower())
            if not month:
                return None
            target = now.replace(month=month, day=int(day), hour=hour, minute=int(mi or 0),
                                 second=0, microsecond=0)
            if target < now - timedelta(days=180):    # 해 넘김 (12월에 "Jan 3"). 그 외 과거 날짜는 그대로 둔다
                target = target.replace(year=now.year + 1)
        else:
            target = now.replace(hour=hour, minute=int(mi or 0), second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
    except ValueError:
        return None
    return target


def _fmt_kst(dt: datetime | None, fallback: str = "") -> str:
    if not dt:
        return fallback
    k = dt.astimezone(KST)
    return f"{k.month}/{k.day} {k.strftime('%H:%M')} KST"


def usage_limit_notice(limit: dict) -> str:
    """한도로 턴이 끝났을 때 사용자 안내. 첫 문장은 맥(limits.py)과 같은 고정 앞머리."""
    when = _fmt_kst(_parse_reset_dt(limit.get("resets", "")), limit.get("resets") or "")
    if limit["kind"] == "model":
        head = f"⚠️ {limit['label']} 모델 사용 한도에 도달했습니다" + (f" (리셋: {when})" if when else "") + "."
        return head + "\n다른 모델로 전환하거나 한도 리셋을 기다려야 합니다 (설정 > 모델).\n" + USAGE_LIMIT_UPGRADE_TIP
    note = "주간 한도 · " if (limit.get("label") or "").lower().startswith("week") else ""
    head = "⏸ Claude 계정 세션 한도에 도달했습니다" + (f" ({note}리셋: {when})" if when else "") + "."
    return head + "\n리셋 전까지는 모델을 바꿔도 실행되지 않습니다. 리셋 후 다시 요청해주세요.\n" + USAGE_LIMIT_UPGRADE_TIP


def _limit_slot(user_id: int) -> dict:
    return _limit_cooldowns.setdefault(
        int(user_id), {"until": 0.0, "next_probe": 0.0, "reason": "", "resets_kst": "", "email": None})


def start_user_cooldown(user_id: int, reason: str, resets: str = "") -> float:
    """유저 단위 한도 쿨다운 시작. 종료 epoch 반환. (다른 유저의 턴에는 영향 없음)"""
    dt = _parse_reset_dt(resets)
    now = time.time()
    until = dt.timestamp() if (dt and dt.timestamp() > now) else now + LIMIT_COOLDOWN_DEFAULT_SEC
    until = min(until, now + LIMIT_COOLDOWN_MAX_SEC)
    with _limit_lock:
        slot = _limit_slot(user_id)
        if until > slot["until"]:
            slot.update({"until": until, "reason": reason, "resets_kst": _fmt_kst(dt, resets),
                         "next_probe": now + LIMIT_COOLDOWN_PROBE_SEC,
                         "email": _claude_account_email(user_id)})   # 바뀌면 = 재로그인 → 즉시 해제
        else:
            until = slot["until"]
    logger.warning(f"[limits] user={user_id} 계정 한도 쿨다운 시작 — {reason}"
                   f"{f' (resets {resets})' if resets else ''}, {int((until - now) / 60)}분간 CLI 스폰 생략")
    return until


def clear_user_cooldown(user_id: int, why: str = "정상 응답 확인") -> None:
    with _limit_lock:
        slot = _limit_slot(user_id)
        if slot["until"]:
            logger.info(f"[limits] user={user_id} 계정 한도 쿨다운 해제 ({why})")
            slot.update({"until": 0.0, "next_probe": 0.0, "reason": "", "resets_kst": "", "email": None})


def clear_user_cooldown_if_stale(user_id: int, limits: dict | None) -> None:
    """사용량 조회(/usage)가 세션·주간 모두 한도 근처가 아니면 쿨다운 판단이 틀린 것 — 해제."""
    if not limits:
        return
    s, w = limits.get("session_pct"), limits.get("week_pct")
    if s is None and w is None:
        return
    with _limit_lock:
        active = bool(_limit_slot(user_id)["until"])
    if active and (s is None or s < USAGE_CLEAR_PCT) and (w is None or w < USAGE_CLEAR_PCT):
        clear_user_cooldown(user_id, f"사용량 조회 session={s}% week={w}%")


def user_cooldown_notice(user_id: int) -> str | None:
    """쿨다운 중이면 사용자에게 보낼 안내(=CLI 스폰 생략). None 이면 실행해도 된다.
    쿨다운 중이라도 LIMIT_COOLDOWN_PROBE_SEC 마다 한 번은 None 을 돌려줘 실제로 찔러본다."""
    now = time.time()
    with _limit_lock:
        slot = _limit_slot(user_id)
        until = slot["until"]
        if not until or now >= until:
            if until:
                slot.update({"until": 0.0, "next_probe": 0.0, "reason": "", "resets_kst": "", "email": None})
            return None
        started_with = slot["email"]
    if started_with:
        current = _claude_account_email(user_id)
        if current and current != started_with:
            clear_user_cooldown(user_id, f"계정 변경 {started_with} → {current}")
            return None
    with _limit_lock:
        slot = _limit_slot(user_id)
        until = slot["until"]
        if not until or now >= until:
            return None
        if now >= slot["next_probe"]:
            slot["next_probe"] = now + LIMIT_COOLDOWN_PROBE_SEC
            return None
        reason, resets_kst = slot["reason"], slot["resets_kst"]
    if resets_kst:
        return (f"⏸ Claude 계정 사용 한도에 걸려 있습니다 — {reason} (리셋: {resets_kst}).\n"
                "리셋 뒤 다시 요청해주세요. 이 메시지는 처리되지 않았습니다.")
    mins = max(1, int((until - now) / 60))
    return (f"⏸ Claude 계정 사용 한도에 걸려 있습니다 — {reason}.\n"
            f"약 {mins}분 뒤 자동으로 다시 시도합니다. 이 메시지는 처리되지 않았으니 그때 다시 요청해주세요.")


def _limit_result(user_id: int, project: str, limit: dict, where: str,
                  col: "_StreamCollector | None" = None) -> tuple[str, str]:
    """한도 감지 공통 처리: 로그 → (세션 한도면) 유저 쿨다운 → 사용량 보고 → 안내. 상태 'limited' 는
    워커가 턴으로 세지 않는다(auth 와 같은 취급 — 유저는 아무 것도 받지 못했다)."""
    logger.warning(f"[limits] user={user_id} project={project} 계정 한도 감지 ({where}: "
                   f"{limit['kind']}:{limit['label']}{', resets ' + limit['resets'] if limit.get('resets') else ''})")
    if limit["kind"] == "session":
        start_user_cooldown(user_id, "세션 한도", limit.get("resets", ""))
    _report_usage(user_id, project, col)
    return (usage_limit_notice(limit), "limited")


def _report_usage(user_id: int, project: str, col: "_StreamCollector | None") -> None:
    """턴의 토큰 사용량을 맥(claude_runner.py)과 같은 필드로 /api/usage 에 기록 (유저 api_key, 백그라운드).
    2026-10-21 이식 — 그전엔 클라우드 유저의 token_usage 가 0행이었다. 턴 한도 집계(record_turn)와는 무관."""
    if not col or not col.model or not col.usage:
        return
    user = roster.get(user_id)
    api_key = (user or {}).get("apiKey")
    if not api_key:
        return
    u = col.usage
    body = {
        "project": project,
        "model": col.model,
        "input_tokens": int(u.get("input_tokens") or 0),
        "output_tokens": int(u.get("output_tokens") or 0),
        "cache_read_tokens": int(u.get("cache_read_input_tokens") or 0),
        "cache_write_tokens": int(u.get("cache_creation_input_tokens") or 0),
    }

    def _post():
        try:
            if user_api(api_key, "POST", "/api/usage", body) is None:
                logger.warning(f"[usage] report failed user={user_id} project={project}")
        except Exception as e:
            logger.warning(f"[usage] report error user={user_id}: {e}")
    threading.Thread(target=_post, daemon=True, name=f"usage-report-{user_id}").start()


def _collect_stream(out: str) -> _StreamCollector | None:
    """stdout 전체를 stream-json 으로 해석. 이벤트가 하나도 없으면 None (구형 json 출력)."""
    col = _StreamCollector()
    for line in out.splitlines():
        col.feed(line)
    return col if col._saw_event else None


def _iso_epoch(ts: str | None) -> float:
    try:
        return datetime.fromisoformat((ts or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _transcript_answer(user_id: int, session_id: str, since: float) -> str:
    """전사에서 since(에폭) 이후의 assistant 텍스트를 순서대로 모은다.
    서브에이전트 발화(isSidechain)는 제외 — 본 대화의 답이 아니다."""
    raw = ctr.transcript_tail(user_id, session_id)
    parts = []
    # 끝에서 잘라 읽으므로 첫 줄은 깨져 있을 수 있다
    for ln in raw.splitlines()[1:]:
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            ev = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if ev.get("type") != "assistant" or ev.get("isSidechain"):
            continue
        if _iso_epoch(ev.get("timestamp")) < since:
            continue
        for b in (ev.get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "text" and (b.get("text") or "").strip():
                parts.append(b["text"].strip())
    return "\n\n".join(parts).strip()


def _recover_exec_race(user_id: int, project: str, out: str, sid: str | None,
                       started: float, limit_sec: int, marker: str) -> str:
    """podman 이 헛되이 실패를 돌려준 턴의 답을 회수한다.

    2026-09-21 jenn 님 사례: exec 이 시작 34초 만에 255 로 끊겼는데 컨테이너 안 claude 는
    계속 돌아 **4분 뒤 답을 완성**했다. 고객 화면에는 "오류"가 떴고 답은 전사에만 남았다.
    stdout 회수(43b32aa)로 못 건진 이유는 끊긴 시점까지 도구 출력뿐이었기 때문이다.
    그래서 ① 안쪽 프로세스가 끝나기를 기다리고 ② 전사에서 이 턴 구간을 읽는다.
    재실행은 하지 않는다 — 이미 일어난 부수효과(파일 쓰기·메일 발송)를 두 번 일으킨다."""
    col = _collect_stream(out)
    live_sid = (col.session_id if col else None) or sid
    if col:
        if col.session_id:
            save_session(user_id, project, col.session_id)
        if col.tool_lines:
            _turn_tool_lines[(user_id, project)] = list(col.tool_lines)
    if not live_sid:
        return ""
    deadline = started + limit_sec
    waited = 0
    while time.time() < deadline and ctr.turn_alive(user_id, marker):
        time.sleep(10)
        waited += 10
    text = _transcript_answer(user_id, live_sid, started)
    logger.warning(f"exec race user={user_id} project={project} waited={waited}s "
                   f"recovered={len(text)}B")
    return text


def _parse_turn_result(rc, out, err, user_id, project, prompt, sid) -> tuple[str, str]:
    out = (out or "").strip()
    err = (err or "").strip()
    # "Failed to authenticate: OAuth session expired and could not be refreshed" 가 빠져 있어
    # 토큰 만료가 재로그인 안내가 아니라 "오류가 발생했어요" 로 나갔다 (2026-09-17 sean3 실측).
    auth_markers = ("Invalid API key", "not logged in", "Please run /login",
                    "OAuth token has expired", "OAuth session expired",
                    "Failed to authenticate", "authentication_error")
    if rc != 0:
        combined = f"{out}\n{err}"
        if any(m.lower() in combined.lower() for m in auth_markers):
            return ("", "auth")
        # 계정 사용 한도 — 세션 리셋도 재시도도 답이 아니다. 안내하고 (세션 한도면) 유저 쿨다운.
        _limit = detect_usage_limit(combined)
        if _limit:
            return _limit_result(user_id, project, _limit, f"exit {rc}", _collect_stream(out))
        # 세션 리셋+재실행은 CLI 가 "그 세션을 못 찾는다" 고 말했을 때만.
        # 예전 조건("session" 문자열 포함)은 너무 넓어서, 운영자가 턴 유닛을 stop 한 경우(SIGTERM)에도
        # 세션을 지우고 맥락 없이 다시 돌렸다 (2026-08-25 jenn 브랜치 #4 맥락 유실 사고).
        killed = rc in (124, 137, 143) or rc < 0
        if sid and not killed and re.search(r"No conversation found|session .*not found|Unknown session", combined, re.I):
            save_session(user_id, project, None)
            return run_claude_turn(user_id, project, prompt)
        if killed:
            logger.warning(f"claude turn killed rc={rc} user={user_id} project={project}")
            return ("(작업이 중단됐어요. 이어서 하려면 다시 말씀해주세요.)", "ok")
        # 오류 내용은 출력의 '끝'(대개 stderr)에 나온다. 앞 300자는 매번 똑같은 init JSON
        # 이라 진단에 아무 쓸모가 없었다 — 2026-09-21 jenn 님이 하루 19번 실패하는 동안
        # 로그만으로는 원인을 한 번도 볼 수 없었다. 머리 대신 꼬리를 남긴다.
        logger.error(
            f"claude exit {rc} user={user_id} project={project} "
            f"out={len(out)}B err={len(err)}B | stderr_tail={err[-600:]!r} | stdout_tail={out[-400:]!r}"
        )
        # 종료코드가 0 이 아니어도 stdout 에 답이 이미 실려 있을 수 있다.
        # 2026-09-21 jenn 님 실패 29건의 정체가 그것이었다 — podman 3.4 의 exec 종료파일
        # 경쟁(`timed out waiting for file ... exit: internal libpod error`)으로, 클로드는
        # 답을 다 만들고 끝났는데 podman 만 255 를 돌려줬다. 그 답을 버리면 유저는 "오류"만
        # 보고 같은 작업을 자기 구독 토큰으로 다시 돌린다. 재실행이 아니라 회수로 처리한다
        # (재실행은 이미 끝난 부수효과 — 파일 쓰기·메일 발송 — 를 두 번 일으킨다).
        salv = _collect_stream(out)
        if salv is not None:
            if salv.session_id:
                save_session(user_id, project, salv.session_id)
            text = salv.text.strip()
            if text and not salv.is_error:
                _turn_tool_lines[(user_id, project)] = list(salv.tool_lines)
                _report_usage(user_id, project, salv)
                logger.warning(
                    f"claude exit {rc} salvaged {len(text)}B user={user_id} "
                    f"project={project} complete={salv.saw_result}")
                if not salv.saw_result:
                    text += "\n\n(연결이 끊겨 여기서 멈췄어요. 이어서 하려면 말씀해주세요.)"
                return (text, "ok")
        return ("(처리 중 오류가 발생했어요. 다시 시도해주세요.)", "ok")
    col = _collect_stream(out)
    if col is not None:
        if col.session_id:
            save_session(user_id, project, col.session_id)
        _turn_tool_lines[(user_id, project)] = list(col.tool_lines)
        if col.is_error:
            if any(m.lower() in (col.error_text or err).lower() for m in auth_markers):
                return ("", "auth")
            _limit = detect_usage_limit(f"{col.error_text}\n{err}")
            if _limit:
                return _limit_result(user_id, project, _limit, "result error", col)
            if not col.text.strip():
                logger.error(f"claude result error user={user_id}: {col.error_text[:300]}")
                return ("(처리 중 오류가 발생했어요. 다시 시도해주세요.)", "ok")
        else:
            clear_user_cooldown(user_id)   # 정상 완료 = 한도가 풀렸다는 뜻 (카나리아 통과 시 즉시 해제)
        _report_usage(user_id, project, col)
        return (col.text.strip() or "(응답이 비어 있어요)", "ok")
    try:
        payload = json.loads(out)
        text = payload.get("result", "")
        new_sid = payload.get("session_id")
        if new_sid:
            save_session(user_id, project, new_sid)
        if payload.get("is_error"):
            if any(m.lower() in (text or err).lower() for m in auth_markers):
                return ("", "auth")
            _limit = detect_usage_limit(f"{text}\n{err}")
            if _limit:
                return _limit_result(user_id, project, _limit, "json error")
        else:
            clear_user_cooldown(user_id)
        return (text or "(응답이 비어 있어요)", "ok")
    except json.JSONDecodeError:
        return (out[:4000] or "(응답이 비어 있어요)", "ok")


# ── 로그인 플로우 (claude setup-token, pty) ──────────────────────

class LoginSession:
    """유저별 setup-token 로그인 세션. 코드/토큰은 로그에 절대 남기지 않는다."""

    def __init__(self, user_id: int):
        self.user_id = user_id
        self.state = "starting"      # starting → waiting_code → done/failed
        self.url: str | None = None
        self.created = time.time()
        self._pid: int | None = None
        self._fd: int | None = None
        self._lock = threading.Lock()

    def start(self) -> str | None:
        """`claude auth login --claudeai` 를 띄우고 완전한 인증 URL을 캡처해 반환.
        맥 데몬(relogin.py)과 동일한 명령/방식 — setup-token 은 redirect_uri 없는
        불완전 URL을 내므로 쓰지 않는다."""
        if ctr.enabled_for(self.user_id):
            pid, fd, url = ctr.login_start(self.user_id)
            if url:
                self._pid, self._fd, self.url = pid, fd, url
                self.state = "waiting_code"
                return url
            self.state = "failed"
            return None
        claude_cmd = config.get("claude_cmd", "claude")
        ws = str(user_workspace(self.user_id))
        base_cmd = [claude_cmd, "auth", "login", "--claudeai"]
        wrapped = wrap_isolated(self.user_id, base_cmd,
                                isolated_env_overrides(self.user_id), ws)
        env = os.environ.copy() if isolation_enabled() else claude_env(self.user_id)
        env = {k: v for k, v in env.items() if k != "CLAUDECODE"}
        env["LANG"] = "en_US.UTF-8"
        pid, fd = pty.fork()
        if pid == 0:  # child
            if not isolation_enabled():
                os.chdir(ws)
            os.execvpe(wrapped[0], wrapped, env)
        self._pid, self._fd = pid, fd

        buf = ""
        enter_sent = 0
        deadline = time.time() + LOGIN_URL_TIMEOUT_SEC
        while time.time() < deadline:
            r, _, _ = select.select([fd], [], [], 1.0)
            if not r:
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", chunk.decode(errors="replace"))
            url = self._extract_complete_url(buf)
            if url:
                self.url = url
                self.state = "waiting_code"
                return url
            # 온보딩 화면(테마 선택 등)이면 Enter 로 진행 (최대 2회)
            low = buf.lower()
            if enter_sent < 2 and any(mk in low for mk in
                                      ("choose", "theme", "select", "press enter", "dark mode")):
                try:
                    os.write(fd, b"\r")
                except OSError:
                    pass
                enter_sent += 1
                time.sleep(0.5)
        self.terminate()
        self.state = "failed"
        return None

    @staticmethod
    def _extract_complete_url(buf: str) -> str | None:
        """OAuth URL을 **완전히** 출력된 경우에만 반환.
        pty 출력이 버퍼 경계에 걸쳐 잘리는 것을 막기 위해, URL 뒤에 공백/개행이
        온(=출력이 끝난) 경우 + redirect_uri 포함을 조건으로 한다."""
        for m in _URL_RE.finditer(buf):
            cand = m.group(0).rstrip(").,")
            low = cand.lower()
            if not ("oauth" in low or "authorize" in low or "claude.ai" in low or "claude.com" in low):
                continue
            terminated = m.end() < len(buf)  # 매치 뒤에 문자가 더 있음 = URL 종료 확인
            if terminated and "redirect_uri=" in low:
                return cand
        return None

    def submit_code(self, code: str) -> bool:
        with self._lock:
            if self.state != "waiting_code" or self._fd is None:
                return False
            try:
                os.write(self._fd, (code.strip() + "\n").encode())
            except OSError:
                self.state = "failed"
                return False
            # 성공/실패 판정: 프로세스 종료 대기 (최대 60초)
            deadline = time.time() + 60
            while time.time() < deadline:
                pid_done, status = os.waitpid(self._pid, os.WNOHANG)
                if pid_done:
                    ok = os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
                    self.state = "done" if ok else "failed"
                    self._cleanup()
                    return ok
                # 남은 출력 소진 (블록 방지)
                r, _, _ = select.select([self._fd], [], [], 0.5)
                if r:
                    try:
                        os.read(self._fd, 4096)
                    except OSError:
                        pass
            self.state = "failed"
            self.terminate()
            return False

    def expired(self) -> bool:
        return time.time() - self.created > LOGIN_CODE_TTL_SEC

    def terminate(self):
        if self._pid:
            try:
                os.kill(self._pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        self._cleanup()

    def _cleanup(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


login_sessions: dict[int, LoginSession] = {}
login_lock = threading.Lock()
_consult_opened: set[int] = set()      # '상담' 티켓을 이미 연 유저 (데몬 수명 동안)
_consult_lock = threading.Lock()


# ── Claude 사용 한도(/usage) 수집 ─────────────────────────────────
# 맥미니(self) 데몬의 daemon/heartbeat.py fetch_usage_limits 와 동일한 파싱 로직을
# 유저별 환경(HOME/CLAUDE_CONFIG_DIR 또는 컨테이너)에서 실행하는 멀티테넌트 버전.
# 결과는 각 유저의 api_key 로 PATCH /api/bot/status → 웹 사용량 배너가 표시된다.

USAGE_INTERVAL_SEC = 15 * 60
USAGE_REFRESH_POLL_SEC = 30
USAGE_PROBE_TIMEOUT_SEC = 180  # 기본값. config "usage_probe_timeout_sec" 로 호스트별 조정


def usage_probe_timeout_sec() -> int:
    # 뉴넥스 사내 서버에서 `claude -p /usage` 가 83초 걸려 60초 상한에 매번 잘렸다 (2026-08-25).
    # 프로브는 실패한 게 아니라 제한시간을 못 맞춘 것 → 넉넉히 잡고 호스트별로 조정 가능하게.
    try:
        return int(config.get("usage_probe_timeout_sec") or USAGE_PROBE_TIMEOUT_SEC)
    except (TypeError, ValueError):
        return USAGE_PROBE_TIMEOUT_SEC


def _parse_usage_output(out: str) -> dict | None:
    """`claude -p /usage` 출력에서 세션/주간 리밋 % + 리셋 시각 파싱."""
    if not out or not out.strip():
        return None

    def _pct(pattern: str):
        m = re.search(pattern, out)
        if not m:
            return None, None
        pct = int(m.group(1))
        reset = (m.group(2).strip() if m.lastindex and m.lastindex >= 2 else "")
        reset = re.sub(r"\s*\(.*\)$", "", reset).strip()  # "(Asia/Seoul)" 제거
        return pct, reset

    session_pct, session_reset = _pct(r"Current session:\s*(\d+)% used(?:\s*·\s*resets\s*(.+))?")
    week_pct, week_reset = _pct(r"Current week \(all models\):\s*(\d+)% used(?:\s*·\s*resets\s*(.+))?")
    fable_pct, _ = _pct(r"Current week \(Fable\):\s*(\d+)% used")
    if session_pct is None and week_pct is None:
        return None
    return {
        "session_pct": session_pct,
        "week_pct": week_pct,
        "week_fable_pct": fable_pct,
        "session_reset": session_reset,
        "week_reset": week_reset,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _read_credentials(user_id: int) -> dict | None:
    """CLAUDE_CONFIG_DIR/.credentials.json 을 읽는다 (격리 모드는 root cat).
    토큰 값은 절대 로그에 남기지 않는다."""
    path = user_claude_dir(user_id) / ".credentials.json"
    try:
        if isolation_enabled() or ctr.enabled_for(user_id):
            r = subprocess.run(["sudo", "-n", "cat", str(path)],
                               capture_output=True, text=True, timeout=10)
            if r.returncode != 0:
                return None
            text = r.stdout
        else:
            text = path.read_text()
        return json.loads(text)
    except Exception:
        return None


def _oauth_usage_probe(user_id: int) -> dict | None:
    """OAuth usage API 직접 조회 — 1초 미만, 클로드 세션을 새로 띄우지 않는다.
    파싱·폴백 규칙은 usage_api 모듈(맥 데몬과 공용) 참조."""
    cred = _read_credentials(user_id)
    tok = ((cred or {}).get("claudeAiOauth") or {}).get("accessToken")
    if not tok:
        return None
    return usage_api.fetch_oauth_usage(tok)


def probe_usage(user_id: int, allow_wake: bool = False) -> dict | None:
    """해당 유저 환경에서 /usage 실행 → 파싱 결과. 실패/미로그인이면 None.
    allow_wake=False 면 꺼진 컨테이너는 건너뛴다(유휴 정지 유지)."""
    # 1순위: OAuth API 직접 조회 (세션 미소비·즉시). 실패 시 기존 CLI 경로로.
    api_res = _oauth_usage_probe(user_id)
    if api_res is not None:
        return api_res

    if ctr.enabled_for(user_id):
        if allow_wake and ctr.container_state(user_id) != "running":
            # 아직 한 번도 값을 못 받은 유저 — 배너가 아예 안 뜨므로 1회는 깨워서 수집.
            # 단 **로그인한 유저만** 깨운다. 미로그인 유저는 /usage 가 영영 실패해
            # _usage_ok 에 들어가지 못하고 15분마다 빈 컨테이너를 띄우는 루프가 된다.
            if not ctr.has_credentials(user_id):
                return None
            ctr.ensure_running(user_id)
        rc, out, err = ctr.exec_claude_cmd(user_id, ["-p", "/usage"],
                                           timeout=usage_probe_timeout_sec())
        if rc != 0 and not (out or "").strip():
            return None
        return _parse_usage_output((out or "") + "\n" + (err or ""))

    if not has_credentials(user_id):
        return None  # 클로드 미로그인 → 배너 숨김이 정상

    cmd = [config.get("claude_cmd", "claude"), "-p", "/usage"]
    cwd = str(user_workspace(user_id))
    try:
        if isolation_enabled():
            wrapped = wrap_isolated(user_id, cmd, isolated_env_overrides(user_id), cwd)
            r = subprocess.run(wrapped, capture_output=True, text=True,
                               timeout=usage_probe_timeout_sec())
        else:
            r = subprocess.run(cmd, cwd=cwd, env=claude_env(user_id),
                               capture_output=True, text=True,
                               timeout=usage_probe_timeout_sec())
    except Exception as e:
        logger.warning(f"[usage] probe failed user={user_id}: {e}")
        return None
    return _parse_usage_output((r.stdout or "") + "\n" + (r.stderr or ""))


def _usage_ok_path() -> Path:
    return _state_dir() / "usage_ok.json"


def _load_usage_ok() -> set[int]:
    """한 번이라도 값 수집에 성공한 유저 — 재시작 후 컨테이너를 다시 깨우지 않도록 파일로 유지."""
    try:
        return set(json.loads(_usage_ok_path().read_text()))
    except Exception:
        return set()


_usage_ok: set[int] = set()


def _claude_account_email(user_id: int) -> str | None:
    """유저 Claude 계정 이메일 (CLAUDE_CONFIG_DIR/.claude.json 의 oauthAccount).
    맥 데몬의 배너 계정 표시(daemon/heartbeat.py)와 동일 기능 — 이 필드가 없으면
    웹 UsageBanner 에 "어느 계정으로 로그인돼 있는지" 버튼 자체가 안 뜬다.
    홈이 다른 uid 소유(700)라 직접 읽기 실패 시 sudo cat 으로 폴백."""
    path = user_claude_dir(user_id) / ".claude.json"
    text = None
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        try:
            r = subprocess.run(["sudo", "-n", "cat", str(path)],
                               capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                text = r.stdout
        except Exception:
            pass
    if not text:
        return None
    try:
        return (json.loads(text).get("oauthAccount") or {}).get("emailAddress") or None
    except Exception:
        return None


def collect_and_store_usage(user_id: int, api_key: str, allow_wake: bool = False) -> bool:
    limits = probe_usage(user_id, allow_wake=allow_wake)
    if not limits:
        return False
    limits["account"] = _claude_account_email(user_id)
    # 호스트 CLI(2.1.291)는 auth status 에 날짜를 안 내지만 저장 파일에는 있다 (맥 데몬과 같은 칸, 카드 743)
    limits["login_expires_at"] = usage_api.login_expiry_iso(
        ((_read_credentials(user_id) or {}).get("claudeAiOauth") or {}).get("refreshTokenExpiresAt"))
    clear_user_cooldown_if_stale(user_id, limits)   # 한도 근처가 아니면 쿨다운 오판 → 해제
    if user_id not in _usage_ok:
        _usage_ok.add(user_id)
        try:
            _usage_ok_path().write_text(json.dumps(sorted(_usage_ok)))
        except OSError:
            pass
    user_api(api_key, "PATCH", "/api/bot/status", {"usage_limits": limits})
    logger.info(f"[usage] user={user_id} session={limits.get('session_pct')}% "
                f"week={limits.get('week_pct')}%")
    return True


_usage_last: dict[int, float] = {}
_usage_last_lock = threading.Lock()

# 폴링 응답(/api/cloud/poll)이 실어다 주는 "배너 새로고침 요청" 유저 목록.
# 메인 루프가 3초마다 갱신하고 사용량 스레드가 읽는다 — 유저별 status 조회를 없애기 위함.
_usage_refresh: set[int] = set()
_usage_refresh_lock = threading.Lock()
# 새 새로고침 요청이 폴링에 실려 오면 UsageThread 를 즉시 깨운다. 이게 없으면 버튼을 눌러도
# 30초 루프가 돌아올 때까지 기다려야 해서 웹 배너 스피너(25초 안전장치)가 먼저 포기하고
# 옛 값을 보여준 뒤 몇 초 뒤에야 값이 바뀌는 것처럼 보였다 (2026-08-24 뉴넥스 재로그인 실측).
_usage_wake = threading.Event()


def _set_usage_refresh(user_ids) -> None:
    wanted = {int(u) for u in (user_ids or [])}
    with _usage_refresh_lock:
        new = wanted - _usage_refresh
        _usage_refresh.clear()
        _usage_refresh.update(wanted)
    if new:
        _usage_wake.set()


def _usage_refresh_wanted(user_id: int) -> bool:
    with _usage_refresh_lock:
        return user_id in _usage_refresh


def collect_usage_after_turn(user_id: int, api_key: str):
    """턴 직후 수집 — 컨테이너 유저는 대화 중에만 컨테이너가 떠 있으므로
    주기 스레드만으로는 값이 안 잡힐 수 있다. 5분 쿨다운."""
    with _usage_last_lock:
        if time.time() - _usage_last.get(user_id, 0) < 300:
            return
        _usage_last[user_id] = time.time()
    threading.Thread(target=collect_and_store_usage, args=(user_id, api_key),
                     daemon=True, name=f"usage-{user_id}").start()


# ── 자가진단 (2026-08-25) ────────────────────────────────────────────
# SSH 가 닫힌 전용 호스트(뉴넥스 사내 서버 등)에서 운영자·에이전트가 채팅만으로 데몬 상태를
# 볼 수 있게 한다. claude 턴을 돌리지 않고 데몬 프로세스가 직접 리포트를 만든다(턴 미소비).
# 트리거: 메시지 본문이 "데몬 진단"/"/selfcheck"/"/진단" 이거나 어디든 [[pv/selfcheck]] 마커 포함.
# 외부 릴레이([외부 relay @핸들 …])로 온 요청이면 보낸 핸들에게도 같은 리포트를 회신한다.
SELFCHECK_MARKER = "[[pv/selfcheck]]"
SELFCHECK_WORDS = {"데몬 진단", "데몬진단", "/selfcheck", "/진단", "pv selfcheck"}
_SECRET_RE = re.compile(r"(sk-ant-[A-Za-z0-9_\-]{8,}|chk_[0-9a-f]{12,}|pv_[A-Za-z0-9]{16,}|Bearer\s+\S+|[A-Za-z0-9_\-]{40,})")


def is_selfcheck_trigger(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if SELFCHECK_MARKER in t:
        return True
    # 외부 릴레이 머리말 뒤 본문만 비교
    body = t.split("\n", 1)[1].strip() if t.startswith("[외부 relay") and "\n" in t else t
    return body.lower() in SELFCHECK_WORDS


def _redact(s: str) -> str:
    return _SECRET_RE.sub("***", s or "")


def _sh(cmd: list[str], timeout: int = 20) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = (r.stdout or "") + (("\n" + r.stderr) if r.stderr and r.returncode != 0 else "")
        return out.strip() or f"(exit {r.returncode}, no output)"
    except FileNotFoundError:
        return f"(없음: {cmd[0]})"
    except subprocess.TimeoutExpired:
        return "(timeout)"
    except Exception as e:
        return f"(error: {e})"


def selfcheck_report(user_id: int) -> str:
    """호스트·데몬·사용량 스레드 상태를 한 장으로. 비밀값은 마스킹."""
    t0 = time.time()
    L: list[str] = []
    repo = Path(__file__).resolve().parent.parent
    L.append("## 🩺 피터보이스 데몬 자가진단")
    L.append(f"- 시각(UTC): {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} / 호스트: {socket.gethostname()} / 데몬 PID: {os.getpid()}")
    head = _sh(["git", "-C", str(repo), "log", "-1", "--format=%h %ad %s", "--date=short"])
    branch = _sh(["git", "-C", str(repo), "branch", "--show-current"])
    L.append(f"- 데몬 코드: `{_redact(head)}` (branch {branch})")
    st = _sh(["systemctl", "show", "pv-cloud", "-p", "ActiveState", "-p", "ActiveEnterTimestamp", "-p", "MainPID"])
    L.append("- 서비스: " + " / ".join(x for x in st.splitlines() if x))
    L.append(f"- 시스템: load {_sh(['cat', '/proc/loadavg']).split()[0:3]} | " + _sh(["free", "-m"]).replace("\n", " ; ")[:160])
    L.append(f"- 디스크(/): {' '.join(_sh(['df', '-h', '/']).splitlines()[-1].split()[1:5])}")

    # 설정 요약 (키 제외)
    safe = {k: v for k, v in config.items() if k not in ("api_key", "host_key", "supabase_key")}
    L.append(f"- 설정: api_url={safe.get('api_url')} max_concurrent={safe.get('max_concurrent')} dedicated={safe.get('dedicated')} "
             f"container={'on' if (safe.get('container') or {}).get('enabled') else 'off'} limits={safe.get('limits')}")

    # API 연결
    t = time.time()
    try:
        poll = host_api("GET", "/api/cloud/poll")
    except Exception as e:
        poll = None
        L.append(f"- 중앙 API 폴링: 예외 {e}")
    L.append(f"- 중앙 API 폴링: {'OK' if poll is not None else '실패'} ({int((time.time()-t)*1000)}ms)"
             + (f", usage_refresh 대기={poll.get('usage_refresh')} pending={len(poll.get('pending') or [])}" if poll else ""))

    # 유저·사용량 스레드
    u = roster.get(user_id) or {}
    lim = user_limits(user_id, peek=True) or {}
    L.append(f"- 유저 {user_id}: tier={u.get('tier')} limits={ {k: lim.get(k) for k in ('memoryMax','cpuQuota','turnsPerMonth','containerAlwaysOn') if k in lim} }")
    last = _usage_last.get(user_id)
    L.append(f"- 사용량 수집: 마지막 시도 {int(time.time()-last)}초 전" if last else "- 사용량 수집: 기동 후 시도 없음")
    L.append(f"  - 새로고침 대기 플래그(데몬 메모리): {user_id in _usage_refresh} / 수집 성공 이력: {user_id in _usage_ok}")
    L.append(f"  - 로그인(credentials): {has_credentials(user_id)}"
             + (f" / 컨테이너: {ctr.container_state(user_id)}" if ctr.enabled_for(user_id) else " / 모드: systemd"))
    t = time.time()
    try:
        probe = probe_usage(user_id, allow_wake=True)
        L.append(f"  - 지금 /usage 프로브: {'OK '+json.dumps(probe, ensure_ascii=False)[:300] if probe else '실패(None)'} ({int(time.time()-t)}초)")
    except Exception as e:
        L.append(f"  - 지금 /usage 프로브: 예외 {e}")

    # 턴 유닛 / 고아
    units = _sh(["systemctl", "list-units", "--no-legend", "--plain", "pvturn-*"])
    mine = f"-{os.getpid()}-"
    names = [ln.split()[0] for ln in units.splitlines() if ln.startswith("pvturn-")]
    orphans = [n for n in names if mine not in n]
    L.append(f"- 실행 중 턴: {len(names)}개" + (f" ⚠️ 고아(이전 데몬 소속) {orphans}" if orphans else ""))

    # 로그
    jl = _sh(["sudo", "-n", "journalctl", "-u", "pv-cloud", "--since", "-3h", "--no-pager", "-o", "short-iso"], timeout=30)
    lines = jl.splitlines()
    usage_lines = [x for x in lines if "[usage]" in x and "session=" not in x][-15:]
    err_lines = [x for x in lines if "ERROR" in x or "Traceback" in x or "WARNING" in x][-15:]
    def _trim(x: str) -> str:
        x = re.sub(r"^\S+ \S+ python3\[\d+\]: ", "", x)
        return _redact(x)[:180]
    L.append("- 최근 3h [usage] 로그:")
    L.extend("  " + _trim(x) for x in usage_lines) if usage_lines else L.append("  (없음 — journalctl 권한/로그 확인)")
    L.append("- 최근 3h 오류/경고:")
    L.extend("  " + _trim(x) for x in err_lines) if err_lines else L.append("  (없음)")
    L.append(f"_생성 {int(time.time()-t0)}초_")
    return "\n".join(L)


class UsageThread(threading.Thread):
    """유저별 사용 한도 수집 — 15분 주기 + 배너 새로고침 버튼(usage_refresh) 대응."""

    def __init__(self):
        super().__init__(daemon=True, name="usage")
        self._last = _usage_last

    def _users(self) -> list[dict]:
        with roster._lock:
            return list(roster._users.values())

    REFRESH_MAX_TRIES = 5  # 새로고침 재시도 상한 (30초 주기 → 최대 ~2.5분)

    def run(self):
        _usage_ok.update(_load_usage_ok())
        logger.info("[usage] thread started")
        shutdown_event.wait(30)  # 기동 직후 로스터 동기화 대기
        retry_counts: dict[int, int] = {}  # uid → 새로고침 연속 실패 횟수
        while not shutdown_event.is_set():
            try:
                now = time.time()
                for u in self._users():
                    if shutdown_event.is_set():
                        break
                    uid, api_key = u.get("userId"), u.get("apiKey")
                    if uid is None or not api_key:
                        continue
                    due = now - self._last.get(uid, 0) > USAGE_INTERVAL_SEC
                    # 배너 새로고침 버튼 요청 — 폴링 응답이 실어다 준 목록으로 판단한다.
                    # 유저마다 GET /api/bot/status 를 때리면 안 쓰는 유저까지
                    # 하루 2,880회가 붙는다(가입자 수에 선형 비례).
                    refresh = _usage_refresh_wanted(uid)
                    if not due and not refresh:
                        continue
                    self._last[uid] = time.time()
                    # 직렬 실행 (부하 제한). 값이 한 번도 없는 유저와 명시적 새로고침은
                    # 컨테이너를 깨워서라도 수집 (버튼을 누른 유저는 지금 값을 원한다)
                    ok = collect_and_store_usage(
                        uid, api_key, allow_wake=(refresh or uid not in _usage_ok))
                    if not refresh:
                        continue
                    # 새로고침 플래그는 **성공했을 때만** 내린다. 실패를 조용히 삼키면
                    # 버튼이 "눌렀는데 안 바뀜"이 된다 (2026-08-20 뉴넥스 재로그인 직후 실측).
                    # /usage 가 계속 실패하는 환경(미로그인 등)에서 무한 재시도가 되지 않게
                    # 상한 후에는 포기 로그를 남기고 내린다.
                    if ok or retry_counts.get(uid, 0) + 1 >= self.REFRESH_MAX_TRIES:
                        if not ok:
                            logger.warning(f"[usage] on-demand refresh gave up user={uid} "
                                           f"({self.REFRESH_MAX_TRIES} tries)")
                        else:
                            logger.info(f"[usage] on-demand refresh done user={uid}")
                        user_api(api_key, "PATCH", "/api/bot/status",
                                 {"usage_refresh": False})
                        retry_counts.pop(uid, None)
                    else:
                        retry_counts[uid] = retry_counts.get(uid, 0) + 1
                        logger.info(f"[usage] on-demand refresh failed user={uid} — "
                                    f"retry {retry_counts[uid]}/{self.REFRESH_MAX_TRIES}")
            except Exception as e:
                logger.error(f"[usage] loop error: {e}", exc_info=True)
            # 30초 주기 대기 — 단, 새 새로고침 요청이 오면 즉시 깨어난다
            _usage_wake.wait(USAGE_REFRESH_POLL_SEC)
            _usage_wake.clear()
        logger.info("[usage] thread stopped")


class HandoffThread(threading.Thread):
    """브라우저 세션 인계 폴러 (10초 주기).

    활성 인계 동안 ① 컨테이너 유휴정지 억제(keep_alive) ② CDP 포트 매핑 보장(재생성 포함)
    ③ 헤드리스 chromium 기동을 책임진다. 유저가 인계 페이지를 열었을 때 브라우저가
    죽어 있으면 안 되므로 데몬이 생존을 보장한다.
    설계: peter-voice docs/plans/2026-07-30-browser-session-handoff.md"""

    KEEPALIVE_GRACE_SEC = 120

    def __init__(self):
        super().__init__(daemon=True, name="handoff")

    @staticmethod
    def _parse_iso(ts: str | None) -> float | None:
        if not ts:
            return None
        try:
            from datetime import datetime
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except Exception:
            return None

    def run(self):
        logger.info("[handoff] thread started")
        shutdown_event.wait(15)
        while not shutdown_event.is_set():
            try:
                self.tick()
            except Exception as e:
                logger.error(f"[handoff] loop error: {e}")
            shutdown_event.wait(10)
        logger.info("[handoff] thread stopped")

    def tick(self):
        if not config.get("container", {}).get("enabled"):
            return
        res = host_api("GET", "/api/cloud/handoffs")
        if not res:
            return
        for h in res.get("handoffs", []):
            uid = h.get("user_id")
            if uid is None or not user_allowed(uid):
                continue
            uid = int(uid)
            until = self._parse_iso(h.get("expires_at")) or (time.time() + 900)
            ctr.keep_alive(uid, until + self.KEEPALIVE_GRACE_SEC)
            ctr.ensure_browser(uid)


# ── 메시지 처리 ──────────────────────────────────────────────────

class CloudWorker:
    def __init__(self):
        self._executor = ThreadPoolExecutor(
            max_workers=config.get("max_concurrent", 5), thread_name_prefix="turn")
        self._locks: dict[tuple, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._spawned: set = set()
        # 실제로 처리에 들어간 메시지 (processed 마킹까지 끝난 것) — 종료 시 되돌리기용
        self._inflight: dict = {}
        self._spawned_guard = threading.Lock()
        self._processed: set = set()

    def _key_lock(self, user_id: int, project: str) -> threading.Lock:
        key = (user_id, project)
        with self._locks_guard:
            if key not in self._locks:
                self._locks[key] = threading.Lock()
            return self._locks[key]

    def open_consult_ticket(self, api_key: str, user_id: int, project: str, msg_id):
        """연결 단계에서 '상담'을 남긴 가입자 → 헬프데스크 help 티켓 1건 + 접수 안내 (2026-10-31 문구 묶음 B-1).
        help 티켓은 헬프데스크(Sean 계정)에 릴레이되고, 답은 유저 채팅에 '🔧 문제 신고 #N 업데이트'로 돌아온다.
        같은 유저가 여러 번 '상담'을 쳐도 데몬 수명 안에서는 티켓 1건."""
        with _consult_lock:
            already = user_id in _consult_opened
        if already:
            self.reply(api_key, CONSULT_ACK_MESSAGE, [msg_id], project)
            return
        res = user_api(api_key, "POST", "/api/support/tickets", {
            "category": "help", "project": project,
            "description": ("[클라우드 연결 단계 상담 요청] Claude 계정 연결 단계에서 '상담'을 남겼습니다. "
                            "Claude Pro 이상 유료 구독이 없거나(무료 계정) 연결이 되지 않는 경우로 보입니다 — "
                            "가입 이메일로 연락해 Claude 구독·설치형 중 맞는 길을 안내해 주세요."),
        })
        if res is None or (isinstance(res, dict) and res.get("error")):
            logger.warning(f"[consult] user={user_id} project={project} 상담 티켓 생성 실패: {res!r}"[:300])
            self.reply(api_key, CONSULT_FAIL_MESSAGE, [msg_id], project)
            return
        with _consult_lock:
            _consult_opened.add(user_id)
        logger.info(f"[consult] user={user_id} project={project} 상담 티켓 생성")
        self.reply(api_key, CONSULT_ACK_MESSAGE, [msg_id], project)

    def notify_external_dead_end(self, api_key: str, user_id: int, project: str, msg: dict):
        """외부 relay 로 온 글이 실제 답 없이(고정 문구로) 끝났을 때 보낸 핸들에게 안내 한 통 (2026-11-23).
        고정 문구는 받는 사람 채팅에만 남아, 보낸 쪽 담당은 답을 계속 기다린다(11/19 실례 — 40시간).
        사유(로그인 만료·한도)는 밝히지 않는다. 외부 relay 가 아니면 아무것도 하지 않는다 — 규칙은 external_notice.py.
        보낸 사람은 본문이 아니라 서버가 채운 msg 의 subtype·from_username 으로 정한다. 받는 사람 채팅 답장 뒤에 부른다."""
        try:
            parts = external_notice.turn_parts(msg)
            if not external_notice.external_senders(parts):
                return
            from_project = project
            m = _BRANCH_RE.match(project or "")
            if m:   # /api/relay/external 은 발신 프로젝트로 루트 프로젝트만 받는다 (branch:N 은 404)
                branch = _fetch_branch_settings(user_id, api_key).get(int(m.group(1))) or {}
                from_project = str(branch.get("project_id") or "")
            if not from_project:
                logger.warning(f"[ext-notice] user={user_id} project={project}: 발신 프로젝트를 못 정해 안내 생략")
                return

            def _send(handle: str, notice: str) -> bool:
                return user_api(api_key, "POST", "/api/relay/external", {
                    "to_handle": f"@{handle}", "from_project": from_project,
                    "kind": "message", "text": notice,
                }) is not None
            for handle, ok in external_notice.notify_dead_end(parts, user_id, _send):
                logger.info(f"[ext-notice] user={user_id} project={project} → @{handle}: {'sent' if ok else 'FAILED'}")
        except Exception as e:
            logger.error(f"[ext-notice] user={user_id} project={project} failed: {e}", exc_info=True)

    def reply(self, api_key: str, text: str, reply_to, project: str):
        user_api(api_key, "POST", "/api/bot/reply", {
            "text": text, "reply_to": reply_to, "project": project, "is_final": True,
        })

    def mark_processed(self, api_key: str, msg_id):
        # 마킹 유실 = pending 영구 잔류 = 폴링 핫루프 (2026-07-06 사고) → 백오프 재시도
        for attempt in range(3):
            result = user_api(api_key, "PATCH", "/api/bot/message",
                              {"id": msg_id, "updates": {"processed": True}})
            if result is not None:
                return
            time.sleep(1 + attempt * 2)
        logger.error(f"mark_processed FAILED after retries: msg #{msg_id}")

    def process(self, msg: dict):
        msg_id = msg.get("id")
        user_id = msg.get("user_id")
        project = msg.get("project", "general") or "general"
        text = (msg.get("text") or "").strip()

        user = roster.get(user_id)
        if not user:
            logger.warning(f"msg #{msg_id}: unknown cloud user {user_id}, skipping")
            return
        api_key = user["apiKey"]

        if msg_id in self._processed:
            self.mark_processed(api_key, msg_id)
            return
        self._processed.add(msg_id)
        if len(self._processed) > 2000:
            self._processed = {msg_id}

        self.mark_processed(api_key, msg_id)
        try:
            provision_unix_user(user_id)
        except Exception as e:
            logger.error(f"provision failed user={user_id}: {e}")
            self.reply(api_key, "(일시적 오류로 준비에 실패했어요. 잠시 후 다시 시도해주세요.)", [msg_id], project)
            self.notify_external_dead_end(api_key, user_id, project, msg)
            return
        # 로그인 코드 대기 중에 온 메시지는 본문을 남기지 않는다 — 채팅으로 붙여넣은 OAuth 코드가
        # 저널에 평문으로 남았다 (2026-09-17 sean3 재로그인에서 확인)
        with login_lock:
            _ls = login_sessions.get(user_id)
        awaiting_code = bool(_ls and _ls.state == "waiting_code")
        logger.info(f"msg #{msg_id} user={user_id} project={project}: "
                    f"{'(로그인 코드 대기 중 — 본문 생략)' if awaiting_code else text[:60]}")

        # ── 자가진단 (턴 미소비, claude 미실행) ──
        if is_selfcheck_trigger(text):
            self.reply(api_key, "🩺 데몬 자가진단을 실행 중입니다 (1분 내)...", [msg_id], project)
            try:
                report = selfcheck_report(user_id)
            except Exception as e:
                logger.error(f"selfcheck failed user={user_id}: {e}", exc_info=True)
                report = f"자가진단 중 오류: {e}"
            for chunk in _split_chunks(report):
                self.reply(api_key, chunk, [msg_id], project)
            m = re.match(r"\[외부 relay @([A-Za-z0-9_.\-]+)", text)
            if m:  # 외부 요청자에게도 회신 (진단을 요청한 쪽이 결과를 봐야 한다)
                user_api(api_key, "POST", "/api/relay/external",
                         {"to_handle": f"@{m.group(1)}", "from_project": project,
                          "kind": "message", "text": "[자가진단 결과 회신]\n" + report})
            return

        # ── 로그인 플로우 ──
        with login_lock:
            session = login_sessions.get(user_id)
            if session and session.expired():
                session.terminate()
                del login_sessions[user_id]
                session = None

        code_match = CODE_RE.search(text.split("https://")[0]) if text else None
        # has_credentials 는 sudo/podman 호출이라 필요한 갈래에서만 한 번 부른다
        _cred: list = [None]

        def connected() -> bool:
            if _cred[0] is None:
                _cred[0] = has_credentials(user_id)
            return _cred[0]

        if session and session.state == "waiting_code" and code_match:
            self.reply(api_key, "코드를 확인하고 있어요...", [msg_id], project)
            ok = session.submit_code(code_match.group(0))
            with login_lock:
                login_sessions.pop(user_id, None)
            if ok:
                clear_user_cooldown(user_id, "재로그인")   # 새 계정의 한도는 별개
                _auth_dead_users.discard(user_id)
                self.reply(api_key,
                           "✅ 클로드 계정이 연결됐어요! 이제 뭐든 시켜보세요.",
                           [msg_id], project)
                # 로그인 직후 배너를 새 계정 값으로 즉시 갱신 (API 프로브라 1초 내)
                threading.Thread(target=collect_and_store_usage, args=(user_id, api_key, True),
                                 daemon=True, name=f"usage-login-{user_id}").start()
            else:
                self.reply(api_key,
                           "연결에 실패했어요. `클로드 로그인` 이라고 입력해 다시 시도해주세요.",
                           [msg_id], project)
            return

        vague_login = is_vague_login_word(text)
        if is_login_trigger(text) or (vague_login and (session or user_id in _auth_dead_users or not connected())):
            self.reply(api_key, "클로드 로그인을 시작할게요. 잠시만요...", [msg_id], project)
            new_session = LoginSession(user_id)
            with login_lock:
                old = login_sessions.pop(user_id, None)
                if old:
                    old.terminate()
                login_sessions[user_id] = new_session
            url = new_session.start()
            if url:
                self.reply(api_key,
                           # 앞머리 "아래 링크를 열어 클로드 계정으로 로그인한" 은 biz traffic_digest 의 GATE — 바꾸면 집계가 끊긴다
                           f"아래 링크를 열어 클로드 계정으로 로그인한 뒤, 표시되는 코드를 여기에 붙여넣어 주세요 "
                           f"(Claude Pro 이상 유료 구독 계정 · 링크는 {LOGIN_CODE_TTL_SEC // 60}분 동안 유효해요):\n\n{url}",
                           [msg_id], project)
            else:
                with login_lock:
                    login_sessions.pop(user_id, None)
                self.reply(api_key,
                           "로그인 준비에 실패했어요. 잠시 후 `클로드 로그인` 이라고 입력해 다시 시도해주세요.",
                           [msg_id], project)
            return

        # ── 갈래 B: 세션이 없거나 만료됐는데 코드 모양 메시지 (2026-10-31 문구 묶음 B-1) ──
        # 만료 뒤의 코드는 "코드가 아닌 메시지"처럼 처음 안내로 떨어져 유저가 같은 코드를 다시 붙여넣었다(biz 10/18 판정).
        # 연결된 유저가 일반 대화에 긴 토큰을 섞어 보낸 경우는 제외 — 메시지 전체가 코드일 때만 안내한다.
        if code_match and not (session and session.state == "waiting_code") and (
                not connected() or text.strip() == code_match.group(0)):
            self.reply(api_key, LOGIN_LINK_EXPIRED_MESSAGE, [msg_id], project)
            self.notify_external_dead_end(api_key, user_id, project, msg)
            return

        # ── '상담': 유료 구독이 없어 연결을 못 하는 가입자 → 헬프데스크 help 티켓 (갈래 A 안내문이 이 낱말을 요청한다) ──
        if not connected() and is_consult_trigger(text):
            self.open_consult_ticket(api_key, user_id, project, msg_id)
            return

        # ── 갈래 A: 링크를 보낸 뒤 코드 모양이 아닌 메시지 ──
        # 연결된 유저(계정 교체 중)가 일반 질문을 하면 평소대로 턴을 돈다 — 코드처럼 생긴(공백 없는 긴) 문자열일 때만 안내.
        if session and session.state == "waiting_code" and (not connected() or _looks_like_code_attempt(text)):
            self.reply(api_key, LOGIN_NOT_CODE_MESSAGE, [msg_id], project)
            self.notify_external_dead_end(api_key, user_id, project, msg)
            return

        # ── 미연결 유저: 안내만 ──
        if not connected():
            self.reply(api_key, NEED_LOGIN_MESSAGE, [msg_id], project)
            self.notify_external_dead_end(api_key, user_id, project, msg)
            return

        # ── 티어 월 턴 한도 초과 → 차단 안내 (턴 미소비) ──
        tl = user_limits(user_id)
        if tl and tl.get("turnsPerMonth"):
            used = turns_used(user_id)
            if used >= int(tl["turnsPerMonth"]):
                self.reply(api_key,
                           (f"⚠️ 이번 달 턴 한도({tl['turnsPerMonth']}턴)를 모두 사용했어요.\n\n"
                            "다음 달 1일에 초기화돼요. 더 많은 턴이 필요하면 "
                            "**요금제 업그레이드**를 문의해주세요 (설정 > 문의하기)."),
                           [msg_id], project)
                self.notify_external_dead_end(api_key, user_id, project, msg)
                return

        # ── 디스크 쿼터 초과 → 전환 안내 ──
        if over_disk_quota(user_id):
            gb = disk_quota_gb(user_id) or 10
            user_api(api_key, "POST", "/api/bot/reply", {
                "text": (f"⚠️ 저장 공간 한도({gb}GB)를 초과했어요.\n\n"
                         "클라우드는 저장 공간이 제한돼 있어요. 큰 파일을 다루거나 더 많은 공간이 "
                         "필요하면 **내 컴퓨터(맥/PC)에 피터를 설치**하면 제한 없이 쓸 수 있어요. "
                         "설정에서 '내 AI 비서 설치'를 신청해주세요.\n\n"
                         "(문서탭에서 필요 없는 파일을 지우면 공간을 확보할 수 있어요.)"),
                "reply_to": [msg_id], "project": project, "is_final": True,
                "subtype": "provision_suggest",
            })
            user_api(api_key, "POST", "/api/cloud/heavy-event",
                     {"kind": "heavy_disk", "project": project, "context": "disk quota exceeded"})
            self.notify_external_dead_end(api_key, user_id, project, msg)
            return

        # ── 일반 턴 ──
        attachments = fetch_attachments(user_id, project, msg.get("files") or [])
        if not text and not attachments:
            return  # 빈 메시지 — 빈 프롬프트로 claude 를 부르면 exit 1 로 죽는다
        text = expand_checkup_trigger(text) or text   # 검진 키워드는 고정 지시로 (2026-10-07)
        prompt = with_attachments(with_sender(msg, with_login_hint(text) if vague_login else text), attachments)
        # 진행 표시("생각 중...") — 웹은 is_working + active_project 로 판단한다.
        # 이걸 안 보내면 응답이 나올 때까지 화면이 조용해서 멈춘 것처럼 보인다.
        self.set_working(api_key, True, project, text[:80] or "첨부 파일 확인", msg_id)
        try:
            response, status = run_claude_turn(user_id, project, prompt)
        finally:
            self.set_working(api_key, False, project)
        collect_usage_after_turn(user_id, api_key)  # 컨테이너가 살아있는 동안 사용량 갱신
        # 턴 소비 기록 — 실제로 실행된 경우만 (auth 실패·계정 한도(limited)는 미소비)
        if status in ("ok", "heavy_mem", "heavy_time"):
            _auth_dead_users.discard(user_id)
            record_turn(user_id)
            self.maybe_warn_quota(api_key, user_id, project, msg_id)
        if status == "auth":
            _auth_dead_users.add(user_id)   # 다음 「로그인」 한 단어는 로그인 요청이다
            self.reply(api_key,
                       "클로드 로그인이 만료됐어요. `클로드 로그인` 이라고 입력해 다시 연결해주세요.",
                       [msg_id], project)
            self.notify_external_dead_end(api_key, user_id, project, msg)
            return
        if status in ("heavy_mem", "heavy_time"):
            self.report_heavy(api_key, user_id, project, msg_id, status, text)
            return
        # L0 사전 감지: Claude 가 무거운 작업이라 판단해 [HEAVY_TASK] 태그를 남긴 경우
        if "[HEAVY_TASK]" in response:
            response = response.replace("[HEAVY_TASK]", "").strip()
            subtype = "provision_suggest"
            user_api(api_key, "POST", "/api/cloud/heavy-event", {
                "kind": "intent", "project": project, "context": text[:200],
            })
        else:
            subtype = None
        chunks = _split_chunks(response)
        for i, chunk in enumerate(chunks):
            # CTA 카드는 마지막 청크에만 (설치 신청 버튼)
            st = subtype if (subtype and i == len(chunks) - 1) else None
            user_api(api_key, "POST", "/api/bot/reply", {
                "text": chunk, "reply_to": [msg_id], "project": project,
                "is_final": True, **({"subtype": st} if st else {}),
            })
        # 도구 호출 로그는 본문 뒤에 별도 tool_log 로 (맥 데몬과 동일한 배치)
        tool_lines = _turn_tool_lines.pop((user_id, project), None)
        if tool_lines:
            user_api(api_key, "POST", "/api/bot/reply", {
                "text": "\n".join(tool_lines), "reply_to": [msg_id], "project": project,
                "is_final": True, "subtype": "tool_log",
            })
        # 계정 한도 안내문으로 끝난 턴 — 외부 relay 로 온 글이면 보낸 쪽에도 알린다(받는 사람 채팅 답장 뒤)
        if status == "limited":
            self.notify_external_dead_end(api_key, user_id, project, msg)

    def maybe_warn_quota(self, api_key, user_id, project, msg_id):
        """턴 한도 90% 도달 시 월 1회 경고 (한도 초과 전에 미리 알린다)."""
        tl = user_limits(user_id)
        if not tl or not tl.get("turnsPerMonth"):
            return
        limit = int(tl["turnsPerMonth"])
        used = turns_used(user_id)
        if used < limit * 0.9:
            return
        key = (user_id, _usage_month())
        if key in _quota_warned:
            return
        _quota_warned.add(key)
        self.reply(api_key,
                   (f"ℹ️ 이번 달 턴을 {used}/{limit} 사용했어요 (90% 이상). "
                    "한도를 넘으면 다음 달 1일까지 새 작업을 시작할 수 없어요. "
                    "더 필요하면 요금제 업그레이드를 문의해주세요."),
                   [msg_id], project)

    def report_heavy(self, api_key, user_id, project, msg_id, status, user_text):
        """리소스 한도 초과 → 이유 + 전환 안내(CTA). heavy 이벤트 기록도 함께."""
        lim = config.get("limits", {})
        tl = user_limits(user_id)
        if status == "heavy_mem":
            if tl and tl.get("turnMemoryMb"):
                mb = int(tl["turnMemoryMb"])
                if ctr.enabled_for(user_id):  # 공용 호스트 물리 캡 반영 (MAX 임시 6GB)
                    mb = min(mb, int(config.get("container", {}).get("max_memory_mb", 6144)))
                mem_txt = f"{mb / 1024:g}GB"
            else:
                mem_txt = lim.get("memory_max", "3G")
            reason = f"메모리 한도({mem_txt})를 넘어 작업이 중단됐어요."
        else:
            mins = turn_timeout_sec(user_id) // 60
            reason = f"작업이 시간 한도({mins}분)를 넘어 중단됐어요."
        tier = str((tl or {}).get("tier") or (roster.get(user_id) or {}).get("tier") or "").lower()
        paid = tier in ("pro", "max")
        if paid:
            # 유료 유저에게 "맥 설치" CTA 를 먼저 내미는 건 상품 메시지로 나쁘다 (2026-08-25 jenn 자막 작업).
            # 나눠서 다시 시도하도록 안내하고, 한도 자체가 문제면 상위 티어를 언급한다.
            msg = (
                f"⚠️ {reason}\n\n"
                "같은 작업을 **작게 나눠서** 다시 시켜주세요 — 예: 영상은 구간을 나누거나 해상도를 낮춰 처리, "
                "데이터는 파일을 쪼개서 순서대로. 제가 메모리를 아끼는 방식(ffmpeg 스레드 제한, 스트리밍 처리)으로 "
                "다시 시도하겠습니다.\n\n"
                + ("이런 작업을 자주 하신다면 MAX 요금제(8GB·120분)가 맞을 수 있어요." if tier == "pro" else "")
            ).rstrip()
            subtype = None
        else:
            msg = (
                f"⚠️ {reason}\n\n"
                "클라우드 피터보이스는 리서치·문서·가벼운 코드 작업에 맞춰져 있어요. "
                "지금처럼 무거운 작업(대용량 처리·머신러닝·상시 서버 등)은 "
                "**내 컴퓨터(맥/PC)에 피터를 직접 설치하면 제한 없이** 할 수 있어요.\n\n"
                "설정 화면에서 '내 AI 비서 설치'를 신청하시면 안내해드릴게요."
            )
            subtype = "provision_suggest"  # 웹이 CTA 카드(설치 신청 버튼)를 렌더
        user_api(api_key, "POST", "/api/bot/reply", {
            "text": msg, "reply_to": [msg_id], "project": project, "is_final": True,
            **({"subtype": subtype} if subtype else {}),
        })
        user_api(api_key, "POST", "/api/cloud/heavy-event", {
            "kind": status, "project": project, "context": user_text[:200],
        })

    def _process_safe(self, msg: dict):
        key = (msg.get("user_id"), msg.get("project", "general") or "general")
        msg_id = msg.get("id")
        lock = self._key_lock(*key)
        # 같은 (유저, 프로젝트) 턴이 진행 중이면 **워커를 붙들지 않고** 물러난다.
        # 블로킹 대기는 긴 턴 하나 + 같은 키 후속 메시지들이 워커 풀(5개)을 전부
        # 잠식해, 다른 유저 메시지까지 픽업이 서는 wedge 를 만든다 (2026-08-19 뉴넥스 장애).
        # 메시지는 아직 processed 전이므로 _spawned 에서 빼두면 다음 폴링에 다시 온다.
        if not lock.acquire(blocking=False):
            with self._spawned_guard:
                self._spawned.discard(msg_id)
            return
        try:
            try:
                if shutdown_event.is_set():
                    return  # 아직 시작 전 — processed 마킹도 안 됐으니 그대로 재전달된다
                with self._spawned_guard:
                    self._inflight[msg_id] = msg
                self.process(msg)
            finally:
                lock.release()
        except Exception as e:
            logger.error(f"process error msg #{msg_id}: {e}", exc_info=True)
            user = roster.get(msg.get("user_id"))
            if user:
                try:
                    self.reply(user["apiKey"], f"(처리 오류: {e})", [msg_id], key[1])
                except Exception:
                    pass
        finally:
            with self._spawned_guard:
                self._spawned.discard(msg_id)
                self._inflight.pop(msg_id, None)

    # ── 종료 처리 ────────────────────────────────────────────────
    # systemd 모드의 턴은 `systemd-run --unit=pvturn-<uid>-<pid>-<n>` 전용 유닛이라
    # 데몬과 다른 cgroup 에 있다 → 데몬이 죽어도 계속 돈다. 되돌릴 때 같이 정리한다.
    # 클라우드는 턴 시작 **전에** processed 를 마킹한다(2026-07-06 폴링 핫루프 사고 대응).
    # 그래서 턴 도중에 데몬이 죽으면 그 메시지는 다시 폴링되지 않고 **영구 유실**된다.
    # 종료 시 (1) 진행 중인 턴을 잠시 기다리고 (2) 그래도 안 끝난 것은 되돌려 재전달시킨다.

    def handle_force_restart(self, user_ids) -> bool:
        """웹 재시작 버튼(user_status.force_restart) 처리. True = 데몬 자체 재시작.

        멀티테넌트라 재시작은 호스트 전체에 걸린다 — 진행 중 턴은 drain 후 requeue 로
        재전달되므로 유실은 없다. **플래그 clear 가 성공했을 때만 재시작한다**
        (clear 없이 재시작하면 기동 직후 플래그를 또 읽어 재시작 루프가 된다)."""
        for uid in (user_ids or []):
            if not user_allowed(uid):
                continue
            user = roster.get(uid)
            if not user:
                continue
            ok = user_api(user["apiKey"], "PATCH", "/api/bot/status",
                          {"force_restart": False})
            if ok is None:
                logger.error(f"force_restart clear failed user={uid} — 재시작 보류")
                continue
            logger.warning(f"force_restart requested by user={uid} — restarting daemon "
                           "(systemd Restart=always 가 재기동)")
            return True
        return False

    def drain(self) -> int:
        """진행 중인 턴이 끝날 때까지 대기. 남은 개수를 반환(0이면 깨끗이 종료)."""
        sec = int(config.get("shutdown_drain_sec", 90))
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:  # py<3.9
            self._executor.shutdown(wait=False)
        with self._spawned_guard:
            n = len(self._inflight)
        if n:
            logger.info(f"draining {n} in-flight turn(s), up to {sec}s")
        deadline = time.time() + sec
        while time.time() < deadline:
            with self._spawned_guard:
                if not self._inflight:
                    logger.info("drained cleanly")
                    return 0
            time.sleep(0.5)
        return self.requeue_inflight()

    def requeue_inflight(self) -> int:
        """드레인 시한을 넘긴 턴을 되돌린다 — processed 해제 + 고아 프로세스 정리."""
        with self._spawned_guard:
            items = list(self._inflight.items())
        for msg_id, msg in items:
            uid = msg.get("user_id")
            project = msg.get("project", "general") or "general"
            user = roster.get(uid)
            if not user:
                logger.error(f"requeue skipped msg #{msg_id}: unknown user {uid}")
                continue
            api_key = user["apiKey"]
            # 컨테이너 안 claude 는 exec 클라이언트를 죽여도 살아남는다(실측 확인).
            # 정리하지 않으면 재전달된 메시지가 같은 세션에서 두 번 돌게 된다.
            try:
                if ctr.enabled_for(uid):
                    ctr.kill_turns(uid)
                else:
                    kill_systemd_turns(uid)
            except Exception as e:
                logger.warning(f"kill_turns failed user={uid}: {e}")
            ok = user_api(api_key, "PATCH", "/api/bot/message",
                          {"id": msg_id, "updates": {"processed": False, "fetched_at": None}})
            if ok is None:
                logger.error(f"requeue FAILED msg #{msg_id} — 유실 위험")
                continue
            logger.info(f"requeued msg #{msg_id} user={uid} project={project}")
            try:
                self.set_working(api_key, False, project)
                self.reply(api_key,
                           "(서버 업데이트로 작업이 중단됐어요. 잠시 후 자동으로 다시 처리할게요.)",
                           [msg_id], project)
            except Exception:
                pass
        return len(items)

    def keep_services(self):
        with roster._lock:
            ids = set(roster._users.keys())
        try:
            ctr.keep_services(ids, limits_for=lambda uid: user_limits(uid, peek=True))
        except Exception as e:
            logger.warning(f"keep_services failed: {e}")

    def set_working(self, api_key: str, working: bool, project: str,
                    task: str | None = None, msg_id=None):
        """턴 진행 표시. 배치 heartbeat 는 last_heartbeat 만 갱신하므로 이 값을 덮지 않는다."""
        body = {"is_working": working, "cloud": True, "project": project}
        if working:
            body["current_task"] = task
            body["message_ids"] = [msg_id] if msg_id else None
        try:
            user_api(api_key, "POST", "/api/bot/heartbeat", body)
        except Exception as e:  # 표시 실패로 턴이 죽으면 안 된다
            logger.warning(f"set_working({working}) failed: {e}")

    def clear_stale_working(self):
        """기동 시 남아 있는 '작업 중' 표시를 정리한다.
        턴 도중에 데몬이 죽으면 is_working=true 가 그대로 남는데, 배치 heartbeat 가
        last_heartbeat 를 계속 갱신하므로 웹의 stale 판정(60초)에도 걸리지 않아
        '생각 중...' 이 영원히 도는 상태가 된다."""
        with roster._lock:
            users = list(roster._users.values())
        for u in users:
            try:
                user_api(u["apiKey"], "POST", "/api/bot/heartbeat",
                         {"is_working": False, "cloud": True})
            except Exception:
                pass

    def heartbeats(self):
        """전 유저 온라인 표시.

        호스트 단위 배치 1회로 처리한다. 유저별로 보내면 안 쓰는 유저까지
        하루 2,880회씩 붙어 가입자 수에 선형 비례한다.
        구 웹(배치 엔드포인트 없음)에서는 예전 방식으로 되돌아간다."""
        if host_api("POST", "/api/cloud/heartbeat", {}) is not None:
            return
        with roster._lock:
            users = list(roster._users.values())
        for u in users:
            user_api(u["apiKey"], "POST", "/api/bot/heartbeat", {
                "is_working": False, "cloud": True,
            })

    def run(self):
        logger.info("cloud daemon started")
        try:
            reap_orphan_turns()
        except Exception as e:  # 정리 실패가 기동을 막으면 안 된다
            logger.error(f"orphan reap failed: {e}")
        if config.get("container", {}).get("enabled"):
            try:
                ctr.reap_orphan_turns()
            except Exception as e:
                logger.error(f"container orphan reap failed: {e}")
            ensure_inter_container_block()
            check_container_slice()
        # 재시작 시 지난 턴의 잔여 env 파일 정리 (600, 시크릿 잔존 방지)
        try:
            for f in _turnenv_dir().glob("*.env"):
                f.unlink()
        except Exception:
            pass
        roster.sync(force=True)
        self.clear_stale_working()
        if ctr.always_on():
            # 호스트 재부팅·데몬 재시작 뒤 상시 컨테이너와 등록 서비스 복구
            threading.Thread(target=self.keep_services, daemon=True).start()
        UsageThread().start()
        HandoffThread().start()
        last_heartbeat = 0.0
        last_reap = 0.0
        poll_interval = config.get("poll_interval_sec", 3)
        errors = 0
        while not shutdown_event.is_set():
            try:
                now = time.time()
                roster.sync()
                if now - last_heartbeat > 30:
                    threading.Thread(target=self.heartbeats, daemon=True).start()
                    last_heartbeat = now
                # 유휴 컨테이너 정지 (5분마다) — MAX(상시 유지) 유저는 건너뜀
                if config.get("container", {}).get("enabled") and now - last_reap > 300:
                    threading.Thread(
                        target=ctr.reap_idle, daemon=True,
                        kwargs={"skip": lambda uid: bool(
                            (user_limits(uid, peek=True) or {}).get("containerAlwaysOn"))},
                    ).start()
                    if ctr.always_on():
                        threading.Thread(target=self.keep_services, daemon=True).start()
                    last_reap = now

                result = host_api("GET", "/api/cloud/poll")
                if result is None:
                    errors += 1
                    shutdown_event.wait(min(30, 2 ** errors))
                    continue
                errors = 0
                _set_usage_refresh(result.get("usage_refresh"))
                if self.handle_force_restart(result.get("force_restart")):
                    break  # → drain() → 프로세스 종료 → systemd 재기동

                spawned_any = False
                # 우선 큐: MAX 티어 메시지를 먼저 워커에 배정 (정렬은 안정적 — 같은 티어끼리는 도착순)
                pending = sorted(
                    result.get("pending", []),
                    key=lambda m: 0 if (user_limits(m.get("user_id"), peek=True) or {}).get("priorityQueue") else 1)
                for msg in pending:
                    if not user_allowed(msg.get("user_id")):
                        continue  # 다른 호스트 담당 유저
                    msg_id = msg.get("id")
                    with self._spawned_guard:
                        if msg_id in self._spawned:
                            continue
                        self._spawned.add(msg_id)
                    spawned_any = True
                    self._executor.submit(self._process_safe, msg)

                if not spawned_any:
                    shutdown_event.wait(poll_interval)
            except Exception as e:
                errors += 1
                logger.error(f"loop error: {e}", exc_info=True)
                shutdown_event.wait(min(30, 2 ** errors))
        self.drain()
        logger.info("cloud daemon stopped")


def _split_chunks(text: str, limit: int = 3500) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def main():
    global config
    if not CONFIG_PATH.exists():
        print(f"config not found: {CONFIG_PATH}", file=sys.stderr)
        sys.exit(1)
    config = json.loads(CONFIG_PATH.read_text())
    for k in ("api_url", "host_key"):
        if not config.get(k):
            print(f"config missing: {k}", file=sys.stderr)
            sys.exit(1)
    ctr.init(config, logger)

    def handle_sig(_sig, _frm):
        shutdown_event.set()
    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    CloudWorker().run()


if __name__ == "__main__":
    main()
