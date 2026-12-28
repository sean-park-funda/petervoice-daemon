"""직원 개인 공간 — 회사 맥이 직원의 개인 계정을 회사 클로드로 돌린다 (2026-12-28 「기업용 전환」 3턴째).

대화의 주인은 직원 계정이고 회사 계정에는 아무것도 옮기지 않는다. 사람마다 데몬을 설치하지 않는다 — 회사 데몬이
답을 기다리는 글이 있는 사람만 `claude_daemon.py --config-dir ~/.claude-daemon/members/<번호>` 로 잠깐 띄우고,
10분 쉬면 스스로 꺼진다. 한 프로세스가 두 계정을 다루지 않으므로 세션 · 설정 · 열쇠가 섞일 자리가 없다.

    회사 데몬   MemberSpaces 스레드 — /api/bot/members 를 길게 물어 목록 · 열쇠 · 기다리는 글을 받는다
    직원 프로세스 child_main() — Worker 만 돈다(업데이터 · 하트비트 · 소환 · 포탈 · 스킬 동기화 없음)
    서로 안 보이게 read_guard — 회사의 모든 비서에게 members/ 가, 개인 공간의 비서에게 그 밖이 닫힌다

개인 공간을 돌리는 회사가 아니면(서버의 상태 조회에 member_spaces 가 없으면) 스레드는 아무 요청도 보내지 않는다.
계획: peter-voice docs/plans/2026-12-28-enterprise-mode-ba.md 6 · 7 · 13절
"""
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import daemon.globals as g
from daemon.globals import logger, shutdown_event

OFF_CHECK_SEC = 30      # 개인 공간을 돌리지 않는 회사에서 스위치를 다시 보는 간격
IDLE_EXIT_SEC = 600     # 직원 프로세스가 쉬다 꺼지는 시간
STOP_GRACE_SEC = 100    # 끄라고 한 뒤 도는 턴이 끝나기를 기다리는 시간
CONFIRM_CHECK_SEC = 15   # 주인이 이 맥을 확인하기 전에 다시 물어보는 간격
CRASH_WAIT = (5, 30, 120, 600)   # 켜자마자 죽으면 이만큼씩 쉬었다 다시 켠다
# 직원 프로세스에 넘기는 것 — 회사의 비밀값이 든 환경변수 · 설정은 넘기지 않는다
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")
CONFIG_KEEP = ("api_url", "claude_path", "claude_model", "claude_effort", "claude_seat", "claude_seats", "claude_auto_compact_window",
               "stream_input", "shutdown_drain_sec", "claude_spawn_retry_sec", "poll_interval_sec")


def members_dir() -> Path:
    return g.DAEMON_DIR / "members"


