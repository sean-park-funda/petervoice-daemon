#!/usr/bin/env python3
"""실행 중 전달 시험 (2026-11-30 · daemon/live_turns.py) — 넣은 메시지를 잃지 않는지, 읽힌 것만 이 턴의 답에 묶이는지,
못 읽힌 것은 평소 대기열로 돌아가는지, 줄 서 있던 릴레이가 사람 메시지에 같이 타는지,
릴레이만 왔을 때 자동 턴에는 넣고 사람이 기다리는 턴에는 넣지 않는지(④, 2026-12-01).

실행: python3 scripts/test_live_turns.py   (네트워크 · CLI 없음, 2초 안팎)
실제 CLI 와의 약속(메시지마다 uuid 가 되돌아온다 · 중단 뒤에도 줄 선 메시지는 이어 돈다 · 입력을 닫아도 줄 선 메시지는 돈다)은
계획서 peter-voice docs/plans/2026-11-30-mid-turn-messages.md 의 실험 기록에 있다 — 여기는 데몬 쪽 장부만 본다.
"""
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from daemon import live_turns  # noqa: E402
from daemon.dispatch import TurnDispatcher  # noqa: E402

FAILS = []


def check(label, cond):
    print(("  ok   " if cond else "  FAIL ") + label)
    if not cond:
        FAILS.append(label)


class FakeProc:
    """stdin 이 파이프인 가짜 프로세스 — 쓴 줄을 읽어 볼 수 있다."""
    def __init__(self):
        r, w = os.pipe()
        self._r = os.fdopen(r, "rb")
        self.stdin = os.fdopen(w, "wb")
        self.pid = 0
        self._alive = True

    def poll(self):
        return None if self._alive else 0

    def lines(self, n, timeout=2.0):
        """쓰인 줄 n 개를 읽는다(쓰기 스레드가 쓸 때까지 기다린다)."""
        out = []
        os.set_blocking(self._r.fileno(), False)
        end, buf = time.time() + timeout, b""
        while len(out) < n and time.time() < end:
            try:
                chunk = self._r.read(65536)
            except BlockingIOError:
                chunk = None
            if chunk:
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    out.append(json.loads(line))
            else:
                time.sleep(0.01)
        return out

    def eof(self, timeout=2.0):
        """입력이 닫혔는가(쓰기 쪽이 닫히면 읽기가 b'' 를 준다)."""
        os.set_blocking(self._r.fileno(), False)
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self._r.read(65536) == b"":
                    return True
            except BlockingIOError:
                pass
            time.sleep(0.01)
        return False


# ── ① LiveTurn 장부 ────────────────────────────────────────────────
print("[LiveTurn — 넣기 · 읽음 · 끝내기]")
p = FakeProc()
lt = live_turns.LiveTurn("t", p)
first = lt.first("첫 메시지")
u1 = lt.inject("둘째", [{"id": 11, "text": "둘째"}])
u2 = lt.inject("셋째", [{"id": 12, "text": "셋째"}, {"id": 13, "text": "[relay from:x]\n같이 탄 릴레이"}])
got = p.lines(3)
check("줄 3개가 넣은 순서대로 쓰였다", [g["uuid"] for g in got] == [first, u1, u2])
check("사용자 메시지 모양", got[1] == {"type": "user", "uuid": u1, "message": {"role": "user", "content": "둘째"}})
check("첫 메시지의 되돌림은 장부에 없다(None)", lt.mark_read(first) is None)
check("안 읽힌 것이 있으면 턴이 끝나도 입력을 닫지 않는다", lt.try_finish() is False and lt.accepting)
e1 = lt.mark_read(u1)
check("읽음 — 처음 한 번만 항목을 돌려준다", e1 is not None and lt.mark_read(u1) is None)
check("한 통이 소비한 id 들", live_turns.entry_ids(lt.injected()[1]) == [12, 13])
check("아직 하나 안 읽힘", [live_turns.entry_ids(e) for e in lt.unread()] == [[12, 13]])
rid = lt.interrupt()
check("중단 제어 요청이 쓰였다", p.lines(1) == [{"type": "control_request", "request_id": rid, "request": {"subtype": "interrupt"}}])
lt.mark_read(u2)
check("다 읽혔으면 턴 끝에 입력을 닫는다", lt.try_finish() is True and p.eof())
check("닫힌 뒤에는 넣기 · 중단 모두 거절", lt.inject("늦은 글", [{"id": 14}]) is None and lt.interrupt() is None and not lt.accepting)
check("닫힌 뒤 abort — 안 읽힌 것 없음", lt.abort() == [])

print("\n[LiveTurn — 비정상 종료 · 종료 드레인]")
p = FakeProc()
lt = live_turns.LiveTurn("t", p)
lt.first("첫 메시지")
lt.inject("읽힐 글", [{"id": 21}])
u = lt.inject("못 읽힐 글", [{"id": 22}])
lt.mark_read(lt.injected()[0]["uuid"])
left = lt.abort()
check("abort 는 안 읽힌 것만 돌려주고 입력을 닫는다", [live_turns.entry_ids(e) for e in left] == [[22]] and p.eof())
check("abort 는 여러 번 불러도 같다", [live_turns.entry_ids(e) for e in lt.abort()] == [[22]])
check("닫은 뒤에 CLI 가 읽었다고 하면 읽음으로 바뀐다", lt.mark_read(u) is not None and lt.abort() == [])
p = FakeProc()
lt = live_turns.LiveTurn("t", p)
lt.first("첫 메시지")
lt.stop_accepting()
check("종료 드레인 — 더 받지 않지만 중단은 보낼 수 있다", lt.inject("x", [{"id": 31}]) is None and lt.interrupt() is not None)
p = FakeProc()
lt = live_turns.LiveTurn("t", p)
p._r.close()   # 프로세스가 먼저 죽었다(읽는 쪽이 없다)
lt.first("첫 메시지")
u = lt.inject("넣었지만 못 간 글", [{"id": 41}])
time.sleep(0.2)
check("쓰기가 실패하면 더 받지 않는다", not lt.accepting and lt.inject("y", [{"id": 42}]) is None)
check("쓰기 실패 전에 받은 글은 안 읽힌 것으로 돌아온다", [live_turns.entry_ids(e) for e in lt.abort()] == [[41]])

print("\n[LiveTurn — 유저가 지운 「대기 중」 메시지 거두기 (2026-12-21)]")
p = FakeProc()
lt = live_turns.LiveTurn("t", p)
lt.first("첫 메시지")
ua = lt.inject("지울 글", [{"id": 61, "text": "지울 글"}, {"id": 62, "text": "[relay from:x]\n같이 탄 릴레이"}])
ub = lt.inject("남길 글", [{"id": 63, "text": "남길 글"}])
uc = lt.inject("자동만", [{"id": 64, "text": "[relay from:y]\n자동"}], auto_only=True)
p.lines(4)
check("삭제를 물을 대상은 안 읽힌 통의 사람 메시지뿐이다(같이 탄 릴레이 · 자동만 넣은 통은 아니다)",
      lt.waiting_human_ids() == [61, 63] and live_turns.human_ids(lt.injected()[2]) == [])
check("대상이 아닌 id(릴레이 · 모르는 것)로는 요청을 보내지 않는다", lt.cancel([62, 64, 999]) == [] and lt.cancel([]) == [])
rids = lt.cancel([61])
check("거두기 제어 요청이 그 통의 uuid 로 쓰였다", len(rids) == 1 and p.lines(1) == [
    {"type": "control_request", "request_id": rids[0], "request": {"subtype": "cancel_async_message", "message_uuid": ua}}])
