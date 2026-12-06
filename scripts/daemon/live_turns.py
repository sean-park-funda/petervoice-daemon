"""실행 중인 턴에 메시지 넣기 (2026-11-30 · 계획서 peter-voice docs/plans/2026-11-30-mid-turn-messages.md).

`claude -p --input-format stream-json` 으로 띄우면 stdin 이 열려 있는 동안 사용자 메시지를 더 쓸 수 있다.
CLI 는 돌던 도구 호출이 끝난 직후 **같은 턴에서** 그 메시지를 읽고(`--replay-user-messages` 가 읽은 순간
우리가 붙인 uuid 를 그대로 돌려준다), 턴이 먼저 끝났으면 같은 프로세스에서 다음 턴으로 이어 처리한다.
(CLI 2.1.332 실험 확인: 메시지마다 uuid 가 따로 돌아온다 · 중단 제어 요청 뒤에도 줄 선 메시지는 남아 이어서 돈다)

LiveTurn = 한 프로세스의 입력 창구.
    first(text)         첫 메시지
    inject(text, msgs)  실행 중 메시지 — 더 받을 수 없으면 None(호출자는 평소 대기열로 보낸다)
    interrupt()         중단 제어 요청(프로세스 · 세션은 남는다) — 입력이 이미 닫혔으면 None(호출자는 신호로)
    mark_read(uuid)     CLI 가 읽었다고 돌려준 uuid
    try_finish()        result 이벤트 때: 안 읽힌 메시지가 없으면 입력을 닫는다(→ CLI 가 스스로 끝난다)
    abort()             프로세스가 끝났거나 버릴 때: 입력을 닫고 안 읽힌 메시지를 돌려준다(→ 평소 대기열로)

자동 메시지(릴레이 · 알림)만 넣는 경우(2026-12-01 · config stream_input_auto)는 auto_room() 이 0 보다 클 때만 —
자동 메시지로 시작했고 사람 글이 끼어들지 않은 턴, 상한(통 수 · 시간 창) 안. 사람이 답을 기다리는 턴에 릴레이 일을 얹으면
그 답이 릴레이 일이 끝날 때까지 늦어지기 때문이다(답은 턴이 끝나야 나간다).

쓰기는 전용 스레드가 한다 — CLI 가 stdin 을 안 읽어 파이프가 막혀도 메시지를 받는 쪽 스레드가 멈추지 않게.
잃지 않는 장치: inject 와 try_finish 는 같은 잠금 아래라 「닫는 중에 넣기」가 없고, 넣었는데 안 읽힌 것은
어떤 경로로 끝나든 abort()/unread() 로 호출자에게 돌아간다.
"""

import json
import logging
import queue
import threading
import time
import uuid as _uuid

_logger = logging.getLogger("claude-daemon")

_CLOSE = object()


class PipeLines:
    """파이프에서 줄을 읽는다 — select 로 기다리되 **파이썬 버퍼에 남은 줄을 놓치지 않게** fd 에서 직접 읽어 스스로 쪼갠다.

    `select([proc.stdout])` 뒤 `proc.stdout.readline()` 은 BufferedReader 가 한 번에 여러 줄을 가져가 둘째 줄부터 버퍼에
    남기는데, select 는 fd 만 봐서 그 줄을 「없음」으로 본다. 예전에는 CLI 가 result 뒤 스스로 끝나 EOF 때 비워졌지만,
    스트리밍 입력에서는 우리가 result 를 봐야 입력을 닫고 CLI 가 끝난다 — result 줄이 버퍼에 남으면 서로 기다린다(리뷰 11/30)."""

    def __init__(self, stream):
        self._fd = stream.fileno()
        self._buf = bytearray()
        self._eof = False

    def readline(self, timeout: float) -> bytes | None:
        """한 줄(개행 포함). 시간 안에 완성된 줄이 없으면 None, 스트림이 끝났으면 b\"\"."""
        import os
        import select
        while True:
            i = self._buf.find(b"\n")
            if i >= 0:
                line = bytes(self._buf[:i + 1])
                del self._buf[:i + 1]
                return line
            if self._eof:
                line = bytes(self._buf)
                self._buf.clear()
                return line
            ready, _, _ = select.select([self._fd], [], [], timeout)
            if not ready:
                return None
            chunk = os.read(self._fd, 65536)
            if chunk:
                self._buf += chunk
            else:
                self._eof = True