def host_secret() -> str:
    """이 맥의 등록값 — 서버는 회사 열쇠와 이 값이 둘 다 있어야 직원 열쇠를 준다. 회사 비서들에게 닫힌 폴더에 둔다."""
    folder = members_dir()
    folder.mkdir(mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    path = folder / "host.key"
    if not path.exists():
        _write_private(path, secrets.token_urlsafe(48))
    return path.read_text(encoding="utf-8").strip()


def host_code() -> str:
    """이 맥의 확인 번호 — 주인이 로그에서 읽어 화면에 넣어야 등록이 끝난다(웹 lib/member-space.ts codeOf 와 같은 식)."""
    return hashlib.sha256(host_secret().encode()).hexdigest()[:8].upper()


def _write_private(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")   # 0600
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def child_config(member: dict, company: dict) -> dict:
    """직원 프로세스의 config.json — 그 사람의 열쇠와, 회사 설정 가운데 클로드를 띄우는 데 필요한 것만."""
    return {**{k: company[k] for k in CONFIG_KEEP if k in company},
            "api_key": member["api_key"], "username": member.get("username") or "", "bot_name": "개인 공간", "max_concurrent": 1,
            "human_reserved_lanes": 0, "live_meeting_lanes": 1}


class MemberSpaces(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="member-spaces")
        self.running: dict[int, tuple[subprocess.Popen, str]] = {}   # 번호 → (프로세스, 그 프로세스가 쓰는 열쇠)
        self.crashes: dict[int, tuple[int, float]] = {}              # 번호 → (연달아 죽은 횟수, 다시 켜도 되는 시각)
        self.started: dict[int, float] = {}

    def run(self):
        fails = 0
        while not shutdown_event.is_set():
            if not g.hosts_members:
                self._reap()
                if self.running:   # 회사가 개인 공간을 접었다
                    self.stop_all()
                shutdown_event.wait(OFF_CHECK_SEC)
                continue
            try:
                members = self._fetch()
                self._apply(members) if members is not None else self._reap()
                fails = 0 if members is not None else fails + 1
            except Exception as e:  # noqa: BLE001 — 개인 공간의 고장이 회사 비서를 멈추면 안 된다
                fails += 1
                logger.error(f"[member-space] {e}", exc_info=True)
            shutdown_event.wait(min(60, 2 ** fails) if fails else 0.2)
        self.stop_all()

    def _fetch(self) -> list | None:
        """목록. 서버가 안 되면 None — 그때는 돌고 있는 사람을 멈추지 않는다."""
        import requests
        self._reap()
        now = time.time()
        # 죽어서 쉬는 사람은 「떠 있다」로 알린다 — 아니면 서버가 기다리는 글이 있다고 곧바로 답해 쉬지 않고 묻게 된다
        resting = {i for i, (_, until) in self.crashes.items() if until > now}
        known = ",".join(f"{i}:{1 if i in self.running or i in resting else 0}" for i in sorted(self.known))
        resp = requests.get(f"{g.config['api_url']}/api/bot/members", params={"known": known}, timeout=40,
                            headers={"X-Api-Key": g.config["api_key"], "Authorization": f"Bearer {g.config['api_key']}", "x-member-host": host_secret()})
        if resp.status_code != 200:
            logger.warning(f"[member-space] list failed: HTTP {resp.status_code}")
            return None
        data = resp.json()
        if data.get("confirm"):
            if not self.told_code:
                logger.info(f"[member-space] waiting for the owner to confirm this Mac — code {host_code()}")
            self.told_code = True
            shutdown_event.wait(CONFIRM_CHECK_SEC)
        return data.get("members") or []

    known: tuple = ()
    told_code = False

    def _apply(self, members: list) -> None:
        by_id = {int(m["id"]): m for m in members}
        for i, (_, key) in list(self.running.items()):
            if i not in by_id or by_id[i]["api_key"] != key:   # 나갔거나 열쇠가 바뀌었다
                self._stop(i)
        for i in set(self.known) - set(by_id):
            self.crashes.pop(i, None)
        self.known = tuple(by_id)
        for i, m in by_id.items():
            if m.get("waiting") and i not in self.running and self.crashes.get(i, (0, 0.0))[1] <= time.time() and not shutdown_event.is_set():
                self._start(i, m)

    def _start(self, i: int, member: dict) -> None:
        folder = members_dir() / str(i)
        folder.mkdir(mode=0o700, exist_ok=True)
        _write_private(folder / "config.json", json.dumps(child_config(member, g.config), ensure_ascii=False, indent=2))
        env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ} | {"PV_MEMBER_SPACE": "1", "PYTHONUNBUFFERED": "1"}
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parents[1] / "claude_daemon.py"), "--config-dir", str(folder)],
                                env=env, cwd=str(folder), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.running[i], self.started[i] = (proc, member["api_key"]), time.time()
        logger.info(f"[member-space] {i} started (pid {proc.pid})")

    def _reap(self) -> None:
        for i, (proc, _) in list(self.running.items()):
            code = proc.poll()
            if code is None:
                continue
            del self.running[i]
            lived = time.time() - self.started.pop(i, 0)
            if code == 0 or lived > 120:
                self.crashes.pop(i, None)
            else:
                n = self.crashes.get(i, (0, 0.0))[0] + 1
                self.crashes[i] = (n, time.time() + CRASH_WAIT[min(n, len(CRASH_WAIT)) - 1])
            logger.log(20 if code == 0 else 30, f"[member-space] {i} exited (code {code}, {lived:.0f}s)")

    def _stop(self, i: int) -> None:
        """한 사람을 멈춘다. 신호만 보내고 기다리지 않는다 — 도는 턴은 정리하고 끝난다(열쇠가 바뀌었으면 어차피 답을 보내지 못한다)."""
        proc, _ = self.running.pop(i)
        self.started.pop(i, None)
        logger.info(f"[member-space] {i} stopping (pid {proc.pid})")
        try:
            proc.send_signal(signal.SIGTERM)
        except OSError:
            return
        threading.Thread(target=self._finish, args=(proc,), daemon=True).start()

    @staticmethod
    def _finish(proc: subprocess.Popen) -> None:
        try:
            proc.wait(timeout=STOP_GRACE_SEC)
        except subprocess.TimeoutExpired:
            proc.kill()

    def stop_all(self) -> None:
        for i in list(self.running):
            self._stop(i)


def child_main() -> None:
    """직원 프로세스. 회사 데몬이 띄우고, 쉬거나 회사 데몬이 사라지면 스스로 끝난다."""
    from claude_daemon import _recover_after_restart, handle_signal
    from daemon.config import acquire_pid_lock, cleanup_stale_state, load_config, release_pid_lock
    from daemon.sessions import load_sessions
    from daemon.supabase import resolve_user_id
    from daemon.tasks import load_tasks
    from daemon.worker import Worker

    parent = os.getppid()
    cleanup_stale_state()
    pid_file = acquire_pid_lock()
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    try:
        load_config()
        load_sessions()
        load_tasks()
        g.PROMPTS_DIR.mkdir(exist_ok=True)
        if not resolve_user_id():
            logger.error("[member-space] the server did not accept this space's key")
            sys.exit(1)
        worker = Worker()
        worker.start()
        _recover_after_restart(worker)
        quiet = time.time()
        while not shutdown_event.wait(1):
            if not worker.is_alive():
                sys.exit(1)
            if os.getppid() != parent:   # 회사 데몬이 죽었다 — 다시 뜬 데몬이 새로 띄운다
                logger.warning("[member-space] the company daemon is gone — exiting")
                break
            stats = worker.queue_stats()
            if worker.inflight_count() or stats.get("waiting"):
                quiet = time.time()
            elif time.time() - quiet > IDLE_EXIT_SEC:
                logger.info("[member-space] idle — exiting")
                break
        shutdown_event.set()
        worker.shutdown_executors()
        until = time.time() + g.config.get("shutdown_drain_sec", 90) + 5
        while worker.inflight_count() and time.time() < until:
            time.sleep(0.5)
        worker.join(timeout=35)   # 마지막 조회가 끝나기를 기다린다 — 그 사이 온 글은 서버에 남아 다시 띄운다
    finally:
        release_pid_lock(pid_file)
