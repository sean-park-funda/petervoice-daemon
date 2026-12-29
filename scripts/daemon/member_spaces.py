"""직원 개인 공간 — 회사 맥이 직원의 개인 계정을 회사 클로드로 돌린다 (2026-12-28 「기업용 전환」 3 · 4턴째).

대화의 주인은 직원 계정이고 회사 계정에는 아무것도 옮기지 않는다. 사람마다 데몬을 설치하지 않는다 — 회사 데몬이
답을 기다리는 글이 있는 사람만 `claude_daemon.py --config-dir ~/.claude-daemon/members/<번호>` 로 잠깐 띄우고,
10분 쉬면 스스로 꺼진다. 한 프로세스가 두 계정을 다루지 않으므로 세션 · 설정 · 열쇠가 섞일 자리가 없다.

    회사 데몬   MemberSpaces 스레드 — /api/bot/members 를 길게 물어 목록 · 열쇠 · 기다리는 글을 받는다
    직원 프로세스 child_main() — Worker 와 본인의 외부 연결(메일 · 일정) 동기화만 돈다(업데이터 · 하트비트 · 소환 · 포탈 · 스킬 동기화 없음)
    회사 한도   서버가 paused 라고 하면 모두 멈춘다. 끝내지 못한 턴은 다시 될 때 이어서 돈다
    나간 사람   폴더는 14일 남아 본인이 내려받을 수 있고(홈포탈 verifySpaceJwt), 서버가 purge 라고 하면 지운다
    서로 안 보이게 read_guard — 회사의 모든 비서에게 members/ 가, 개인 공간의 비서에게 그 밖이 닫힌다

개인 공간을 돌리는 회사가 아니면(서버의 상태 조회에 member_spaces 가 없으면) 스레드는 아무 요청도 보내지 않는다.
계획: peter-voice docs/plans/2026-12-28-enterprise-mode-ba.md 6 · 7 · 13절
"""
import hashlib
import json
import os
import re
import secrets
import shutil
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
STOP_GRACE_SEC = 150    # 끄라고 한 뒤 도는 턴이 끝나기를 기다리는 시간(직원 프로세스의 정리 90초 + 마지막 조회 35초보다 길게)
CONFIRM_CHECK_SEC = 15   # 주인이 이 맥을 확인하기 전에 다시 물어보는 간격
CRASH_WAIT = (5, 30, 120, 600)   # 켜자마자 죽으면 이만큼씩 쉬었다 다시 켠다
# 직원 프로세스에 넘기는 것 — 회사의 비밀값이 든 환경변수 · 설정은 넘기지 않는다
# 구글 스킬은 환경변수에 토큰이 없으면 맥 키체인의 토큰(회사 대표의 것)을 쓴다 — 연결하지 않은 직원에게 회사 메일이 열리지 않게 키체인을 비운 것으로 보이게 한다
ENV_SET = {"PV_MEMBER_SPACE": "1", "PYTHONUNBUFFERED": "1", "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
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


def _lock_held(path: Path) -> bool:
    """그 폴더의 프로세스가 아직 살아 있는가 — 앞선 회사 데몬이 띄운 것까지 잡힌다(acquire_pid_lock 의 잠금)."""
    try:
        import fcntl
        with open(path) as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def traces_of(i: int) -> list[Path]:
    """한 사람의 폴더 밖에 남은 것 — 클로드의 대화 기록 · 파일 사본 · 임시 폴더 · 브라우저 자리. 폴더를 지우기 전에 불러야 한다."""
    from daemon import read_guard as rg
    folder = members_dir() / str(i)
    names = {rg._slug(p) for p in (str(folder), rg._real(str(folder)))}
    mine = lambda n: any(n == s or n.startswith(s + "-") for s in names)   # noqa: E731 — members/7 이 members/75 를 잡지 않게 끝의 - 까지 본다
    found, sids, others = [], set(), set()
    for root in [*map(Path, rg._transcript_roots(None)), Path(f"/private/tmp/claude-{os.getuid()}")]:
        for d in (root.iterdir() if root.is_dir() else ()):
            here = {m[0] for f in d.iterdir() if (m := re.match(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", f.name))} if d.is_dir() and not d.is_symlink() else set()
            if mine(d.name) and not d.is_symlink():
                found.append(d)
                sids |= here
            else:
                others |= here
    # 이 사람의 비서가 자기 기록 폴더에 남의 세션 번호로 된 파일을 만들어 둘 수 있다 — 회사 쪽에도 있는 번호는 회사 것으로 보고 남긴다
    sids -= others
    if sids:
        for seat in {rg._real(str(s)) for s in rg._seats(None)}:
            for place in (Path(seat) / n for n in rg.BY_SESSION):
                found += [f for f in (place.iterdir() if place.is_dir() else ()) if f.name[:36] in sids]
    try:
        rooms = set(json.loads((folder / "sessions.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        rooms = set()
    if (folder / "projects").is_dir():
        rooms |= {p.name for p in (folder / "projects").iterdir()}
    found += [p for r in rooms if (p := Path(rg.SOCKETS) / hashlib.sha256(f"{folder}|{r}".encode()).hexdigest()[:12]).is_dir()]
    return found


def _unlock(top: Path) -> None:
    """지우지 못하게 잠긴 것(chmod · chflags)을 푼다. 바로가기는 따라가지 않는다."""
    def free(p: str) -> None:
        if hasattr(os, "lchflags"):
            os.lchflags(p, 0)
        if not os.path.islink(p) and os.path.isdir(p):
            os.chmod(p, 0o700)
    free(str(top))
    for at, dirs, files in os.walk(top):
        for n in [*dirs, *files]:
            free(os.path.join(at, n))


def purge(i: int) -> None:
    """한 사람의 폴더와 흔적을 지운다. 바로가기는 따라가지 않는다(rmtree). 다 지우지 못하면 던진다 — 다음에 다시 한다."""
    folder = members_dir() / str(i)
    for p in [*traces_of(i), folder]:
        if p.is_dir() and not p.is_symlink():
            try:
                shutil.rmtree(p)
            except PermissionError:   # 비서가 만든 읽기 전용 폴더가 있다
                _unlock(p)
                shutil.rmtree(p)
        else:
            p.unlink(missing_ok=True)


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
        self.leaving: dict[int, subprocess.Popen] = {}               # 멈추라고 했고 아직 정리 중인 프로세스
        self.purging: dict[int, bool] = {}                           # 지우라고 한 번호 → 다 지웠는가(서버에 알리기 전)
        self.resumed: dict[int, float] = {}                          # 끝내지 못한 글 때문에 띄운 번호 → 그때 대기열 파일의 시각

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
        # (회사 한도로 모두 쉴 때는 반대다 — 떠 있다고 하면 멈추라는 답이 곧바로 온다)
        resting = set() if self.paused else {i for i, (_, until) in self.crashes.items() if until > now}
        known = ",".join(f"{i}:{1 if i in self.running or i in resting else 0}" for i in sorted(self.known))
        done = [i for i, gone in self.purging.items() if gone]
        params = {"known": known, "purged": ",".join(map(str, done)), "purging": ",".join(str(i) for i, gone in self.purging.items() if not gone)}
        resp = requests.get(f"{g.config['api_url']}/api/bot/members", params={k: v for k, v in params.items() if v}, timeout=40,
                            headers={"X-Api-Key": g.config["api_key"], "Authorization": f"Bearer {g.config['api_key']}", "x-member-host": host_secret()})
        if resp.status_code != 200:
            logger.warning(f"[member-space] list failed: HTTP {resp.status_code}")
            return None
        data = resp.json()
        for i in done:
            self.purging.pop(i, None)
        if data.get("confirm"):
            if not self.told_code:   # 주인이 비서에게 「개인 공간 확인 번호」를 물으면 이 줄을 찾는다
                logger.info(f"[member-space] 개인 공간 확인 번호 {host_code()} — waiting for the owner to confirm this Mac")
            self.told_code = True
            shutdown_event.wait(CONFIRM_CHECK_SEC)
        members = data.get("members") or []
        self.paused = bool(data.get("paused"))
        ids = data.get("purge")   # 폴더를 지우는 번호다 — 양의 정수가 아닌 것은 받지 않는다
        self._purge({i for i in (ids if isinstance(ids, list) else []) if type(i) is int and i > 0} - {int(m["id"]) for m in members})
        return members

    known: tuple = ()
    told_code = False
    paused = False

    def _purge(self, ids: set) -> None:
        self.purging = {i: gone for i, gone in self.purging.items() if i in ids}
        for i in ids:
            proc = self.leaving.get(i)
            if i in self.running or (proc and proc.poll() is None) or _lock_held(members_dir() / str(i) / "daemon.pid"):
                self.purging[i] = False   # 아직 끝나지 않았다 — 다음 연락 때 다시 본다
                continue
            self.leaving.pop(i, None)
            try:
                purge(i)
                self.purging[i] = True
                logger.info(f"[member-space] {i} files deleted")
            except OSError as e:
                self.purging[i] = False
                logger.error(f"[member-space] {i} could not be deleted: {e}")

    def _unfinished(self, i: int) -> bool:
        """답을 내지 못하고 멈춘 턴이 남았는가 — 서버에는 이미 처리한 글로 적혀 있어 기다리는 글로 오지 않는다. 띄워도 그대로면 다시 띄우지 않는다."""
        path = members_dir() / str(i) / g.QUEUE_PATH.name
        try:
            at = path.stat().st_mtime
            if self.resumed.get(i) == at or not json.loads(path.read_text(encoding="utf-8")):
                return False
        except (OSError, ValueError):
            return False
        self.resumed[i] = at
        return True

    def _apply(self, members: list) -> None:
        by_id = {int(m["id"]): m for m in members}
        for i, (_, key) in list(self.running.items()):
            if i not in by_id or by_id[i]["api_key"] != key:   # 나갔거나 열쇠가 바뀌었다
                self._stop(i)
            elif self.paused:
                self._stop(i, signal.SIGUSR1)
        for i in set(self.known) - set(by_id):
            self.crashes.pop(i, None)
        self.known = tuple(by_id)
        for i, m in by_id.items():
            self._keep_files_key(i, m.get("files_key") or "")
            if self.paused or i in self.running or self.crashes.get(i, (0, 0.0))[1] > time.time() or shutdown_event.is_set():
                continue
            proc = self.leaving.get(i)
            if proc and proc.poll() is None:   # 앞 프로세스가 정리 중이다 — 끝나면 띄운다
                continue
            self.leaving.pop(i, None)
            if m.get("waiting") or self._unfinished(i):
                self._start(i, m)

    @staticmethod
    def _keep_files_key(i: int, key: str) -> None:
        """이 사람의 문서탭 · 내려받기 토큰을 확인하는 값 — 홈포탈이 읽는다. 끈 뒤에도 폴더를 지울 때까지 남는다."""
        path = members_dir() / str(i) / "files.key"
        if not key or (path.exists() and path.read_text(encoding="utf-8") == key):
            return
        path.parent.mkdir(mode=0o700, exist_ok=True)
        _write_private(path, key)

    def _start(self, i: int, member: dict) -> None:
        folder = members_dir() / str(i)
        folder.mkdir(mode=0o700, exist_ok=True)
        _write_private(folder / "config.json", json.dumps(child_config(member, g.config), ensure_ascii=False, indent=2))
        env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ} | ENV_SET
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

    def _stop(self, i: int, sig: int = signal.SIGTERM) -> None:
        """한 사람을 멈춘다. 신호만 보내고 기다리지 않는다 — 도는 턴은 정리하고 끝난다(열쇠가 바뀌었으면 어차피 답을 보내지 못한다).
        SIGUSR1 = 회사 한도로 쉰다: 멈추는 것은 같고, 끝내지 못한 턴이 있으면 그 방에 알린다."""
        proc, _ = self.running.pop(i)
        self.started.pop(i, None)
        self.leaving[i] = proc
        logger.info(f"[member-space] {i} stopping (pid {proc.pid}{', company limit' if sig == signal.SIGUSR1 else ''})")
        try:
            proc.send_signal(sig)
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


RESTING = "회사 업무에 쓸 클로드 사용량을 남겨 두려고 개인 공간이 잠시 쉽니다. 하던 일은 다시 되면 이어서 하겠습니다."


def child_main() -> None:
    """직원 프로세스. 회사 데몬이 띄우고, 쉬거나 회사 데몬이 사라지면 스스로 끝난다."""
    from claude_daemon import _recover_after_restart, handle_signal
    from daemon.config import acquire_pid_lock, cleanup_stale_state, load_config, release_pid_lock
    from daemon.queue import load_queue
    from daemon.sessions import load_sessions
    from daemon.supabase import resolve_user_id
    from daemon.syncers.secrets import SecretsSyncer
    from daemon.tasks import load_tasks
    from daemon.worker import Worker

    parent = os.getppid()
    cleanup_stale_state()
    pid_file = acquire_pid_lock()
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    resting = threading.Event()
    signal.signal(signal.SIGUSR1, lambda *a: (resting.set(), handle_signal(*a)))
    try:
        load_config()
        load_sessions()
        load_tasks()
        g.PROMPTS_DIR.mkdir(exist_ok=True)
        if not resolve_user_id():
            logger.error("[member-space] the server did not accept this space's key")
            sys.exit(1)
        # 본인이 연결한 메일 · 일정 등. 회사 맥의 키체인에는 쓰지 않는다(회사의 토큰을 덮는다)
        links = SecretsSyncer()
        links._keyring_blocked = True
        try:
            links.sync_once()   # 첫 글을 처리하기 전에
        except Exception as e:  # noqa: BLE001 — 연결을 못 읽어도 대화는 된다
            logger.warning(f"[member-space] connections not loaded: {e}")
        links.start()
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
        if resting.is_set():
            for project in {m.get("project") or "general" for m in load_queue()}:   # reply_to 없이 — 다시 떴을 때 「이미 답했다」로 보고 버리지 않게
                worker.reply(RESTING, project=project)
    finally:
        release_pid_lock(pid_file)
