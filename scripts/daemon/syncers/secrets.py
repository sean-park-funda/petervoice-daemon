"""Secrets syncer: periodically sync secrets from Supabase to local .env and os.environ."""

import os
import json
import re
import threading

import daemon.globals as g
from daemon.globals import config, SECRETS_ENV_PATH, shutdown_event, logger
from daemon.api import api_request

_KEYRING_SERVICE = "agent-skills"
_GOOGLE_SKILLS = ["google-docs", "google-calendar", "google-sheets", "google-drive", "gmail"]
_GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.labels",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]


# 직원 개인 공간에서 받지 않는 이름 — 프로그램이 도는 방식을 바꾸는 값이다. 막이 규칙은 이 프로세스가 HOME · PATH · 클로드 자리를 보고 만든다
_NOT_A_SECRET = re.compile(
    r"^(HOME|PATH|TMPDIR|SHELL|USER|LOGNAME|LANG|LC_\w+|ENV|BASH_ENV|ZDOTDIR|IFS|(HTTPS?|ALL|NO|FTP)_PROXY|MAC_CHROMIUM_TMPDIR|"
    r"(CLAUDE|ANTHROPIC|PV_|DYLD_|LD_|GIT_|NODE_|PYTHON|SSL_|NPM_CONFIG|AGENT_BROWSER_)\w*)$", re.I)


def _env() -> dict:
    """비밀값을 넣는 곳. 직원 개인 공간이면 이 프로세스의 환경이 아니라 막이 안에서 도는 클로드에게만 줄 표다(limits.build_claude_env)."""
    return g.member_env if g.MEMBER_SPACE else os.environ


def _usable(key: str, value: str) -> bool:
    return not g.MEMBER_SPACE or (bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)) and not _NOT_A_SECRET.match(key) and "\0" not in value)


class SecretsSyncer(threading.Thread):
    SYNC_INTERVAL = 60

    def __init__(self):
        super().__init__(daemon=True, name="secrets-syncer")
        self.api_key = config["api_key"]
        self._last_google_refresh_token: str | None = None
        # 키체인 접근이 GUI 인증창에 막힌 적이 있으면 True — 이후 시도 중단
        self._keyring_blocked = False
        # 직전 싱크에서 주입한 시크릿 키 집합 — 이번에 사라진 키를 os.environ에서 제거하기 위해 추적
        self._synced_keys: set[str] = set()

    def _sync_google_keyring(self):
        """Sync Google OAuth token from env vars to keyring for all Google skills."""
        refresh_token = os.environ.get("GOOGLE_REFRESH_TOKEN")
        client_id = os.environ.get("GOOGLE_CLIENT_ID")
        client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")

        if not (refresh_token and client_id and client_secret):
            return

        # Skip if token hasn't changed since last sync
        if refresh_token == self._last_google_refresh_token:
            return

        # 시도 전에 먼저 마킹 — 키체인이 GUI 인증창을 띄워 블록되면 이 함수는
        # 영영 반환하지 않는다. 아래에서 마킹하면 60초마다 새 스레드+새 인증창이
        # 무한히 쌓인다(실측: 3시간에 166개). 실패해도 재시도하지 않는 편이 안전하다.
        self._last_google_refresh_token = refresh_token

        try:
            import keyring
        except ImportError:
            logger.debug("[secrets] keyring not installed, skipping Google keyring sync")
            return

        token_json = json.dumps({
            "token": None,
            "refresh_token": refresh_token,
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": client_id,
            "client_secret": client_secret,
            "scopes": _GOOGLE_SCOPES,
        })

        updated = []
        for skill in _GOOGLE_SKILLS:
            key = f"{skill}-token-json"
            try:
                existing = keyring.get_password(_KEYRING_SERVICE, key)
                if existing:
                    existing_data = json.loads(existing)
                    if existing_data.get("refresh_token") == refresh_token:
                        continue
                keyring.set_password(_KEYRING_SERVICE, key, token_json)
                updated.append(skill)
            except Exception:
                pass

        if updated:
            logger.info(f"[secrets] Google keyring synced for: {', '.join(updated)}")

    def _clear_synced(self):
        had_file = SECRETS_ENV_PATH.exists() and SECRETS_ENV_PATH.stat().st_size > 0
        if not self._synced_keys and not had_file:
            return
        for k in self._synced_keys:
            _env().pop(k, None)
        self._synced_keys = set()
        if had_file:
            SECRETS_ENV_PATH.write_text("", encoding="utf-8")
            os.chmod(SECRETS_ENV_PATH, 0o600)
        logger.info("[secrets] No secrets allowed on this device — cleared what was synced")

    def sync_once(self):
        result = api_request(self.api_key, "GET", "/api/secrets?raw=true", timeout=10)
        if result is None:
            logger.warning("[secrets] Failed to fetch secrets from API")
            return

        secrets = result.get("secrets", [])
        if not secrets:
            # 기기 데몬: 허용된 비밀값이 0개인 것은 정상 상태다 — 받아 둔 것을 지운다
            # (허용을 거두면 1분 안에 그 기기에서 실제로 사라지게). 본기기는 지금처럼 건너뛴다.
            # 직원 개인 공간도 같다 — 본인이 연결을 끊으면 곧바로 사라져야 한다
            if g.DEVICE_NAME or g.MEMBER_SPACE:
                self._clear_synced()
            return

        lines = []
        keys = []
        for s in secrets:
            key = s.get("key", "").strip()
            value = s.get("value", "").strip()
            if key and value and _usable(key, value):
                safe_value = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
                lines.append(f'{key}="{safe_value}"')
                keys.append(key)
                _env()[key] = value

        SECRETS_ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
        SECRETS_ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(SECRETS_ENV_PATH, 0o600)

        # 이번 사이클에 사라진 시크릿(예: 외부 연동 해제)을 os.environ에서도 제거
        # → "연결 해제"가 데몬 재시작 없이 ~60초 내 실제로 차단됨 (메모리에 잔존 방지)
        new_keys = set(keys)
        removed = self._synced_keys - new_keys
        for k in removed:
            _env().pop(k, None)
        self._synced_keys = new_keys

        log_msg = f"[secrets] Synced {len(keys)} secrets: {', '.join(keys)}"
        if removed:
            log_msg += f" | Removed {len(removed)}: {', '.join(sorted(removed))}"
        logger.info(log_msg)

        # Sync Google tokens to keyring — run in a separate thread with timeout
        # to prevent blocking on headless keychain GUI prompts (launchd context)
        # 한 번 막히면 이 데몬 수명 동안 다시 시도하지 않는다 (인증창 누적 방지).
        # Google 스킬들은 keyring 없이 환경변수(GOOGLE_REFRESH_TOKEN)로도 동작한다.
        if not self._keyring_blocked:
            t = threading.Thread(target=self._sync_google_keyring, daemon=True)
            t.start()
            t.join(timeout=5)
            if t.is_alive():
                self._keyring_blocked = True
                logger.warning(
                    "[secrets] keyring sync blocked (keychain prompt/locked) — "
                    "disabled for this daemon run; Google skills use env vars instead"
                )

    def run(self):
        logger.info("[secrets] Syncer started")
        try:
            self.sync_once()
        except Exception as e:
            logger.error(f"[secrets] Initial sync error: {e}")

        while not shutdown_event.is_set():
            shutdown_event.wait(self.SYNC_INTERVAL)
            if shutdown_event.is_set():
                break
            try:
                self.sync_once()
            except Exception as e:
                logger.error(f"[secrets] Sync error: {e}")

        logger.info("[secrets] Syncer stopped")