check("답을 기다리는 동안 같은 통에 또 보내지 않는다", lt.cancel([61]) == [])
gone = lt.cancel_result(rids[0], True)
check("거뒀으면 그 통을 돌려주고 장부에서 뺀다", gone is not None and live_turns.human_ids(gone) == [61]
      and [live_turns.entry_ids(e) for e in lt.unread()] == [[63], [64]] and [live_turns.entry_ids(e) for e in lt.injected()] == [[63], [64]])
check("거둔 통은 따로 남는다(같이 탔던 릴레이를 되돌릴 근거)", [live_turns.entry_ids(e) for e in lt.cancelled()] == [[61, 62]]
      and lt.cancelled()[0].get("cancelled") is True)
check("같은 답이 또 와도 아무 일 없다 · 모르는 요청 id 도", lt.cancel_result(rids[0], True) is None and lt.cancel_result("pv-cancel-99", True) is None)
check("거둔 글은 늦게 읽음이 와도 장부에 없다", lt.mark_read(ua) is None)
check("사람 글이 하나 남아 있으면 답을 기다리는 사람이 있다", lt.human_injected is True)
r2 = lt.cancel([63])
p.lines(1)
check("못 거뒀으면(false) 통은 그대로 — 안 읽힌 채 남는다", lt.cancel_result(r2[0], False) is None and lt.waiting_human_ids() == [63])
check("못 거둔 통에 곧바로 다시 보내지 않는다(간격)", lt.cancel([63]) == [])
lt._entries[ub]["cancel_at"] = 0.0
r3 = lt.cancel([63])
check("간격이 지나면 다시 보낸다", len(r3) == 1 and r3 != r2)
p.lines(1)
lt.mark_read(ub)
check("답보다 읽음이 먼저 오면 true 가 와도 거둔 것으로 치지 않는다", lt.cancel_result(r3[0], True) is None and lt.cancelled()[0]["uuid"] == ua)
check("읽힌 통에는 요청을 보내지 않는다", lt.cancel([63]) == [] and lt.waiting_human_ids() == [])
p = FakeProc()
lt = live_turns.LiveTurn("t", p)
lt.first("첫 메시지")
ud = lt.inject("세 번 실패할 글", [{"id": 71}])
p.lines(2)
for _ in range(live_turns.CANCEL_MAX_TRIES):
    _r = lt.cancel([71])
    lt.cancel_result(_r[0], False)
    lt._entries[ud]["cancel_at"] = 0.0
check("상한만큼 실패하면 더 보내지 않는다", lt.cancel([71]) == [] and lt.waiting_human_ids() == [71])
p = FakeProc()
lt = live_turns.LiveTurn("t", p)
lt.first("첫 메시지")
ue = lt.inject("유일한 사람 글", [{"id": 81}])
p.lines(2)
check("안 읽힌 글이 있으면 턴이 끝나도 입력을 열어 둔다", lt.try_finish() is False)
lt.cancel_result(lt.cancel([81])[0], True)
check("지운 글이 유일한 사람 글이었으면 기다리는 사람이 없고, 더 읽을 것이 없어 입력을 닫을 수 있다",
      lt.human_injected is False and lt.try_finish() is True and p.eof())
check("닫힌 창구에서는 거두기를 보내지 않는다", lt.cancel([81]) == [] and lt.waiting_human_ids() == [])
check("abort 는 지운 글을 안 읽힌 것으로 돌려주지 않는다", lt.abort() == [])
_was_off = live_turns._cancel_off["off"]
_lg = _Log() if "_Log" in globals() else None
check("거두기는 기본으로 된다고 본다", live_turns.cancel_supported() is True)
live_turns.mark_cancel_unsupported(None)
check("CLI 가 모른다고 답하면 그 뒤로는 안 된다고 본다", live_turns.cancel_supported() is False)
live_turns._cancel_off["off"] = _was_off
_sent = []
_real_q = live_turns._state_q


class _CaptureQ:
    def put(self, item):
        _sent.append(item)


live_turns._state_q = _CaptureQ()
_st, live_turns._state_thread = live_turns._state_thread, type("T", (), {"is_alive": lambda self: True})()
live_turns.post_state([91], "queued", "P", cancellable=True)
live_turns.post_state([92], "cancelled", "P")
live_turns.post_state(["x", None], "read", "P")
live_turns._state_q, live_turns._state_thread = _real_q, _st
check("상태 보고 — 대기 중에는 「거둘 수 있다」가 같이 가고, 지운 것은 cancelled 로 간다",
      _sent == [([91], "queued", "P", True), ([92], "cancelled", "P", False)])

print("\n[유저가 지운 글 — 러너가 부르는 두 함수(withdraw · on_control_response)]")
import daemon.queue as _dq
_real_post, _real_deq = live_turns.post_state, _dq.dequeue_message
_w_states, _w_disk = [], []
live_turns.post_state = lambda ids, state, project, cancellable=False: _w_states.append((list(ids), state, project))
_dq.dequeue_message = lambda i: _w_disk.append(i)
_was_off = live_turns._cancel_off["off"]


def _cr(rid, subtype="success", cancelled=None, code=None):
    r = {"subtype": subtype, "request_id": rid}
    if cancelled is not None:
        r["response"] = {"cancelled": cancelled}
    if code:
        r["error_code"] = code
    return {"type": "control_response", "response": r}


p = FakeProc()
lt = live_turns.LiveTurn("t", p)
lt.first("첫 메시지")
lt.inject("지울 글", [{"id": 101}, {"id": 102, "type": "relay"}])
lt.inject("남길 글", [{"id": 103}])
p.lines(3)
_rid = live_turns.withdraw(lt, [101], "P", None)
check("withdraw — 지운 글의 통에만 거두기를 보낸다", len(_rid) == 1 and p.lines(1)[0]["request"]["subtype"] == "cancel_async_message")
check("남의 요청(중단 등)의 답은 건드리지 않는다",
      live_turns.on_control_response(lt, _cr("pv-interrupt-1"), "P", None) is None and _w_states == [] and _w_disk == [])
_g = live_turns.on_control_response(lt, _cr(_rid[0], cancelled=True), "P", None)
check("거뒀다는 답 — 통을 돌려주고, 디스크 기록은 사람 글만 빼고, 서버에 cancelled 로 알린다",
      _g is not None and live_turns.entry_ids(_g) == [101, 102] and _w_disk == [101] and _w_states == [([101], "cancelled", "P")])
check("같은 답이 또 와도 두 번 지우지 않는다",
      live_turns.on_control_response(lt, _cr(_rid[0], cancelled=True), "P", None) is None and len(_w_states) == 1)
_rid2 = live_turns.withdraw(lt, [103], "P", None)
p.lines(1)
check("못 거뒀다는 답(false) — 아무것도 지우지 않고 통은 안 읽힌 채 남는다",
      live_turns.on_control_response(lt, _cr(_rid2[0], cancelled=False), "P", None) is None
      and len(_w_states) == 1 and _w_disk == [101] and lt.waiting_human_ids() == [103])
lt._entries[lt._order[-1]]["cancel_at"] = 0.0
_rid3 = live_turns.withdraw(lt, [103], "P", None)
p.lines(1)
_w_states.clear()
live_turns.register("t", lt)
check("CLI 가 그 요청을 모른다고 답하면 — 지우지 않고, 거두기를 끄고, 대기 중인 글의 삭제 표시를 내린다(kept)",
      live_turns.on_control_response(lt, _cr(_rid3[0], subtype="error", code="unsupported_request"), "P", None) is None
      and live_turns.cancel_supported() is False and _w_states == [([103], "kept", "t")] and lt.waiting_human_ids() == [103])
live_turns.unregister("t", lt)


class _Boom:
    def cancel(self, ids):
        raise RuntimeError("stdin closed")


check("withdraw 는 실패해도 예외를 올리지 않는다(멈춤 감시가 같이 죽지 않게)", live_turns.withdraw(_Boom(), [1], "P", None) == [])
live_turns.post_state, _dq.dequeue_message = _real_post, _real_deq
live_turns._cancel_off["off"] = _was_off