# 실행 중에 넣는 메시지의 머리말 — 「덧붙임 / 바꾸기」를 사람이 고르지 않고 에이전트가 글을 보고 판단한다(계획서 6절).
MID_TURN_HEADER = (
    "[실행 중 전달 — 네가 작업하는 도중에 유저가 보낸 메시지다. 하던 일의 정정인지 · 덧붙임인지 · 끝난 뒤에 할 일인지 · "
    "질문인지 스스로 판단해 반영하고, 어떻게 받아들였는지 답에 한 줄로 밝혀라. 되돌릴 수 없는 행동(배포 · 발송 · 삭제 · 결제) "
    "직전인데 뜻이 애매하면 멈추고 물어라.]"
)
RIDER_HEADER = "━━━ 같이 와 있던 자동 메시지 (유저 메시지와 함께 보고 판단한다 · 릴레이에는 답장하지 않는다) ━━━"
# 자동 메시지(릴레이 · 알림)만 실행 중에 넣을 때의 머리말 (2026-12-01 · config stream_input_auto).
# 유저 글이 아니라는 것과 「순서는 네가 정한다」를 밝힌다 — 뒤의 릴레이가 앞의 것을 바꾸거나 거두는 경우가 이 기능의 까닭이다.
AUTO_MID_TURN_HEADER = (
    "[실행 중 전달 — 네가 작업하는 도중에 도착한 자동 메시지(다른 담당의 릴레이 · 알림)다. 유저가 지금 친 글이 아니다. "
    "지금 하는 일을 바꾸거나 거두는 내용(정정 · 취소 · 추가 정보)이면 바로 반영하고, 별개의 일이면 하던 일을 먼저 끝낸 뒤 "
    "이 턴에서 이어서 처리해라 — 순서는 네가 정한다. 되돌릴 수 없는 행동(배포 · 발송 · 삭제 · 결제) 직전인데 이 메시지가 "
    "그 행동과 엇갈리면 멈추고 다시 확인해라. 릴레이에는 답장하지 않는다. 답에는 이 메시지를 어떻게 처리했는지 한 줄로 밝혀라.]"
)
AUTO_MAX_DEFAULT = 6            # 한 턴에 넣는 자동 메시지 상한 — 릴레이가 몰리는 담당의 턴이 끝없이 늘어나지 않게
AUTO_WINDOW_MIN_DEFAULT = 45    # 턴이 이만큼 돌았으면 더 넣지 않는다(시간 제한에 걸리지 않게) — 그 뒤 것은 평소처럼 다음 턴


def mid_turn_text(body: str, rider_text: str = "") -> str:
    """실행 중에 넣을 본문: 머리말 + 유저 글 (+ 같이 와 있던 자동 메시지)."""
    out = f"{MID_TURN_HEADER}\n\n{body}"
    if rider_text:
        out += f"\n\n{RIDER_HEADER}\n{rider_text}"
    return out


def auto_mid_turn_text(body: str) -> str:
    """자동 메시지만 실행 중에 넣을 본문: 머리말 + 릴레이(여러 통이면 묶음 본문)."""
    return f"{AUTO_MID_TURN_HEADER}\n\n{body}"


