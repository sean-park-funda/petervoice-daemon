#!/usr/bin/env python3
"""실행 중 전달 시험 (2026-11-30 · daemon/live_turns.py) — 넣은 메시지를 잃지 않는지, 읽힌 것만 이 턴의 답에 묶이는지,
못 읽힌 것은 평소 대기열로 돌아가는지, 줄 서 있던 릴레이가 사람 메시지에 같이 타는지.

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

print("\n[본문 · 창구 등록]")
t = live_turns.mid_turn_text("하던 거 말고 B 로 해", "[relay from:x]\n참고")
check("머리말 + 유저 글 + 같이 온 자동 메시지", t.startswith(live_turns.MID_TURN_HEADER) and "하던 거 말고 B 로 해" in t
      and t.index(live_turns.RIDER_HEADER) > t.index("하던 거 말고 B 로 해") and t.endswith("[relay from:x]\n참고"))
check("같이 온 것이 없으면 구분선도 없다", live_turns.RIDER_HEADER not in live_turns.mid_turn_text("글"))
check("config 가 꺼져 있으면 안 쓴다 · 윈도우는 뺀다",
      not live_turns.enabled({}) and live_turns.enabled({"stream_input": True}) and not live_turns.enabled({"stream_input": True}, True))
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
worker.resolve_files = lambda files: ([], [])
dsupa._fetch_project_settings = lambda p: {}
dteam.is_team_project = lambda p: False
states = []
live_turns.post_state = lambda ids, state, project: states.append((list(ids), state, project))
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

print("\n" + ("ALL PASS" if not FAILS else f"FAILED {len(FAILS)}: " + "; ".join(FAILS)))
sys.exit(1 if FAILS else 0)