print("\n[본문 · 창구 등록]")
t = live_turns.mid_turn_text("하던 거 말고 B 로 해", "[relay from:x]\n참고")
check("머리말 + 유저 글 + 같이 온 자동 메시지", t.startswith(live_turns.MID_TURN_HEADER) and "하던 거 말고 B 로 해" in t
      and t.index(live_turns.RIDER_HEADER) > t.index("하던 거 말고 B 로 해") and t.endswith("[relay from:x]\n참고"))
check("같이 온 것이 없으면 구분선도 없다", live_turns.RIDER_HEADER not in live_turns.mid_turn_text("글"))

print("\n[채팅에 바로 보내는 글 — cat <<'PV_SAY']")


def _bash(cmd):
    return {"type": "tool_use", "name": "Bash", "input": {"command": cmd}}


check("머리말이 보내는 방법을 알려 준다", "cat <<'PV_SAY'" in live_turns.MID_TURN_HEADER)
check("적은 글이 text 블록이 되고 도구 블록은 사라진다",
      live_turns.expand_say([_bash("cat <<'PV_SAY'\n비밀번호: a$b`c`\n\n둘째 줄\nPV_SAY")])
      == ([{"type": "text", "text": "비밀번호: a$b`c`\n\n둘째 줄"}], len("비밀번호: a$b`c`\n\n둘째 줄")))
_b, _n = live_turns.expand_say([_bash('cat <<"PV_SAY"\n답\nPV_SAY\npython3 calc.py')])
check("뒤에 붙은 다른 명령은 도구 블록으로 남는다",
      _b[0] == {"type": "text", "text": "답"} and _b[1]["input"]["command"] == "python3 calc.py" and _n == 1)
for _name, _cmd in (("평범한 명령", "ls -la"), ("이름만 나오는 명령", "grep -n PV_SAY live_turns.py"),
                    ("파일로 쓰는 명령", "cat <<'PV_SAY' > out.md\n글\nPV_SAY"), ("빈 글", "cat <<'PV_SAY'\nPV_SAY"),
                    ("닫히지 않은 글", "cat <<'PV_SAY'\n글")):
    check(f"{_name}은 그대로 둔다", live_turns.expand_say([_bash(_cmd)]) == ([_bash(_cmd)], 0))
_other = [{"type": "text", "text": "글"}, {"type": "tool_use", "name": "Read", "input": {"file_path": "PV_SAY"}}, {"type": "tool_use", "name": "Bash", "input": None}]
check("다른 블록은 건드리지 않는다", live_turns.expand_say(_other) == (_other, 0))


def _reset_cli():
    live_turns._cli.update(at=0.0, ok=False, ver=None, busy=False, known=False, warned=False)


class _Log:
    def __init__(self):
        self.lines = []

    def info(self, m):
        self.lines.append(("info", m))

    def warning(self, m):
        self.lines.append(("warning", m))


# 기본 켜짐(2026-12-06) — 설정이 없으면 CLI 판을 보고 켠다. 시험은 실제 claude 를 띄우지 않는다(_probe 를 갈아 끼운다).
_real_probe = live_turns._probe
check("판 읽기: 2.1.337 (Claude Code) · 못 읽으면 None",
      live_turns.parse_cli_version("2.1.337 (Claude Code)\n") == (2, 1, 337) and live_turns.parse_cli_version("") is None
      and live_turns.parse_cli_version(None) is None and live_turns.parse_cli_version("claude 3.0.12-beta") == (3, 0, 12))
_reset_cli()
live_turns._probe = lambda: (2, 1, 337)
check("설정이 없고 CLI 가 확인한 판 이상이면 켜진다", live_turns.cli_ready(wait=True) and live_turns.enabled({}))
check("윈도우는 뺀다 · false 는 끈다", not live_turns.enabled({}, True) and not live_turns.enabled({"stream_input": True}, True)
      and not live_turns.enabled({"stream_input": False}))
_reset_cli()
live_turns._probe = lambda: live_turns.MIN_CLI_VERSION
check("딱 최소 판이면 켜진다", live_turns.cli_ready(wait=True) and live_turns.enabled({}))
_reset_cli()
live_turns._probe = lambda: (2, 1, 331)
check("CLI 가 낡으면 설정이 없을 때 꺼진다(예전처럼 다음 턴)", not live_turns.cli_ready(wait=True) and not live_turns.enabled({}))
check("true 로 적은 설치는 판과 상관없이 켠다(현행 유지)", live_turns.enabled({"stream_input": True}))
_reset_cli()
live_turns._probe = lambda: None
check("판을 못 알아내면 꺼진 채로 두고 1분 뒤 다시 본다",
      not live_turns.cli_ready(wait=True) and not live_turns.enabled({})
      and 0 < live_turns.CLI_TTL_KNOWN - (time.time() - live_turns._cli["at"]) <= live_turns.CLI_TTL_UNKNOWN + 1)
_reset_cli()
live_turns._probe = lambda: (2, 1, 337)
live_turns.cli_ready(wait=True)
live_turns._cli["at"] = 0.0
live_turns._probe = lambda: None
check("알던 값이 있으면 한 번 못 알아냈다고 끄지 않는다", live_turns.cli_ready(wait=True) and live_turns.enabled({}))
live_turns._cli["at"] = 0.0


def _boom():
    raise RuntimeError("probe blew up")


live_turns._probe = _boom
check("확인이 예외로 끝나도 값을 지키고 다음 확인을 막지 않는다",
      live_turns.cli_ready(wait=True) and live_turns._cli["busy"] is False)
_reset_cli()


def _slow():
    time.sleep(0.3)
    return (2, 1, 337)


live_turns._probe = _slow
_t0 = time.time()
_first = live_turns.cli_ready()
_took = time.time() - _t0
_second_while_busy = live_turns.cli_ready()
time.sleep(0.6)
check("부르는 쪽을 막지 않는다 — 처음엔 꺼짐으로 답하고 뒤에서 확인해 켠다",
      _first is False and _took < 0.1 and _second_while_busy is False and live_turns.cli_ready() is True)
_reset_cli()
live_turns._probe = lambda: None
_lg = _Log()
live_turns.cli_ready(log=_lg, wait=True)
live_turns._cli["at"] = 0.0
live_turns.cli_ready(log=_lg, wait=True)
check("판을 한 번도 못 알아낸 맥은 경고를 한 번만 남긴다(조용히 꺼져 있지 않게)",
      [k for k, _ in _lg.lines] == ["warning"] and "could not read" in _lg.lines[0][1])
live_turns._cli["at"] = 0.0
live_turns._probe = lambda: (2, 1, 337)
live_turns.cli_ready(log=_lg, wait=True)
live_turns._cli["at"] = 0.0
live_turns.cli_ready(log=_lg, wait=True)
check("켜지면 한 줄 남기고 같은 상태로는 다시 안 남긴다",
      [k for k, _ in _lg.lines] == ["warning", "info"] and "on by default" in _lg.lines[1][1])
_reset_cli()
_real_thread = live_turns.threading.Thread


class _NoThread:
    def __init__(self, *a, **k):
        pass

    def start(self):
        raise RuntimeError("can't start new thread")


live_turns.threading.Thread = _NoThread
_r1 = live_turns.cli_ready()
live_turns.threading.Thread = _real_thread
check("확인 스레드를 못 띄워도 예외가 새지 않고 다음 호출이 다시 시도한다",
      _r1 is False and live_turns._cli["busy"] is False)