class LiveTurn:
    def __init__(self, project: str, proc, logger=None):
        self.project = project
        self.proc = proc
        self._log = logger
        # 자동 메시지 넣기 판정용 (worker._drain_auto_into_live) — 러너가 턴을 띄울 때 채운다
        self.base_auto = False          # 이 턴을 시작시킨 글이 자동 메시지인가(사람이 답을 기다리는 턴에는 넣지 않는다)
        self.started = time.time()      # 턴 시작 시각(재시도로 창구를 새로 만들면 러너가 앞 창구 값을 물려준다)
        self.auto_injected = 0          # 이 턴에 넣은 자동 메시지 통 수(자동만 넣은 것 — 사람 글에 같이 탄 것은 세지 않는다)
        self.human_injected = False     # 실행 중에 사람 글이 들어왔는가 — 들어왔으면 그 사람이 답을 기다린다
        self._lock = threading.Lock()
        self._accepting = True     # 새 메시지를 받는가
        self._closed = False       # 입력을 닫았는가(닫기 예약 포함)
        self._q: queue.Queue = queue.Queue()
        self._entries: dict[str, dict] = {}   # uuid → 넣은 메시지
        self._order: list[str] = []
        self.first_uuid: str | None = None
        self._interrupts = 0
        self._writer = threading.Thread(target=self._write_loop, daemon=True, name=f"live-in:{project}")
        self._writer.start()

    # ── 쓰기 스레드 ──
    def _write_loop(self):
        stdin = self.proc.stdin
        while True:
            item = self._q.get()
            if item is _CLOSE:
                break
            try:
                stdin.write(item)
                stdin.flush()
            except Exception as e:  # noqa: BLE001 — 프로세스가 먼저 죽었다(BrokenPipe 등). 안 읽힌 것은 abort() 가 돌려준다
                if self._log:
                    self._log.warning(f"[live] stdin write failed for {self.project}: {e}")
                with self._lock:
                    self._accepting = False
                    self._closed = True
                break
        try:
            stdin.close()
        except Exception:  # noqa: BLE001
            pass

    def _send(self, obj: dict):
        self._q.put((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    @staticmethod
    def _user_line(uid: str, text: str) -> dict:
        return {"type": "user", "uuid": uid, "message": {"role": "user", "content": text}}

    # ── 넣기 ──
    def first(self, text: str) -> str:
        self.first_uuid = str(_uuid.uuid4())
        self._send(self._user_line(self.first_uuid, text))
        return self.first_uuid

    def inject(self, text: str, msgs: list, carried: bool = False, ephemeral: list | None = None,
               auto_only: bool = False) -> str | None:
        """실행 중인 턴에 넣는다. msgs = 이 한 통이 소비하는 원본 메시지들(사람 글 + 같이 탄 자동 메시지).
        ephemeral = 이 글의 첨부를 내려받은 임시 파일들(턴이 끝나면 호출자가 지운다).
        auto_only = 사람 글 없이 자동 메시지만 넣는 것(상한 계산 · 재시도 때 이어받기에 쓴다)."""
        with self._lock:
            if not self._accepting:
                return None
            uid = str(_uuid.uuid4())
            self._entries[uid] = {"uuid": uid, "text": text, "msgs": list(msgs), "read": False,
                                  "at": time.time(), "carried": carried, "ephemeral": list(ephemeral or []),
                                  "auto_only": bool(auto_only)}
            self._order.append(uid)
            if auto_only:
                self.auto_injected += len(msgs)
            else:
                self.human_injected = True
            self._send(self._user_line(uid, text))
            return uid

    def interrupt(self) -> str | None:
        with self._lock:
            if self._closed:
                return None
            self._interrupts += 1
            rid = f"pv-interrupt-{self._interrupts}"
            self._send({"type": "control_request", "request_id": rid, "request": {"subtype": "interrupt"}})
            return rid

    # ── 읽음 · 끝내기 ──
    def mark_read(self, uid: str) -> dict | None:
        """CLI 가 돌려준 uuid — 우리가 넣은 것이고 처음 읽힌 것이면 그 항목을 돌려준다."""
        with self._lock:
            e = self._entries.get(uid)
            if not e or e["read"]:
                return None
            e["read"] = True
            e["read_at"] = time.time()
            return e

    def _unread_locked(self) -> list:
        return [self._entries[u] for u in self._order if not self._entries[u]["read"]]

    def unread(self) -> list:
        with self._lock:
            return self._unread_locked()

    def injected(self) -> list:
        with self._lock:
            return [self._entries[u] for u in self._order]

    def try_finish(self) -> bool:
        """턴이 끝났다(result). 안 읽힌 메시지가 없으면 입력을 닫고 True, 있으면 False(CLI 가 다음 턴으로 이어 읽는다)."""
        with self._lock:
            if self._closed:
                return True
            if self._unread_locked():
                return False
            self._accepting = False
            self._closed = True
            self._q.put(_CLOSE)
            return True

    def stop_accepting(self):
        """더 받지 않는다(종료 드레인 등). 입력은 열어 둔다 — 이미 넣은 것은 읽혀야 하고 중단 요청도 보낼 수 있어야 한다."""
        with self._lock:
            self._accepting = False

    def abort(self) -> list:
        """입력을 닫고 안 읽힌 메시지를 돌려준다. 여러 번 불러도 된다."""
        with self._lock:
            self._accepting = False
            if not self._closed:
                self._closed = True
                self._q.put(_CLOSE)
            return self._unread_locked()

    @property
    def accepting(self) -> bool:
        return self._accepting and not self._closed

    def auto_room(self, limit: int, window_sec: float) -> int:
        """자동 메시지를 몇 통 더 넣어도 되는가(0 = 넣지 않는다). 사람이 답을 기다리는 턴 · 오래 돈 턴 · 상한에 닿은 턴은 0."""
        with self._lock:
            if not self._accepting or self._closed or not self.base_auto or self.human_injected:
                return 0
            if window_sec > 0 and time.time() - self.started > window_sec:
                return 0
            return max(0, int(limit) - self.auto_injected)

    @property
    def closed(self) -> bool:
        return self._closed


# ── 담당(프로젝트 키)별 실행 중 창구 ──
_live: dict[str, LiveTurn] = {}
_live_lock = threading.Lock()


def register(project: str, turn: LiveTurn):
    with _live_lock:
        _live[project] = turn


def unregister(project: str, turn: LiveTurn):
    with _live_lock:
        if _live.get(project) is turn:
            del _live[project]


def get(project: str) -> LiveTurn | None:
    with _live_lock:
        return _live.get(project)


def accepting(project: str) -> bool:
    t = get(project)
    return bool(t and t.accepting)


def entry_ids(entry: dict) -> list:
    """넣은 한 통이 소비한 서버 메시지 id 들."""
    out = []
    for m in entry.get("msgs") or []:
        for i in (m.get("merged_ids") or [m.get("id")]):
            if i is not None and i not in out:
                out.append(i)
    return out


# ── 기본 켜짐 + CLI 판 확인 (2026-12-06 Sean 「설치형에다가 다 기본으로 넣어 줘 · 켜는 것도 기본으로」) ──
# 스트리밍 입력의 약속(메시지마다 uuid 되돌림 · 중단 뒤 줄 선 메시지 이어 돌기 · 입력을 닫아도 줄 선 메시지 처리)은
# CLI 2.1.332 에서 실험하고 2.1.332~337 로 운영하며 확인했다. 그보다 낮은 판은 확인한 적이 없어 켜지 않는다(예전처럼 다음 턴).
# 고객 맥의 CLI 는 업데이터가 최신으로 올리지만, 멈춘 맥이 있어도 턴이 깨지지 않게 하는 장치다.
MIN_CLI_VERSION = (2, 1, 332)
CLI_TTL_KNOWN = 600      # 판을 안 뒤 다시 보는 간격(초) — 업데이터가 도는 중에 판이 바뀔 수 있다
CLI_TTL_UNKNOWN = 60     # 못 알아냈을 때(과부하 · 설치 중)는 더 자주 다시 본다

_cli = {"at": 0.0, "ok": False, "ver": None, "busy": False, "known": False, "warned": False}
_cli_lock = threading.Lock()


def parse_cli_version(text) -> tuple | None:
    """`claude --version` 출력("2.1.337 (Claude Code)")에서 (2, 1, 337). 못 읽으면 None."""
    import re
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def _probe_cli_version() -> tuple | None:
    """설치된 claude 의 판. 실행이 안 되거나 제시간에 답이 없으면 None(모름)."""
    import subprocess
    try:
        import daemon.globals as g
        cmd = g.CLAUDE_CMD
    except Exception:  # noqa: BLE001 — 데몬 밖(시험 · 도구)에서 불렸다
        cmd = "claude"
    try:
        r = subprocess.run([cmd, "--version"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_cli_version(r.stdout) if r.returncode == 0 else None


_probe = _probe_cli_version   # 시험이 갈아 끼운다


def _refresh_cli(log=None):
    try:
        ver = _probe()
    except Exception:  # noqa: BLE001 — 확인이 실패해도 턴은 예전 방식으로 돈다
        ver = None
    with _cli_lock:
        was = (_cli["known"], _cli["ok"], _cli["ver"])
        if ver is not None:
            _cli.update(ok=ver >= MIN_CLI_VERSION, ver=ver, known=True)
        # 못 알아냈으면 앞에서 알던 값을 그대로 둔다(처음부터 모르면 꺼짐)
        _cli["at"] = time.time() if ver is not None else time.time() - CLI_TTL_KNOWN + CLI_TTL_UNKNOWN
        _cli["busy"] = False
        now = (_cli["known"], _cli["ok"], _cli["ver"])
        warn_unknown = ver is None and not _cli["known"] and not _cli["warned"]
        if warn_unknown:
            _cli["warned"] = True
    if log and warn_unknown:
        # 한 번도 판을 못 알아낸 맥 — 조용히 꺼진 채 두지 않는다(「왜 안 켜졌나」를 로그로 가를 수 있게, 한 번만)
        log.warning(f"[live] mid-turn input off for now — could not read the Claude CLI version "
                    f"(retrying every {CLI_TTL_UNKNOWN}s; messages wait for the next turn)")
    if log and now != was and now[0]:
        v = ".".join(str(x) for x in now[2])
        need = ".".join(str(x) for x in MIN_CLI_VERSION)
        if now[1]:
            log.info(f"[live] mid-turn input on by default — Claude CLI {v}")
        else:
            log.warning(f"[live] mid-turn input off — Claude CLI {v} is older than {need} (messages wait for the next turn)")


def cli_ready(log=_logger, wait: bool = False) -> bool:
    """설치된 claude CLI 가 스트리밍 입력을 확인한 판(MIN_CLI_VERSION) 이상인가.

    부르는 쪽(폴링 스레드 · 하트비트 · 턴 시작)을 막지 않는다 — 값이 낡았으면 뒤에서 다시 확인하고 지금은 알던 값을 돌려준다.
    한 번도 확인 못 했으면 False(예전 방식). wait=True 는 그 자리에서 확인한다(시험 · 시작 직후 한 번)."""
    with _cli_lock:
        stale = time.time() - _cli["at"] > CLI_TTL_KNOWN
        if not stale or _cli["busy"]:
            return _cli["ok"]
        _cli["busy"] = True
    if wait:
        _refresh_cli(log)
    else:
        try:
            threading.Thread(target=_refresh_cli, args=(log,), daemon=True, name="live-cli-version").start()
        except Exception:  # noqa: BLE001 — 스레드를 못 띄웠다(한도 등). 확인 중 표시를 풀어 다음 호출이 다시 시도하게 한다
            with _cli_lock:
                _cli["busy"] = False
    with _cli_lock:
        return _cli["ok"]


def enabled(config: dict, is_windows: bool = False) -> bool:
    """이 데몬이 실행 중 전달을 쓰는가 — **기본 켜짐**(2026-12-06). 윈도우는 파이프 select 가 달라 뺀다.

    config `stream_input`: 없음 = 켜짐(단, CLI 가 확인한 판 이상일 때만) · false = 끔 · true = CLI 판과 상관없이 켬."""
    if is_windows:
        return False
    v = config.get("stream_input")
    if v is None:
        return cli_ready()
    return bool(v)


def auto_enabled(config: dict, is_windows: bool = False) -> bool:
    """자동 메시지(릴레이 · 알림)도 실행 중인 턴에 넣는가 — config `stream_input_auto`(기본 꺼짐, stream_input 이 켜져 있어야 한다).
    자동 메시지 묶기를 끈 설치(`merge_auto_messages: false`)에서는 꺼진다 — 도는 턴에 넣는 것도 묶기의 한 가지다."""
    return (enabled(config, is_windows) and bool(config.get("stream_input_auto"))
            and bool(config.get("merge_auto_messages", True)))


def auto_limits(config: dict) -> tuple[int, float]:
    """(한 턴 상한 통 수, 넣는 시간 창 초) — 값이 이상하면 기본값.
    시간 창은 턴 시간 제한(`claude_hard_timeout_sec`)의 절반을 넘지 않는다 — 제한이 15분인 설치에서 14분째에 일을 얹으면
    그 일이 제한에 잘린다. 창 설정이 0(제한 없음)이어도 이 상한은 적용된다."""
    try:
        limit = int(config.get("stream_input_auto_max", AUTO_MAX_DEFAULT))
    except (TypeError, ValueError):
        limit = AUTO_MAX_DEFAULT
    try:
        window = float(config.get("stream_input_auto_window_min", AUTO_WINDOW_MIN_DEFAULT)) * 60
    except (TypeError, ValueError):
        window = AUTO_WINDOW_MIN_DEFAULT * 60
    window = max(0.0, window)
    try:
        hard = float(config.get("claude_hard_timeout_sec", 900) or 900)
    except (TypeError, ValueError):
        hard = 900.0
    if hard > 0:
        window = min(window, hard / 2) if window > 0 else hard / 2
    return max(0, limit), window


def auto_room(project: str, config: dict) -> int:
    """그 담당의 실행 중인 턴에 자동 메시지를 몇 통 더 넣어도 되는가."""
    t = get(project)
    if t is None:
        return 0
    limit, window = auto_limits(config)
    return t.auto_room(limit, window)


_state_q: queue.Queue = queue.Queue()
_state_thread: threading.Thread | None = None
_state_lock = threading.Lock()


def _state_loop():
    while True:
        ids, state, project = _state_q.get()
        try:
            from daemon.api import api_request
            from daemon.globals import config
            api_request(config.get("api_key", ""), "POST", "/api/bot/read",
                        {"ids": ids, "state": state, "project": project}, timeout=10)
        except Exception:  # noqa: BLE001
            pass


def post_state(ids: list, state: str, project: str):
    """웹의 「대기 중 → 읽음」 표시(POST /api/bot/read). 실패해도 턴에 영향이 없게 전용 스레드가 **한 번에 하나씩** 보낸다
    — 서버의 metadata 병합이 읽고-쓰기라, 「대기 중」과 「읽음」이 동시에 가면 늦게 쓴 쪽이 이긴다(리뷰 11/30).
    순서가 뒤바뀌어 가는 것은 괜찮다(서버가 읽음 → 대기 중 되돌림을 받지 않는다).
    옛 웹(자체호스팅 등)에는 이 API 가 없어 조용히 실패한다 — 표시만 안 뜬다."""
    global _state_thread
    ids = [i for i in ids if isinstance(i, int)]
    if not ids:
        return
    with _state_lock:
        if _state_thread is None or not _state_thread.is_alive():
            _state_thread = threading.Thread(target=_state_loop, daemon=True, name="live-read")
            _state_thread.start()
    _state_q.put((ids, state, project))