_reset_cli()
live_turns._probe = lambda: None    # 뒤 시험이 실제 claude 를 띄우지 않게
check("설정도 없고 판도 모르면 안 쓴다", not live_turns.enabled({}))
a, b = live_turns.LiveTurn("reg", FakeProc()), live_turns.LiveTurn("reg", FakeProc())
live_turns.register("reg", a)
live_turns.register("reg", b)
live_turns.unregister("reg", a)   # 옛 창구가 늦게 정리돼도 새 창구를 지우지 않는다
check("등록 해제는 자기 것만", live_turns.get("reg") is b and live_turns.accepting("reg"))
live_turns.unregister("reg", b)
check("없으면 못 받는다", live_turns.get("reg") is None and not live_turns.accepting("reg"))

print("\n[PipeLines — 한 번에 온 여러 줄을 놓치지 않는다]")
r, wfd = os.pipe()
rs = os.fdopen(r, "rb")
pl = live_turns.PipeLines(rs)
os.write(wfd, b'{"a":1}\n{"type":"result"}\n{"par')
check("첫 줄", pl.readline(1) == b'{"a":1}\n')
check("같은 덩어리로 온 둘째 줄도 기다림 없이 나온다 (select+readline 이 놓치던 줄)", pl.readline(0) == b'{"type":"result"}\n')
check("덜 온 줄은 시간 안에 None", pl.readline(0.05) is None)
os.write(wfd, b'tial":2}\n')
check("나머지가 오면 한 줄로 이어 붙는다", pl.readline(1) == b'{"partial":2}\n')
os.write(wfd, b"tail-without-newline")
os.close(wfd)
check("끝나면 남은 것을 주고 그다음은 빈 값", pl.readline(1) == b"tail-without-newline" and pl.readline(1) == b"")

# ── ② 대기열 조회 ──────────────────────────────────────────────────
print("\n[대기열 — 줄 선 사람 메시지 · 같이 태울 자동 메시지]")
d = TurnDispatcher(4, 1, run_turn=lambda m: None, submit=lambda f, *a: None)   # start() 안 함 — 대기열만 본다
relay1 = {"id": 51, "project": "P", "text": "[relay from:a]\n하나"}
relay2 = {"id": 52, "project": "P", "text": "[relay from:b]\n둘"}
hb = {"id": 53, "project": "P", "text": "[heartbeat] 점검"}
other = {"id": 54, "project": "Q", "text": "[relay from:a]\n다른 담당"}
with_file = {"id": 55, "project": "P", "text": "[relay from:c]\n첨부", "files": [{"name": "a.pdf"}]}
for m in (relay1, hb, other, relay2, with_file):
    d.enqueue(m)
check("사람 메시지가 없으면 False", d.waiting_human("P") is False)
d.enqueue({"id": 56, "project": "Q", "text": "사람 글"})
check("다른 담당의 사람 메시지는 안 본다", d.waiting_human("P") is False and d.waiting_human("Q") is True)
took = d.take_waiting_auto("P")
check("묶을 수 있는 릴레이만 도착순으로 꺼낸다", [m["id"] for m in took] == [51, 52])
check("하트비트 · 첨부 릴레이 · 다른 담당 것은 줄에 남는다", sorted(it.msg["id"] for it in d._pending) == [53, 54, 55, 56])
check("더 꺼낼 것이 없으면 빈 목록", d.take_waiting_auto("P") == [])
d2 = TurnDispatcher(4, 1, run_turn=lambda m: None, submit=lambda f, *a: None)
d2.enqueue({"id": 57, "project": "P", "text": "나중에 온 사람 글"})
d2.enqueue({"id": 58, "project": "P", "text": "되돌려 놓는 글 1"}, front=True)
d2.enqueue({"id": 59, "project": "P", "text": "되돌려 놓는 글 2"}, front=True)
check("되돌려 놓는 메시지는 그 사이에 온 것보다 앞에, 자기들끼리는 넣은 순서",
      [it.msg["id"] for it in sorted(d2._pending, key=lambda x: x.seq)] == [58, 59, 57])
with d2._cv:
    check("다음에 돌 턴도 되돌려 놓은 것부터", d2._pick().msg["id"] == 58)

# ── ③ 워커 — 넣기와 턴 뒤 정리 ─────────────────────────────────────
print("\n[워커 — 실행 중인 턴에 넣기]")
import daemon.worker as worker  # noqa: E402
import daemon.supabase as dsupa  # noqa: E402
import daemon.team as dteam  # noqa: E402

calls, marked, disk = [], [], []
worker.api_request = lambda api_key, method, path, body=None, timeout=30: calls.append((method, path, body)) or {"success": True}
worker.enqueue_message = lambda m: disk.append(("in", m.get("id")))
worker.dequeue_message = lambda i: disk.append(("out", i))
worker.mark_message_processed = lambda i: marked.append(i)
worker.decrypt_message = lambda m: m
worker.resolve_user_id = lambda: None
worker.rewrite_for_voice = lambda s: s
worker.resolve_files = lambda files, strict=False: ([], [])
dsupa._fetch_project_settings = lambda p: {}
dteam.is_team_project = lambda p: False
states = []
cancellable_flags = []   # 「대기 중」을 적을 때 「거둘 수 있다」를 같이 보냈는가
asked_cancel = []        # 서버에 「유저가 지웠는가」를 물은 id 들
deleted_by_user: set = set()


def _post_state(ids, state, project, cancellable=False):
    states.append((list(ids), state, project))
    if state == "queued":
        cancellable_flags.append(bool(cancellable))


def _cancel_requests(ids):
    asked_cancel.append(list(ids))
    return [i for i in ids if i in deleted_by_user]


live_turns.post_state = _post_state
live_turns.cancel_requests = _cancel_requests
worker.config["stream_input"] = True

w = object.__new__(worker.Worker)   # 스레드를 만들지 않고 메서드만 쓴다
w.api_key = "k"
w.bot_name = "test"
w.heartbeat = lambda **kw: None
w._dispatcher = TurnDispatcher(4, 1, run_turn=lambda m: None, submit=lambda f, *a: None)
import threading  # noqa: E402
w._spawned_ids, w._spawned_lock = set(), threading.Lock()
w._lane_pending, w._lane_lock = {}, threading.Lock()

human = {"id": 61, "project": "P", "text": "그거 말고 표로 정리해 줘"}
check("도는 턴이 없으면 창구 후보가 아니다", w._inject_candidate(human) is False and w._inject(dict(human)) is False)
p = FakeProc()
lt = live_turns.LiveTurn("P", p)
lt.first("첫 메시지")
live_turns.register("P", lt)
check("도는 턴이 있으면 사람 메시지는 후보", w._inject_candidate(human) is True)
check("자동 메시지 · 다른 담당은 후보가 아니다",
      not w._inject_candidate({"id": 62, "project": "P", "text": "[relay from:a]\n글"}) and not w._inject_candidate({"id": 63, "project": "Q", "text": "글"}))
check("명령(/reset)은 넣지 않고 평소 경로로", w._inject({"id": 64, "project": "P", "text": "/reset"}) is False)
w._dispatcher.enqueue({"id": 65, "project": "P", "text": "먼저 줄 선 사람 글"})
check("줄 선 사람 메시지가 있으면 그 뒤에 선다(순서 보존)", w._inject(dict(human)) is False)
w._dispatcher._pending.clear()
w._dispatcher.enqueue({"id": 66, "project": "P", "text": "[relay from:a]\n릴레이 하나"})
w._dispatcher.enqueue({"id": 67, "project": "P", "text": "[heartbeat] 점검"})
marked.clear(); disk.clear(); states.clear()
check("넣었다", w._inject(dict(human)) is True)
time.sleep(0.2)   # 서버 표시는 별도 스레드
line = p.lines(2)[1]["message"]["content"]
check("머리말 · 유저 글 · 같이 온 릴레이가 한 통으로 갔다",
      line.startswith(live_turns.MID_TURN_HEADER) and "그거 말고 표로 정리해 줘" in line and "릴레이 하나" in line and "점검" not in line)
check("릴레이는 대기열에서 빠지고 하트비트는 남았다", [it.msg["id"] for it in w._dispatcher._pending] == [67])
check("사람 글과 같이 탄 릴레이 모두 처리완료 · 디스크 큐", marked == [61, 66] and disk == [("in", 61), ("in", 66)])
check("웹 표시는 사람 글만 「대기 중」", states == [([61], "queued", "P")])
check("「대기 중」에는 「거둘 수 있다」가 같이 간다(삭제 버튼의 근거)", cancellable_flags == [True])
check("같은 메시지가 다시 폴에 잡혀도 두 번 넣지 않는다", w._inject(dict(human)) is False)
lt.stop_accepting()
check("더 못 받는 턴이면 넣지 않고, 꺼냈던 릴레이는 대기열로 되돌린다",
      w._inject({"id": 68, "project": "P", "text": "늦은 글"}) is False and 68 not in marked)
live_turns.unregister("P", lt)
# 넣으려는 순간 턴이 닫힌 경우 — 꺼냈던 릴레이는 앞줄로 돌아가고 디스크 기록은 거둔다
class ClosingTurn:
    accepting = True
    def inject(self, *a, **k):
        return None
live_turns.register("P", ClosingTurn())
w._dispatcher._pending.clear()
w._dispatcher.enqueue({"id": 69, "project": "P", "text": "[relay from:a]\n태우려던 릴레이"})
marked.clear(); disk.clear(); states.clear()
check("넣기 직전에 닫히면 False", w._inject({"id": 68, "project": "P", "text": "늦은 글"}) is False)
check("릴레이는 대기열로 돌아오고 디스크 기록은 남지 않는다",
      [it.msg["id"] for it in w._dispatcher._pending] == [69] and [x for x in disk if x[0] == "in"] == [("in", 68), ("in", 69)]
      and ("out", 68) in disk and ("out", 69) in disk and marked == [] and states == [])
live_turns.unregister("P", live_turns.get("P"))

print("\n[워커 — 턴 뒤: 읽힌 것은 이 답에, 못 읽힌 것은 자기 턴으로]")
read_entry = {"uuid": "a", "text": "…", "msgs": [{"id": 71, "project": "P", "text": "읽힌 글"}, {"id": 72, "project": "P", "text": "[relay from:a]\n같이 탄 것"}], "read": True}
unread_entry = {"uuid": "b", "text": "…", "msgs": [{"id": 73, "project": "P", "text": "못 읽힌 글"}], "read": False}


def fake_run_claude(prompt, project, segments_out=None, live_out=None, **kw):
    if live_out is not None and "첫 지시" in prompt:
        live_out[:] = [read_entry, unread_entry]
    return ("답", None, [], False)


worker.run_claude = fake_run_claude
w._dispatcher._pending.clear()
calls.clear(); disk.clear(); states.clear()
for i in (70, 71, 72, 73):
    worker.processed_ids.discard(i)
worker.processed_ids.update([71, 72, 73])   # 넣을 때 이미 처리완료로 적혔다
first_msg = {"id": 70, "project": "P", "text": "첫 지시"}
w.process_message(first_msg)
replies = [b for (m, path, b) in calls if path == "/api/bot/reply" and b.get("is_final") and b.get("text")]
check("답의 reply_to = 첫 메시지 + 읽힌 것(같이 탄 릴레이 포함)", replies and replies[0]["reply_to"] == [70, 71, 72])
check("읽힌 것은 디스크 큐에서 빠지고, 못 읽힌 것은 남는다(유일한 복구 기록)", ("out", 71) in disk and ("out", 72) in disk and ("out", 73) not in disk)
pend = [it.msg for it in w._dispatcher._pending]
check("못 읽힌 것은 대기열로 — 사람 메시지라 앞줄", [m["id"] for m in pend] == [73] and pend[0].get("_live_requeue") is True)
check("턴이 쥔 id 목록에 넣은 것 전부", first_msg.get("_live_ids") == [71, 72, 73])
calls.clear(); states.clear()
w.process_message(pend[0])
replies = [b for (m, path, b) in calls if path == "/api/bot/reply" and b.get("is_final") and b.get("text")]
check("돌려보낸 메시지는 처리완료 표시가 있어도 자기 턴으로 돈다", replies and replies[0]["reply_to"] == [73])
check("그 턴이 시작되면 웹의 「대기 중」을 내린다", states == [([73], "read", "P")])
check("자기 턴으로 돌기 전에 「그 사이 유저가 지웠는가」를 묻는다", asked_cancel[-1:] == [[73]])

# 유저가 「대기 중」일 때 지웠는데 CLI 에서 거두기 전에 턴이 끝난 글 — 자기 턴으로 돌리지 않고 서버에서 지운다 (2026-12-21)
deleted_by_user.add(74)
worker.processed_ids.add(74)
calls.clear(); states.clear(); disk.clear()
w.process_message({"id": 74, "project": "P", "text": "지운 글", "_live_requeue": True})
check("지운 글은 돌지 않는다(답 없음) · 디스크 기록을 빼고 서버에 cancelled 로 알린다",
      not [1 for (m, path, b) in calls if path == "/api/bot/reply"] and ("out", 74) in disk and states == [([74], "cancelled", "P")])
deleted_by_user.clear()

# 재시작으로 디스크 기록에서 되살아난 글(_live_injected) — 서버에는 「대기 중」으로 남아 있다: 표시를 내리고, 지웠으면 돌리지 않는다
for i in (78, 79):
    worker.processed_ids.discard(i)
calls.clear(); states.clear(); disk.clear(); asked_cancel.clear()
w.process_message({"id": 78, "project": "P", "text": "되살아난 글", "_live_injected": True})
check("재시작으로 되살아난 글도 돌기 전에 삭제 여부를 묻고 「대기 중」을 내린다",
      asked_cancel == [[78]] and states == [([78], "read", "P")]
      and [b["reply_to"] for (m, path, b) in calls if path == "/api/bot/reply" and b.get("is_final") and b.get("text")] == [[78]])
deleted_by_user.add(79)
calls.clear(); states.clear(); disk.clear()
w.process_message({"id": 79, "project": "P", "text": "되살아났지만 지운 글", "_live_injected": True})
check("되살아난 글을 유저가 지웠으면 돌리지 않는다",
      not [1 for (m, path, b) in calls if path == "/api/bot/reply"] and ("out", 79) in disk and states == [([79], "cancelled", "P")])
deleted_by_user.clear()
calls.clear(); states.clear(); asked_cancel.clear()
worker.processed_ids.discard(80)
w.process_message({"id": 80, "project": "P", "text": "보통 글"})
check("보통 메시지는 묻지 않는다(조회가 늘지 않는다)", asked_cancel == [] and states == [])

# 유저가 지워 CLI 대기열에서 거둔 통 — 사람 글은 답에 묶이지 않고, 같이 탔던 릴레이는 자기 턴으로 돌아간다
cancelled_entry = {"uuid": "c", "text": "…", "read": False, "cancelled": True,
                   "msgs": [{"id": 76, "project": "P", "text": "지운 글"}, {"id": 77, "project": "P", "text": "[relay from:a]\n같이 탄 것"}]}
worker.run_claude = lambda prompt, project, segments_out=None, live_out=None, **kw: (
    live_out.__setitem__(slice(None), [cancelled_entry]) if live_out is not None else None, ("답", None, [], False))[1]
w._dispatcher._pending.clear()
for i in (75, 76, 77):
    worker.processed_ids.discard(i)
worker.processed_ids.update([76, 77])
calls.clear(); disk.clear(); states.clear()
first_msg = {"id": 75, "project": "P", "text": "다른 지시"}
w.process_message(first_msg)
replies = [b for (m, path, b) in calls if path == "/api/bot/reply" and b.get("is_final") and b.get("text")]
pend = [it.msg for it in w._dispatcher._pending]
check("지운 글은 답의 reply_to 에 없다", replies and replies[0]["reply_to"] == [75])
check("지운 글에 같이 탔던 릴레이만 대기열로 돌아간다(지운 글은 아니다)", [m["id"] for m in pend] == [77] and pend[0].get("_live_requeue") is True)
check("같이 탔던 릴레이의 디스크 기록은 남는다(복구 근거)", ("out", 77) not in disk)
check("턴이 쥔 id 목록에는 지운 글도 든다(재폴 거르개에서 풀린다)", first_msg.get("_live_ids") == [76, 77])
w._dispatcher._pending.clear()
worker.run_claude = fake_run_claude
calls.clear()
w.process_message({"id": 73, "project": "P", "text": "못 읽힌 글"})   # 표시가 없는 재폴 = 좀비
check("표시 없는 재폴은 지금처럼 건너뛴다", not [1 for (m, path, b) in calls if path == "/api/bot/reply" and b.get("text")])

# 하트비트 턴에 사람 메시지가 끼어들면 답의 reply_to 맨 앞은 사람 메시지 (서버의 「조용한 하트비트」 판정이 [0] 을 본다)
hb_read = {"uuid": "c", "text": "…", "msgs": [{"id": 82, "project": "P", "text": "하트비트 중에 온 사람 글"}, {"id": 83, "project": "P", "text": "[relay from:a]\n같이 탄 것"}], "read": True}


def fake_hb_claude(prompt, project, segments_out=None, live_out=None, **kw):
    if live_out is not None:
        live_out[:] = [hb_read]
    return ("할 일 없음", None, [], False)


worker.run_claude = fake_hb_claude
for i in (81, 82, 83):
    worker.processed_ids.discard(i)
calls.clear()
w.process_message({"id": 81, "project": "P", "text": "[heartbeat] 점검"})
replies = [b for (m, path, b) in calls if path == "/api/bot/reply" and b.get("is_final") and b.get("text")]
check("자동 턴에 끼어든 사람 메시지가 reply_to 맨 앞", replies and replies[0]["reply_to"] == [82, 81, 83])

# ── ④ 자동 메시지(릴레이 · 알림)만 실행 중에 넣기 (2026-12-01 · config stream_input_auto) ─────────
print("\n[자동 메시지 넣기 — 종류 판정 · 자리 계산]")
from daemon.dispatch import is_live_auto  # noqa: E402

check("우리 쪽 릴레이 · 자료 수신 알림은 넣을 수 있다",
      is_live_auto({"id": 1, "text": "[relay from:coo]\n글"}) and is_live_auto({"id": 2, "text": "[자료수신 K1]\n메일"}))
check("외부 relay · stall-check · 하트비트 · 매니저는 넣지 않는다",
      not any(is_live_auto({"id": 3, "text": t}) for t in ("[외부 relay @x · ask]\n글", "[stall-check]\n글", "[heartbeat] 점검", "[매니저] 글")))
check("첨부 릴레이 · 묶음 · 사람 글 · 작업대 실무자 글은 넣지 않는다",
      not is_live_auto({"id": 4, "text": "[relay from:a]\n글", "files": [{"name": "a"}]})
      and not is_live_auto({"id": 5, "text": "[자동 메시지 2건 묶음]", "merged_ids": [5, 6]})
      and not is_live_auto({"id": 7, "text": "사람 글"})
      and not is_live_auto({"id": 8, "text": "[relay from:axl branch:766]\n[작업대 대화] 실무자 글"}))

p2 = FakeProc()
lt2 = live_turns.LiveTurn("A", p2)
lt2.first("첫 메시지")
check("사람이 시킨 턴에는 자리가 없다", lt2.auto_room(6, 2700) == 0)
lt2.base_auto = True
check("자동 턴에는 상한만큼 자리가 있다", lt2.auto_room(6, 2700) == 6)
lt2.inject("x", [{"id": 101}, {"id": 102}], auto_only=True)
check("넣은 통 수만큼 줄어든다", lt2.auto_room(6, 2700) == 4 and lt2.auto_injected == 2)
lt2.started = time.time() - 3000
check("오래 돈 턴에는 더 넣지 않는다(창 0 은 제한 없음)", lt2.auto_room(6, 2700) == 0 and lt2.auto_room(6, 0) == 4)
lt2.started = time.time()
lt2.inject("사람 글", [{"id": 103, "text": "사람 글"}])
check("실행 중에 사람 글이 들어온 턴에는 더 넣지 않는다", lt2.auto_room(6, 2700) == 0 and lt2.human_injected is True)
lt2.abort()
check("설정 — 기본 꺼짐 · stream_input 이 꺼져 있으면 꺼짐 · 값이 이상하면 기본값",
      live_turns.auto_enabled({"stream_input": True}) is False
      and live_turns.auto_enabled({"stream_input_auto": True}) is False
      and live_turns.auto_enabled({"stream_input": True, "stream_input_auto": True}) is True
      and live_turns.auto_limits({"stream_input_auto_max": "x", "stream_input_auto_window_min": None,
                                  "claude_hard_timeout_sec": 7200}) == (6, 2700.0)
      and live_turns.auto_limits({"stream_input_auto_max": 3, "stream_input_auto_window_min": 10,
                                  "claude_hard_timeout_sec": 7200}) == (3, 600.0))
check("시간 창은 턴 시간 제한의 절반을 넘지 않는다(기본 제한 15분 → 7.5분, 창 0 이어도)",
      live_turns.auto_limits({}) == (6, 450.0) and live_turns.auto_limits({"stream_input_auto_window_min": 0}) == (6, 450.0)
      and live_turns.auto_limits({"claude_hard_timeout_sec": "x"}) == (6, 450.0))

print("\n[워커 — 줄 선 릴레이를 실행 중인 자동 턴에 넣기]")
for k in ("stream_input_auto", "stream_input_auto_max", "stream_input_auto_window_min"):
    worker.config.pop(k, None)
relay_a = {"id": 111, "project": "A", "text": "[relay from:coo]\n첫 릴레이"}
pa = FakeProc()
la = live_turns.LiveTurn("A", pa)
la.base_auto = True
la.first("[relay from:x]\n이 턴을 시작시킨 릴레이")
live_turns.register("A", la)
check("설정이 꺼져 있으면 후보가 아니다", w._auto_inject_candidate(relay_a) is False)
worker.config["stream_input_auto"] = True
check("켜면 자동 턴이 도는 담당의 릴레이는 후보", w._auto_inject_candidate(relay_a) is True)
check("도는 턴이 없는 담당 · 넣지 않는 종류는 후보가 아니다",
      w._auto_inject_candidate({"id": 112, "project": "Z", "text": "[relay from:coo]\n글"}) is False
      and w._auto_inject_candidate({"id": 113, "project": "A", "text": "[heartbeat] 점검"}) is False
      and w._auto_inject_candidate({"id": 114, "project": "A", "text": "[외부 relay @x · ask]\n글"}) is False)
w._dispatcher._pending.clear()
for i in (111, 115, 116, 117):
    worker.processed_ids.discard(i)
w._dispatcher.enqueue(relay_a)
w._dispatcher.enqueue({"id": 115, "project": "A", "text": "[외부 relay @x · ask]\n밖에서 온 글"})
w._dispatcher.enqueue({"id": 116, "project": "A", "text": "[relay from:coo]\n둘째 릴레이"})
w._dispatcher.enqueue({"id": 117, "project": "A", "text": "[heartbeat] 점검"})
marked.clear(); disk.clear(); states.clear()
check("줄 선 릴레이 2통을 넣었다", w._drain_auto_into_live("A") == 2)
time.sleep(0.2)
line = pa.lines(2)[1]["message"]["content"]
check("자동 메시지 머리말 + 도착순 묶음 한 통으로 갔다",
      line.startswith(live_turns.AUTO_MID_TURN_HEADER) and line.index("첫 릴레이") < line.index("둘째 릴레이")
      and "밖에서 온 글" not in line and "점검" not in line and live_turns.MID_TURN_HEADER not in line)
check("외부 relay · 하트비트는 줄에 남는다", [it.msg["id"] for it in w._dispatcher._pending] == [115, 117])
check("넣은 릴레이는 처리완료 · 디스크 큐, 웹 「대기 중」 표시는 없다",
      marked == [111, 116] and disk == [("in", 111), ("in", 116)] and states == [])
check("장부 — 한 통이 릴레이 2건을 소비, 자동만 넣은 것으로 표시",
      live_turns.entry_ids(la.injected()[0]) == [111, 116] and la.injected()[0]["auto_only"] is True and la.auto_injected == 2)
check("더 꺼낼 것이 없으면 0", w._drain_auto_into_live("A") == 0)

# 상한 — 한 턴에 3통까지로 낮추면 1통만 더 들어가고 나머지는 줄에 남는다
worker.config["stream_input_auto_max"] = 3
for i in (118, 119, 120):
    worker.processed_ids.discard(i)
    w._dispatcher.enqueue({"id": i, "project": "A", "text": f"[relay from:coo]\n릴레이 {i}"})
check("상한까지만 넣는다", w._drain_auto_into_live("A") == 1 and la.auto_injected == 3)
check("넘친 릴레이는 도착순 그대로 줄에 남고, 다시 불러도 넣지 않는다",
      [it.msg["id"] for it in w._dispatcher._pending if it.msg["id"] in (119, 120)] == [119, 120]
      and w._drain_auto_into_live("A") == 0 and w._auto_inject_candidate({"id": 121, "project": "A", "text": "[relay from:coo]\n글"}) is False)
worker.config.pop("stream_input_auto_max")

# 대체 키 — 대기열을 먼저 거치므로 같은 키의 옛 릴레이는 빠지고 새것만 들어간다
w._dispatcher._pending.clear()
for i in (122, 123):
    worker.processed_ids.discard(i)
w._dispatcher.enqueue({"id": 122, "project": "A", "text": "[relay from:coo]\nA 가 맡아", "metadata": {"supersede": "who"}})
w._dispatcher.enqueue({"id": 123, "project": "A", "text": "[relay from:coo]\nA 말고 B", "metadata": {"supersede": "who"}})
n_before = len(pa.lines(10))
check("같은 키의 옛 릴레이는 빼고 새것만 넣는다", w._drain_auto_into_live("A") == 1)
line = pa.lines(n_before + 1)[-1]["message"]["content"]
check("들어간 글은 새 릴레이", "A 말고 B" in line and "A 가 맡아" not in line)

# 좀비(이미 처리한 메시지가 폴에 다시 잡힘)는 넣지 않고 줄에 둔다 · 못 읽혀 되돌아온 것은 넣는다
w._dispatcher._pending.clear()
worker.processed_ids.update([124, 125])
w._dispatcher.enqueue({"id": 124, "project": "A", "text": "[relay from:coo]\n좀비"})
w._dispatcher.enqueue({"id": 125, "project": "A", "text": "[relay from:coo]\n되돌아온 것", "_live_requeue": True})
check("좀비는 줄에 남고 되돌아온 것만 넣는다",
      w._drain_auto_into_live("A") == 1 and [it.msg["id"] for it in w._dispatcher._pending] == [124])

# 사람이 끼어든 턴 · 사람이 시킨 턴에는 넣지 않는다
w._dispatcher._pending.clear()
la.inject("사람 글", [{"id": 126, "project": "A", "text": "사람 글"}])
worker.processed_ids.discard(127)
w._dispatcher.enqueue({"id": 127, "project": "A", "text": "[relay from:coo]\n늦게 온 릴레이"})
check("실행 중에 사람 글이 들어온 턴에는 넣지 않는다(그 답이 늦어진다)",
      w._drain_auto_into_live("A") == 0 and [it.msg["id"] for it in w._dispatcher._pending] == [127])
live_turns.unregister("A", la)
la.abort()
ph = FakeProc()
lh = live_turns.LiveTurn("A", ph)
lh.first("사람이 시킨 일")
live_turns.register("A", lh)
check("사람이 시킨 턴에는 넣지 않는다",
      w._auto_inject_candidate({"id": 127, "project": "A", "text": "[relay from:coo]\n글"}) is False
      and w._drain_auto_into_live("A") == 0 and [it.msg["id"] for it in w._dispatcher._pending] == [127])
live_turns.unregister("A", lh)
lh.abort()

# 넣으려는 순간 턴이 닫힌 경우 — 줄 앞으로 되돌리고 디스크 기록은 거둔다
class ClosingAuto:
    accepting = True
    auto_injected = 0
    def auto_room(self, limit, window):
        return limit
    def inject(self, *a, **k):
        return None
live_turns.register("A", ClosingAuto())
marked.clear(); disk.clear()
check("넣기 직전에 닫히면 0, 릴레이는 줄에 그대로",
      w._drain_auto_into_live("A") == 0 and [it.msg["id"] for it in w._dispatcher._pending] == [127]
      and disk == [("in", 127), ("out", 127)] and marked == [])
live_turns.unregister("A", live_turns.get("A"))
w._dispatcher._pending.clear()

print("\n[워커 — 턴 뒤: 넣은 릴레이의 reply_to 와 턴 종류 전달]")
seen_kw = []
auto_read = {"uuid": "d", "text": "…", "auto_only": True, "read": True,
             "msgs": [{"id": 132, "project": "A", "text": "[relay from:coo]\n넣은 릴레이"}]}


def fake_auto_claude(prompt, project, segments_out=None, live_out=None, **kw):
    seen_kw.append(kw)
    if live_out is not None:
        live_out[:] = [auto_read]
    return ("릴레이를 처리했습니다", None, [], False)


worker.run_claude = fake_auto_claude
for i in (131, 132, 133, 134):
    worker.processed_ids.discard(i)
worker.processed_ids.add(132)
calls.clear()
w.process_message({"id": 131, "project": "A", "text": "[heartbeat] 점검"})
replies = [b for (m, path, b) in calls if path == "/api/bot/reply" and b.get("is_final") and b.get("text")]
check("하트비트 턴에 넣은 릴레이는 reply_to 맨 앞(조용한 하트비트로 접히지 않게)", replies and replies[0]["reply_to"] == [132, 131])
check("자동 메시지로 시작한 턴이라고 러너에 알린다", seen_kw[-1].get("live_base_auto") is True)
calls.clear()
worker.processed_ids.discard(132); worker.processed_ids.add(132)
w.process_message({"id": 133, "project": "A", "text": "[relay from:coo]\n턴을 시작시킨 릴레이"})
replies = [b for (m, path, b) in calls if path == "/api/bot/reply" and b.get("is_final") and b.get("text")]
check("릴레이 턴에 넣은 릴레이는 뒤에 붙는다", replies and replies[0]["reply_to"] == [133, 132])
calls.clear()
auto_read["read"] = False   # 이번에는 못 읽힌 것으로
w.process_message({"id": 134, "project": "A", "text": "사람이 시킨 일"})
check("사람이 시킨 턴은 자동 턴이 아니라고 알린다", seen_kw[-1].get("live_base_auto") is False)
pend = [it.msg for it in w._dispatcher._pending]
check("못 읽힌 릴레이는 대기열로 돌아가 자기 턴으로 돈다", [m["id"] for m in pend] == [132] and pend[0].get("_live_requeue") is True)


# ── ⑤ 코드 리뷰(2026-12-01) 지적 사항 ─────────────────────────────────
print("\n[리뷰 반영 — 턴 시작 글 판정 · 설정]")
from daemon.dispatch import is_live_base, merge_messages as _mm  # noqa: E402

check("우리 쪽 릴레이 · 자료 수신 · 하트비트로 시작한 턴에는 넣는다",
      all(is_live_base({"id": 1, "text": t}) for t in ("[relay from:coo]\n글", "[자료수신 K1]\n메일", "[heartbeat] 점검")))
check("사람 글 · 외부 relay · stall-check · 매니저 · 작업대 실무자 글로 시작한 턴에는 넣지 않는다",
      not any(is_live_base({"id": 2, "text": t}) for t in (
          "사람 글", "[외부 relay @x · ask]\n글", "[stall-check]\n글", "[매니저] 글", "[relay from:axl branch:766]\n[작업대 대화] 실무자 글")))
_b_in = _mm([{"id": 201, "project": "A", "text": "[relay from:coo]\n하나"}, {"id": 202, "project": "A", "text": "[자료수신 K]\n둘"}])
_b_ext = _mm([{"id": 203, "project": "A", "text": "[relay from:coo]\n하나"}, {"id": 204, "project": "A", "text": "[외부 relay @x · ask]\n밖"}])
check("묶음 턴은 모든 칸이 우리 쪽 릴레이 · 자료 수신일 때만", is_live_base(_b_in) is True and is_live_base(_b_ext) is False)
check("자동 메시지 묶기를 끈 설치에서는 꺼진다",
      live_turns.auto_enabled({"stream_input": True, "stream_input_auto": True, "merge_auto_messages": False}) is False)

print("\n[리뷰 반영 — 되돌려 놓을 때 대체 방향]")
sup_log = []
d3 = TurnDispatcher(4, 1, run_turn=lambda m: None, submit=lambda f, *a: None,
                    on_superseded=lambda old, new: sup_log.append((old["id"], new["id"])))
r_old = {"id": 211, "project": "S", "text": "[relay from:coo]\nA 가 맡아", "metadata": {"supersede": "who"}}
r_new = {"id": 212, "project": "S", "text": "[relay from:coo]\nA 말고 B", "metadata": {"supersede": "who"}}
d3.enqueue(r_old)
took = d3.take_waiting_auto("S")           # 넣으려고 꺼냈다
d3.enqueue(r_new)                          # 그 사이에 같은 키의 새 릴레이가 왔다
d3.enqueue(took[0], front=True)            # 못 넣어 되돌린다
check("되돌린 옛 릴레이가 새 릴레이를 지우지 않는다 — 옛 것이 대체된 것으로 닫힌다",
      [it.msg["id"] for it in d3._pending] == [212] and sup_log == [(211, 212)] and d3.stats()["superseded"] == 1)
d3.enqueue({"id": 213, "project": "S", "text": "[relay from:coo]\n키 없는 글"}, front=True)
check("키가 없거나 줄에 같은 키가 없으면 그대로 앞줄에 선다",
      [it.msg["id"] for it in sorted(d3._pending, key=lambda x: x.seq)] == [213, 212] and sup_log == [(211, 212)])
marked.clear(); disk.clear()
w._on_superseded({"id": 214, "_live_requeue": True}, {"id": 215})
w._on_superseded({"id": 216}, {"id": 217})
check("대체로 닫힌 「못 읽혀 되돌아온 것」은 디스크 기록도 거둔다(보통 것은 기록이 없다)",
      marked == [214, 216] and disk == [("out", 214)])

print("\n[리뷰 반영 — 줄 선 사람 · 좀비 · 실패 때 되돌리기]")
for k in ("stream_input_auto_max", "stream_input_auto_window_min"):
    worker.config.pop(k, None)
worker.config["stream_input_auto"] = True
w._dispatcher._pending.clear()
pr = FakeProc()
lr = live_turns.LiveTurn("R", pr)
lr.base_auto = True
lr.first("[relay from:x]\n이 턴을 시작시킨 릴레이")
live_turns.register("R", lr)
for i in range(221, 232):
    worker.processed_ids.discard(i)
w._dispatcher.enqueue({"id": 221, "project": "R", "text": "[relay from:coo]\n릴레이"})
w._dispatcher.enqueue({"id": 222, "project": "R", "text": "줄 선 사람 글"})
check("줄 선 사람 메시지가 있으면 넣지 않는다(그 사람의 턴이 늦어진다)",
      w._drain_auto_into_live("R") == 0 and sorted(it.msg["id"] for it in w._dispatcher._pending) == [221, 222])
w._dispatcher._pending.clear()

worker.config["stream_input_auto_max"] = 1
worker.processed_ids.add(223)
w._dispatcher.enqueue({"id": 223, "project": "R", "text": "[relay from:coo]\n좀비"})
w._dispatcher.enqueue({"id": 224, "project": "R", "text": "[relay from:coo]\n새 릴레이"})
check("좀비는 자리(상한 1)를 차지하지 않고, 뒤에 온 새 릴레이가 들어간다",
      w._drain_auto_into_live("R") == 1 and [it.msg["id"] for it in w._dispatcher._pending] == [223]
      and live_turns.entry_ids(lr.injected()[-1]) == [224])
worker.config.pop("stream_input_auto_max")
w._dispatcher._pending.clear()

# 사람 글에 태울 때도 좀비는 태우지 않는다
worker.processed_ids.add(225)
w._dispatcher.enqueue({"id": 225, "project": "R", "text": "[relay from:coo]\n좀비"})
w._dispatcher.enqueue({"id": 226, "project": "R", "text": "[relay from:coo]\n같이 탈 릴레이"})
check("사람 글에 태울 때도 좀비는 줄에 남는다",
      w._inject({"id": 227, "project": "R", "text": "사람 글"}) is True
      and [it.msg["id"] for it in w._dispatcher._pending] == [225] and live_turns.entry_ids(lr.injected()[-1]) == [227, 226])
live_turns.unregister("R", lr)
lr.abort()
w._dispatcher._pending.clear()

# 넣기 전 단계(디스크 기록)가 터져도 꺼낸 릴레이는 줄로 돌아온다 · 못 읽혀 되돌아온 것의 디스크 기록은 지우지 않는다
class OpenAuto:
    accepting = True
    auto_injected = 0
    def auto_room(self, limit, window):
        return limit
    def inject(self, *a, **k):
        return "uid"
live_turns.register("R", OpenAuto())
w._dispatcher.enqueue({"id": 228, "project": "R", "text": "[relay from:coo]\n보통 릴레이"})
w._dispatcher.enqueue({"id": 229, "project": "R", "text": "[relay from:coo]\n되돌아온 것", "_live_requeue": True})


def boom_enqueue(m):
    disk.append(("in", m.get("id")))
    if m.get("id") == 229:
        raise OSError("disk full")


def boom_dequeue(i):
    if i == 228:
        raise OSError("disk full")
    disk.append(("out", i))


_eq, _dq = worker.enqueue_message, worker.dequeue_message
worker.enqueue_message, worker.dequeue_message = boom_enqueue, boom_dequeue
marked.clear(); disk.clear()
w._drain_auto_safe("R")   # 예외는 삼키고 로그만
check("디스크 기록 · 거두기가 터져도 꺼낸 릴레이는 전부 도착순으로 줄에 돌아온다",
      [it.msg["id"] for it in sorted(w._dispatcher._pending, key=lambda x: x.seq)] == [228, 229] and marked == [])
check("못 읽혀 되돌아온 것(229)의 디스크 기록은 거두지 않는다", ("out", 229) not in disk)
worker.enqueue_message, worker.dequeue_message = _eq, _dq
live_turns.unregister("R", live_turns.get("R"))
w._dispatcher._pending.clear()

print("\n" + ("ALL PASS" if not FAILS else f"FAILED {len(FAILS)}: " + "; ".join(FAILS)))
sys.exit(1 if FAILS else 0)
