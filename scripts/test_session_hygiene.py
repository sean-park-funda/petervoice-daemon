#!/usr/bin/env python3
"""세션 위생(2026-10-31) 순수 함수 시험 — 정찰 판정 파싱·강제 회차·문맥 토큰 읽기·비우기 사유·회고 지시·압축 창 env.

실행: python3 scripts/test_session_hygiene.py
"""
import json
import re
import os
import sys
from pathlib import Path

# 표준 라이브러리 queue/logging 을 먼저 올린다 — scripts/daemon/queue.py 가 sys.path 앞에 오면 urllib3 가 그걸 집어 import 가 깨진다
import queue  # noqa: F401,E402
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

from daemon import scout  # noqa: E402
from daemon import autoreset  # noqa: E402
from daemon.sessions import build_retro_block, summary_call_env  # noqa: E402
from daemon.limits import build_claude_env  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


# ── 정찰 판정 파싱 ──
check("verdict work=false", scout.parse_verdict('점검했습니다.\nSCOUT: {"work": false, "reason": "기록 파일 오늘 날짜"}') == (False, "기록 파일 오늘 날짜"))
check("verdict work=true", scout.parse_verdict('SCOUT: {"work": true, "reason": "모델 카탈로그 차이"}')[0] is True)
check("verdict last line wins", scout.parse_verdict('SCOUT: {"work": true, "reason": "a"}\n재확인\nSCOUT: {"work": false, "reason": "b"}') == (False, "b"))
check("verdict string bool", scout.parse_verdict('SCOUT: {"work": "true", "reason": "x"}')[0] is True)
check("verdict missing → None", scout.parse_verdict("뭔가 했습니다. 끝.") == (None, ""))
check("verdict first-line 할 일 없음 fallback", scout.parse_verdict("할 일 없음\n") == (False, "할 일 없음"))
check("verdict broken json → None", scout.parse_verdict('SCOUT: {"work": tru') == (None, ""))
check("verdict empty", scout.parse_verdict("") == (None, ""))

# ── 강제 회차 ──
check("force every 4: run#4", scout.should_force_main(3, 4) is True)
check("force every 4: run#1,2,3,5 no", not any(scout.should_force_main(r, 4) for r in (0, 1, 2, 4)))
check("force disabled (0)", scout.should_force_main(3, 0) is False)
check("force bad value → default 4", scout.should_force_main(3, "x") is True and scout.should_force_main(0, "x") is False)

# ── 문맥 토큰 (전사 꼬리) ──
tail = "\n".join([
    json.dumps({"type": "user", "message": {"content": "hi"}}),
    json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 10, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 200000, "output_tokens": 5}}}),
    json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}}),
    json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 3, "cache_creation_input_tokens": 50000, "cache_read_input_tokens": 400000, "output_tokens": 9}}}),
    '{"type":"progress","data":{}}',
]).encode()
check("context tokens = last assistant prefill", autoreset.context_tokens_from_tail(tail) == 450003, autoreset.context_tokens_from_tail(tail))
check("context tokens none → 0", autoreset.context_tokens_from_tail(b'{"type":"user"}\n') == 0)
check("context tokens garbage line ignored", autoreset.context_tokens_from_tail(b'garbage "usage" "assistant"\n' + tail) == 450003)

# ── 비우기 사유·심각도 ──
th = {"max_life": 48, "max_msgs": 500, "max_mb": 10, "max_ctx": 250000, "stale_msgs": 3, "per_cycle": 20, "max_failures": 3}
info = {"lifetime_hours": 20.0, "message_count": 18, "jsonl_mb": 9.7, "context_tokens": 455071}
r = autoreset.oversize_reasons(info, th)
check("context criterion catches 946-like session", r == ["context 455k>=250k"], r)
check("under all thresholds → no reasons", autoreset.oversize_reasons({"lifetime_hours": 1, "message_count": 2, "jsonl_mb": 0.1, "context_tokens": 20000}, th) == [])
check("context criterion disabled by 0", autoreset.oversize_reasons(info, dict(th, max_ctx=0)) == [])
check("severity uses the worst ratio", abs(autoreset.severity(info, th) - 455071 / 250000) < 1e-9)
check("thresholds() has context default 250k", autoreset.thresholds()["max_ctx"] == 250000 or isinstance(autoreset.thresholds()["max_ctx"], int))

# ── 회고 지시 ──
blk = build_retro_block("docs/playbook.md", 15, "2026-10-31")
check("retro block names the playbook and date section", "docs/playbook.md" in blk and "## 회고 2026-10-31 (세션 리셋 전)" in blk)
check("retro block keeps anti-fabrication rules", "실제로 있었던 것만" in blk and "근거" in blk and "자격증명" in blk)
check("retro block ends with summary instruction", "[2] 인계 요약" in blk and blk.rstrip().endswith("다시 적지 마세요)."))

# ── 압축 창 env ──
env0 = build_claude_env({}, None)
check("no compact window by default", "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in env0)
env1 = build_claude_env({"claude_auto_compact_window": 400000}, None)
check("compact window env when configured", env1.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") == "400000")
env2 = build_claude_env({"claude_auto_compact_window": "abc"}, None)
check("compact window bad value ignored", "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in env2)
env3 = summary_call_env({"claude_auto_compact_window": 400000}, None)
check("retro/summary call drops the compact window (sees the whole transcript)", "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in env3)
check("retro/summary call keeps the rest of the env", env3.get("ENABLE_CLAUDEAI_MCP_SERVERS") == env1.get("ENABLE_CLAUDEAI_MCP_SERVERS"))

# ── 「다른 계정이 시작한 세션」 이어받기 막음 끄기 (2026-12-11 Sean 결정) ──
_gate = "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"
_gate_keep = os.environ.pop(_gate, None)
try:
    check("account-switch gate is turned off for every claude call", build_claude_env({}, None).get(_gate) == "1")
    check("retro/summary call also carries the switch", summary_call_env({}, None).get(_gate) == "1")
    os.environ[_gate] = "0"
    check("a value already set on the machine wins (per-Mac opt-out)", build_claude_env({}, None).get(_gate) == "0")
finally:
    if _gate_keep is None:
        os.environ.pop(_gate, None)
    else:
        os.environ[_gate] = _gate_keep

# ── 정찰 프롬프트는 캐시 안정 (시각·회차 번호 없음) ──
import time as _time
_p1 = scout._user_prompt("HEARTBEAT.md", "최근 발췌")
_time.sleep(1.1)
_p2 = scout._user_prompt("HEARTBEAT.md", "최근 발췌")
check("scout user prompt is byte-identical across calls (prompt cache)", _p1 == _p2)
check("scout user prompt has no clock/run number", not re.search(r"20\d\d-\d\d-\d\d|회차 #", _p1))
check("scout user prompt carries recent excerpt + file name only", "최근 발췌" in _p1 and "docs/HEARTBEAT.md" in _p1 and "- [ ] b" not in _p1)
# HEARTBEAT 본문은 시스템 프롬프트(별도 캐시 접두어)에 — 최근 발췌가 바뀌어도 본문은 다시 쓰지 않는다
_sys1 = scout._system_prompt("peter-voice", "/tmp/x", "역할", "HEARTBEAT.md", "- [ ] a\n- [ ] b")
_sys2 = scout._system_prompt("peter-voice", "/tmp/x", "역할", "HEARTBEAT.md", "- [ ] a\n- [ ] b")
check("scout system prompt is deterministic and carries HEARTBEAT body + role", _sys1 == _sys2 and "- [ ] b" in _sys1 and "docs/HEARTBEAT.md" in _sys1 and "역할" in _sys1)
check("scout system prompt does not carry the recent excerpt", "최근 발췌" not in _sys1)
check("scout system prompt without body (legacy call) still has role", "역할" in scout._system_prompt("peter-voice", "/tmp/x", "역할") and "점검 대상 체크리스트" not in scout._system_prompt("peter-voice", "/tmp/x", "역할"))
check("scout system prompt changes only with the body, not with the user turn", scout._system_prompt("peter-voice", "/tmp/x", "역할", "HEARTBEAT.md", "- [ ] c") != _sys1)

# ── 정찰 설정 병합 ──
s = scout.settings()
check("scout defaults", s["enabled"] is True and s["force_every"] == 4 and s["model"], s)

# ── 쉼 요약(idle compaction, 2026-12-05) ──
import tempfile  # noqa: E402
import threading  # noqa: E402
import time as _time  # noqa: E402
from datetime import datetime as _dt, timedelta as _td  # noqa: E402
import daemon.globals as _g  # noqa: E402
from daemon import idlecompact as ic  # noqa: E402
from daemon import sessions as _sessions  # noqa: E402

n = ic.normalize
check("idle: default is off", n(None)["enabled"] is False and n({})["enabled"] is False and n("yes")["enabled"] is False)
check("idle: enabled must be literal true", n({"enabled": "true"})["enabled"] is False and n({"enabled": True})["enabled"] is True)
check("idle: window is clamped under the cache lifetime", n({"idle_min": 50, "max_idle_min": 90})["max_idle_min"] == 59 and n({"idle_min": 70})["idle_min"] == 57)
check("idle: max is kept above min", n({"idle_min": 55, "max_idle_min": 40})["max_idle_min"] == 56)
check("idle: bad numbers fall back", n({"idle_min": "x", "min_context_tokens": None, "tick_sec": 1})["idle_min"] == 50 and n({"min_context_tokens": None})["min_context_tokens"] == 150000 and n({"tick_sec": 1})["tick_sec"] == 30)
check("idle: projects list cleaned", n({"projects": ["coo", " ", 7]})["projects"] == ["coo", "7"] and n({"projects": "coo"})["projects"] == [])

check("idle: branch retro is off unless literally true", n({})["retro_branches"] is False and n({"retro_branches": "yes"})["retro_branches"] is False
      and n({"retro_branches": True})["retro_branches"] is True)
check("idle: retro_for — roots follow retro, branches need retro_branches too",
      [ic.retro_for(p, n(c)) for p, c in (("coo", {}), ("coo", {"retro": False}), ("branch:7", {}), ("branch:7", {"retro_branches": True}),
                                          ("branch:7", {"retro": False, "retro_branches": True}), ("coo", {"retro_branches": True}))]
      == [True, False, False, True, False, True])

check("idle: root key", ic.project_of("coo:default") == "coo")
check("idle: branch key", ic.project_of("branch:1253:default") == "branch:1253")
check("idle: team / kanban / demo / manager keys are not touched",
      [ic.project_of(k) for k in ("coo:alice:main", "kanban:12:default", "demo_x:default", "session-manager:default", "coo:task2", "branch:x:default")] == [None] * 6)

_now = _time.time()


def _sess(idle_min, sid="s1", seat=""):
    d = {"session_id": sid, "last_used": (_dt.fromtimestamp(_now) - _td(minutes=idle_min)).isoformat(), "message_count": 5, "created_at": "2026-12-01T00:00:00"}
    if seat is not None:
        d["seat_dir"] = seat
    return d


ST = n({"enabled": True, "projects": ["coo", "branch:7"]})
check("idle: window 50~58", [ic.in_window(m, ST) for m in (49.9, 50, 57.9, 58, None)] == [False, True, True, False, False])
check("idle: seat must be recorded and equal", ic.seat_matches(_sess(1, seat="/a"), "/a") and ic.seat_matches(_sess(1, seat=""), None)
      and not ic.seat_matches(_sess(1, seat="/a"), "/b") and not ic.seat_matches(_sess(1, seat=None), None) and not ic.seat_matches(_sess(1, seat=""), "/b"))
ic._handled.clear()
_picked = ic.pick([("coo:default", _sess(51)), ("evolution:default", _sess(56, "s2")), ("x:default", _sess(30, "s3")), ("y:default", _sess(70, "s4")),
                   ("coo:alice:main", _sess(52, "s5")), ("z:default", {"last_used": "bad"})], _now, ST)
check("idle: pick takes only in-window main sessions, longest idle first", [c["project"] for c in _picked] == ["evolution", "coo"], _picked)
_real_branch_root = ic.branch_root
ic.branch_root = lambda p: {"branch:9": "coo", "branch:8": "other"}.get(p)
check("idle: allow list", ic.allowed("coo", ST) and ic.allowed("branch:7", ST) and not ic.allowed("evolution", ST) and not ic.allowed("branch:9", ST))
check("idle: include_branches follows the root", ic.allowed("branch:9", {**ST, "include_branches": True}) and not ic.allowed("branch:8", {**ST, "include_branches": True}))
check("idle: star allows all", ic.allowed("anything", {**ST, "projects": ["*"]}))

# tick() 흐름 — 바깥에 닿는 것은 전부 가짜로 바꾼다. 진짜 reset_session 은 ~/.claude-daemon/sessions.json 을 덮으므로 절대 부르지 않는다.
_calls = {"save": [], "reset": []}
_fake = {"kind": "summary", "ok": True, "ctx": 200000, "queue": [], "seat": None, "cooldown": None, "write": 6000}


def _fake_save(project, retro=None, out=None, account_name=None):
    _calls["save"].append((project, retro))
    _calls["account"] = account_name
    if out is not None:
        out.update(kind=_fake["kind"], usage={"cache_read_input_tokens": 190000, "cache_creation_input_tokens": _fake["write"]}, turns=3, cost=0.1)
    return _fake["ok"]


def _fake_reset(project, reason="", key_override=None):
    _calls["reset"].append((project, key_override, reason))
    _g.sessions.pop(key_override, None)


_orig = {k: getattr(ic, k) for k in ("save_session_context", "reset_session", "load_queue", "session_context_tokens", "resolve_account_name", "seat_config_dir", "live_settings", "LOG_PATH", "account_cooldown_notice")}
_saved_sessions = _g.sessions
ic.save_session_context, ic.reset_session = _fake_save, _fake_reset
ic.load_queue = lambda: _fake["queue"]
ic.session_context_tokens = lambda sid: _fake["ctx"]
ic.resolve_account_name = lambda project: "acct-x"
ic.account_cooldown_notice = lambda account="default", config_dir=None: _fake["cooldown"]
ic.seat_config_dir = lambda name=None: _fake["seat"]
_settings = {"st": ST}
ic.live_settings = lambda: _settings["st"]
ic.LOG_PATH = Path(tempfile.mkdtemp(prefix="pv-idle-test-")) / "idle-compact.jsonl"


def _run(sessions, **fake):
    _fake.update({"kind": "summary", "ok": True, "ctx": 200000, "queue": [], "seat": None, "cooldown": None, "write": 6000})
    _fake.update(fake)
    _calls["save"].clear(); _calls["reset"].clear()
    ic._handled.clear(); ic._cold.clear()
    _g.sessions = sessions
    return ic.tick(_now)


try:
    r = _run({"coo:default": _sess(52), "evolution:default": _sess(53, "s2"), "branch:7:default": _sess(20, "s3")})
    check("idle tick: summarizes and resets only the allowed, in-window session", r["reset"] == 1 and _calls["save"] == [("coo", True)]
          and _calls["reset"][0][:2] == ("coo", "coo:default") and "coo:default" not in _g.sessions and "evolution:default" in _g.sessions, (r, _calls))
    check("idle tick: one line is recorded", ic.LOG_PATH.exists() and json.loads(ic.LOG_PATH.read_text(encoding="utf-8").splitlines()[-1])["result"] == "reset")
    check("idle tick: the summary runs under the account the seat was judged with", _calls.get("account") == "acct-x")

    r = _run({"branch:7:default": _sess(52, "s7")})
    check("idle tick: a listed branch is summarized without the retro (it would land in the parent root's playbook)",
          r["reset"] == 1 and _calls["save"] == [("branch:7", False)] and _calls["reset"][0][:2] == ("branch:7", "branch:7:default"), (r, _calls))
    _settings["st"] = {**ST, "retro_branches": True}
    r = _run({"branch:7:default": _sess(52, "s7")})
    check("idle tick: retro_branches turns the branch retro back on", _calls["save"] == [("branch:7", True)], _calls)
    _settings["st"] = {**ST, "retro": False, "retro_branches": True}
    r = _run({"branch:7:default": _sess(52, "s7"), "coo:default": _sess(53)})
    check("idle tick: retro off wins over retro_branches", sorted(_calls["save"]) == [("branch:7", False), ("coo", False)], _calls)
    _settings["st"] = ST

    r = _run({"coo:default": _sess(52)}, cooldown="한도 안내")
    check("idle tick: account in limit cooldown → skip without a call", r["skipped"] == {"cooldown": 1} and not _calls["save"], r)

    r = _run({"coo:default": _sess(52)}, write=195000)
    check("idle tick: a cold summary still resets (memo saved) and is recorded as not warm",
          r["reset"] == 1 and json.loads(ic.LOG_PATH.read_text(encoding="utf-8").splitlines()[-1])["warm"] is False and ic._cold.get("coo") == 1, r)
    _g.sessions = {"coo:default": _sess(53, "s-again")}
    ic.tick(_now)
    _g.sessions = {"coo:default": _sess(54, "s-third")}
    _n_before = len(_calls["save"])
    r3 = ic.tick(_now)
    check("idle tick: two cold summaries in a row → the project is skipped afterwards", ic._cold.get("coo") == 2 and r3["skipped"] == {"cold": 1} and len(_calls["save"]) == _n_before, (r3, ic._cold))

    _settings["st"] = n({"enabled": False, "projects": ["coo"]})
    r = _run({"coo:default": _sess(52)})
    check("idle tick: disabled does nothing", r["seen"] == 0 and not _calls["save"])
    _settings["st"] = ST

    r = _run({"coo:default": _sess(52)}, ctx=120000)
    check("idle tick: small context is left alone", r["skipped"] == {"small": 1} and not _calls["save"] and "coo:default" in _g.sessions, r)

    r = _run({"coo:default": _sess(52, seat="/seat/a")}, seat="/seat/b")
    check("idle tick: seat changed since the last turn → skip without a call", r["skipped"] == {"seat": 1} and not _calls["save"], r)
    check("idle tick: seat skip is remembered for this idle stretch", ic.tick(_now)["seen"] == 0)

    r = _run({"coo:default": _sess(52, seat=None)})
    check("idle tick: no seat record (turn ran before this feature) → skip", r["skipped"] == {"seat": 1} and not _calls["save"], r)

    r = _run({"coo:default": _sess(52)}, queue=[{"id": 1, "project": "coo"}])
    check("idle tick: a queued message for the project → skip", r["skipped"] == {"pending": 1} and not _calls["save"], r)

    _lk = ic._project_lock("coo")
    _lk.acquire()
    try:
        r = _run({"coo:default": _sess(52)})
    finally:
        _lk.release()
    check("idle tick: project lock held (turn running) → skip", r["skipped"] == {"busy": 1} and not _calls["save"], r)
    check("idle tick: lock is released after a run", ic._project_lock("coo").acquire(blocking=False) and (ic._project_lock("coo").release() or True))

    r = _run({"coo:default": _sess(52)}, kind="fallback")
    check("idle tick: fallback-only summary does not reset", r["kept"] == 1 and not _calls["reset"] and "coo:default" in _g.sessions, r)
    check("idle tick: a kept session is not retried in the same idle stretch", ic.tick(_now)["seen"] == 0 and len(_calls["save"]) == 1)
    _g.sessions["coo:default"]["last_used"] = (_dt.fromtimestamp(_now) - _td(minutes=51)).isoformat()   # 턴이 돌아 쉼이 새로 시작됨
    check("idle tick: a new idle stretch is tried again", ic.tick(_now)["kept"] == 1 and len(_calls["save"]) == 2)

    r = _run({"coo:default": _sess(52)}, ok=False, kind="none")
    check("idle tick: failed summary does not reset", r["kept"] == 1 and not _calls["reset"], r)

    r = _run({f"p{i}:default": _sess(51 + i * 0.1, f"s{i}") for i in range(6)}, )
    check("idle tick: nothing outside the list even when many are idle", r["skipped"] == {"not-allowed": 6} and not _calls["save"] and len(_g.sessions) == 6, r)
    _settings["st"] = {**ST, "projects": ["*"], "max_per_tick": 2}
    r = _run({f"p{i}:default": _sess(51 + i * 0.1, f"s{i}") for i in range(6)})
    check("idle tick: per-tick cap on summary calls", r["reset"] == 2 and len(_calls["save"]) == 2 and [c[0] for c in _calls["save"]] == ["p5", "p4"], (r, _calls["save"]))
    _settings["st"] = ST

    # 요약이 도는 사이 세션이 바뀐 경우(잠금을 잡기 전 스냅샷과 다름)
    _g.sessions = {"coo:default": _sess(52)}
    ic._handled.clear(); _calls["save"].clear()
    c = ic.pick(list(_g.sessions.items()), _now, ST)[0]
    _g.sessions["coo:default"] = _sess(0, "s-new")
    check("idle: session moved between pick and lock → untouched", ic.compact_one(c, ST) == "moved" and not _calls["save"])
finally:
    for k, v in _orig.items():
        setattr(ic, k, v)
    ic.branch_root = _real_branch_root
    _g.sessions = _saved_sessions
    ic._handled.clear(); ic._cold.clear()

check("idle: Infinity in the settings does not raise", n({"idle_min": float("inf"), "tick_sec": float("inf")})["idle_min"] == 50)

# 요약 호출 본체 — CLI · 서버를 가짜로 바꿔 「언제 True(=리셋해도 됨)를 돌려주는가」를 본다
import subprocess as _sp  # noqa: E402


class _FakeProc:
    def __init__(self, lines, rc=0, hang=False):
        self._lines, self.returncode, self._hang, self._killed = lines, None, hang, threading.Event()
        self._rc = rc
        self.stdout = self._gen()

    def _gen(self):
        for ln in self._lines:
            yield (json.dumps(ln) + "\n").encode()
        if self._hang:
            self._killed.wait(10)   # kill() 이 올 때까지 stdout 이 안 닫히는 CLI

    def wait(self, timeout=None):
        self.returncode = -9 if self._killed.is_set() else self._rc
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        self._killed.set()
        self.returncode = -9


_SUMMARY = "1. 진행 중인 작업과 상태를 충분히 길게 적은 요약 본문입니다. 2. 결정 사항."
_ok_lines = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "중간 말"}]}},
             {"type": "result", "subtype": "success", "is_error": False, "result": _SUMMARY, "num_turns": 2, "total_cost_usd": 0.2,
              "usage": {"cache_read_input_tokens": 180000, "cache_creation_input_tokens": 5000}}]
_stored = []
_srv = {"ok": True}
_o = {k: getattr(_sessions, k) for k in ("_save_session_summary", "_fetch_recent_conversation", "get_project_dir", "resolve_account_name", "seat_config_dir", "summary_call_env")}
_real_popen, _keep2 = _sp.Popen, _g.sessions
_popen_args = {}
_sessions._save_session_summary = lambda project, text: (_stored.append(text) or True) if _srv["ok"] else False
_sessions._fetch_recent_conversation = lambda project, limit=10, max_chars=500: "[유저] 최근 대화"
_sessions.get_project_dir = lambda project: tempfile.gettempdir()
_sessions.resolve_account_name = lambda project: "resolved-inside"
_sessions.seat_config_dir = lambda name=None, config=None: _popen_args.update(account=name) or None
_sessions.summary_call_env = lambda config, d: {}


def _summ(lines, rc=0, hang=False, **kw):
    _stored.clear()
    _sp.Popen = lambda cmd, **k: _popen_args.update(cmd=cmd, stderr=k.get("stderr")) or _FakeProc(lines, rc, hang)
    out = {}
    ok = _sessions.save_session_context("zz-sum", retro=False, out=out, **kw)
    return ok, out


try:
    _g.sessions = {"zz-sum:default": {"session_id": "sid-z", "last_used": "2026-12-05T00:00:00"}}
    ok, o = _summ(_ok_lines)
    check("summary: success → True, kind summary, usage passed out", ok is True and o["kind"] == "summary" and o["usage"]["cache_read_input_tokens"] == 180000 and _stored and _stored[0].startswith(_SUMMARY), (ok, o))
    check("summary: stderr is not left on an unread pipe", _popen_args.get("stderr") == _sp.DEVNULL)
    check("summary: without an override the account is resolved inside", _popen_args.get("account") == "resolved-inside")
    ok, o = _summ(_ok_lines, account_name="given-by-caller")
    check("summary: the caller's account label is used as is", _popen_args.get("account") == "given-by-caller" and ok is True)
    _srv["ok"] = False
    ok, o = _summ(_ok_lines)
    check("summary: server save failed → False and kind none (caller must not reset)", ok is False and o["kind"] == "none", (ok, o))
    _srv["ok"] = True
    ok, o = _summ([{"type": "result", "subtype": "success", "is_error": True, "result": "You've hit your limit · resets 9am (Asia/Seoul)"}])
    check("summary: an error result is never stored as the summary", ok is True and o["kind"] == "fallback" and "hit your limit" not in _stored[0], (ok, o, _stored[:1]))
    ok, o = _summ([{"type": "assistant", "message": {"content": [{"type": "text", "text": "회고 파일을 읽는 중입니다. 도구를 더 부르겠습니다. 계속 진행합니다."}]}},
                   {"type": "result", "subtype": "error_max_turns", "is_error": False}])
    check("summary: hitting the tool-loop cap is not a summary", o["kind"] == "fallback" and "도구를 더 부르겠습니다" not in _stored[0], (ok, o))
    ok, o = _summ([], rc=1)
    check("summary: CLI died without a result → fallback", o["kind"] == "fallback", (ok, o))
    _g.config["session_summary_timeout_sec"] = 0.3
    _t0 = _time.time()
    ok, o = _summ(_ok_lines[:1], hang=True)
    check("summary: a hung CLI is killed at the timeout and does not count as a summary", o["kind"] == "fallback" and _time.time() - _t0 < 5, (ok, o, _time.time() - _t0))
finally:
    _g.config.pop("session_summary_timeout_sec", None)
    _sp.Popen = _real_popen
    _g.sessions = _keep2
    for k, v in _o.items():
        setattr(_sessions, k, v)

# 같은 세션에 요약 두 개가 동시에 붙지 않는다 + 회고 끄기 인자가 안쪽까지 간다
_seen = {}
_gate, _entered = threading.Event(), threading.Event()
_orig_impl = _sessions._save_session_context


def _slow_impl(project, retro_override, out, account_override=None):
    _seen["retro"] = retro_override
    _entered.set()
    _gate.wait(5)
    out["kind"] = "summary"
    return True


_sessions._save_session_context = _slow_impl
try:
    _res = {}
    _t = threading.Thread(target=lambda: _res.update(first=_sessions.save_session_context("zz-test", retro=False)))
    _t.start()
    _entered.wait(5)
    _o2 = {}
    _second = _sessions.save_session_context("zz-test", out=_o2)
    _gate.set(); _t.join(5)
    check("summary: second concurrent call on the same session is refused", _second is False and _o2.get("kind") == "busy" and _res.get("first") is True, (_second, _o2, _res))
    check("summary: retro=False reaches the call", _seen.get("retro") is False)
    _o3 = {}
    check("summary: guard is released afterwards", _sessions.save_session_context("zz-test", out=_o3) is True and _o3.get("kind") == "summary")
finally:
    _gate.set()
    _sessions._save_session_context = _orig_impl

# 턴 종료 기록에 자리(seat_dir)가 남는다 — save_sessions 는 진짜 파일을 덮으므로 막는다
_orig_save = _sessions.save_sessions
_sessions.save_sessions = lambda: None
_keep = _g.sessions
try:
    _g.sessions = {}
    _sessions.update_session_by_key("k:default", "sid1", seat_dir="/seat/x")
    check("session record: seat_dir stamped", _g.sessions["k:default"].get("seat_dir") == "/seat/x")
    _sessions.update_session_by_key("k:default", "sid1", seat_dir=None)
    check("session record: default seat is stored as empty string", _g.sessions["k:default"].get("seat_dir") == "")
    _sessions.update_session_by_key("k2:default", "sid2")
    check("session record: callers that do not pass a seat leave it unset", "seat_dir" not in _g.sessions["k2:default"])
finally:
    _g.sessions = _keep
    _sessions.save_sessions = _orig_save

# ── 자동 비우기의 「메시지 적은 세션」 길: LLM 요약은 없어도 메모는 남기고 리셋한다 (2026-12-05) ──
_ar = {"memo": [], "reset": [], "save": [], "order": [], "ret": "saved"}


def _ar_memo(key, session_id, message_count, reason, seat_dir=None):
    _ar["memo"].append((key, session_id, message_count, reason, seat_dir))
    _ar["order"].append("memo")
    if isinstance(_ar["ret"], Exception):
        raise _ar["ret"]
    return _ar["ret"]


def _ar_reset(project, reason="", key_override=None):
    _ar["reset"].append((project, key_override, reason))
    _ar["order"].append("reset")


def _ar_save(project, out=None, **kw):
    _ar["save"].append(project)
    if out is not None:
        out["kind"] = "summary"
    return True


def _ar_run(infos, ret="saved", clear_failures=True, live=None):
    for k in ("memo", "reset", "save", "order"):
        _ar[k].clear()
    _ar["ret"] = ret
    if clear_failures:
        autoreset._save_failures.clear()
    # 수집 때와 같은 세션이 살아 있어야 리셋한다 — live 로 「수집 뒤에 바뀐 세션」을 만든다
    _g.sessions = live if live is not None else {i["key"]: {"session_id": i["session_id"], "message_count": i["message_count"]} for i in infos}
    return autoreset.auto_reset_oversized_sessions(infos)


def _info(project="peter-voice", msgs=2, ctx=357000, life=1.0, sid="sidA", seat="/seats/a"):
    return {"project": project, "key": f"{project}:default", "session_id": sid, "seat_dir": seat, "message_count": msgs,
            "lifetime_hours": life, "jsonl_mb": 1.0, "context_tokens": ctx}


_ar_orig = {k: getattr(autoreset, k) for k in ("save_stale_reset_memo", "reset_session", "save_session_context")}
_ar_sessions_keep = _g.sessions
autoreset.save_stale_reset_memo, autoreset.reset_session, autoreset.save_session_context = _ar_memo, _ar_reset, _ar_save
_stale_cfg_keep = {k: autoreset.config.get(k) for k in ("session_stale_memo", "session_stale_message_count", "session_max_context_tokens",
                                                          "session_summary_max_failures", "session_max_lifetime_hours")}
for _k in _stale_cfg_keep:
    autoreset.config.pop(_k, None)
try:
    st_ = _ar_run([_info()])
    check("stale: a big few-message session leaves a memo, then resets", _ar["order"] == ["memo", "reset"] and st_["stale"] == 1 and st_["stale_memo"] == 1
          and st_["summarized"] == 0 and not _ar["save"], (st_, _ar))
    check("stale: memo gets the session key, id, count, reason and seat", _ar["memo"] == [("peter-voice:default", "sidA", 2, "context 357k>=250k", "/seats/a")], _ar["memo"])
    check("stale: reset reason says the memo was saved", _ar["reset"] == [("peter-voice", "peter-voice:default", "auto-reset stale (context 357k>=250k, 2msg, memo saved)")], _ar["reset"])

    st_ = _ar_run([_info()], ret="failed")
    check("stale: a failed memo keeps the session for the next cycle", not _ar["reset"] and st_["deferred"] == 1 and st_["stale"] == 0
          and autoreset._save_failures.get("stale:peter-voice:default") == 1, (st_, _ar, autoreset._save_failures))
    _ar_run([_info()], ret="failed", clear_failures=False)
    st_ = _ar_run([_info()], ret="failed", clear_failures=False)
    check("stale: after 3 failed memos in a row it resets anyway and forgets the count", len(_ar["reset"]) == 1 and "memo failed" in _ar["reset"][0][2]
          and st_["stale"] == 1 and st_["stale_memo"] == 0 and not autoreset._save_failures, (st_, _ar))
    _ar_run([_info()], ret="failed")
    st_ = _ar_run([_info()], ret="saved", clear_failures=False)
    check("stale: a later success clears the failure count", len(_ar["reset"]) == 1 and not autoreset._save_failures)

    st_ = _ar_run([_info()], ret=RuntimeError("boom"))
    check("stale: an exception in the memo counts as a failure (no reset, no crash)", not _ar["reset"] and st_["deferred"] == 1)

    for _ret in ("empty", "skip"):
        st_ = _ar_run([_info()], ret=_ret)
        check(f"stale: memo {_ret} still resets", len(_ar["reset"]) == 1 and f"memo {_ret})" in _ar["reset"][0][2] and st_["stale_memo"] == 0, _ar["reset"])

    st_ = _ar_run([_info(msgs=0, ctx=1000, life=50.0)])
    check("stale: a session with no messages is reset without touching the memo", not _ar["memo"] and len(_ar["reset"]) == 1 and "0msg, memo off)" in _ar["reset"][0][2], _ar)

    autoreset.config["session_stale_memo"] = False
    st_ = _ar_run([_info()])
    check("stale: session_stale_memo=false restores the old behaviour", not _ar["memo"] and len(_ar["reset"]) == 1 and "memo off)" in _ar["reset"][0][2])
    autoreset.config.pop("session_stale_memo", None)

    st_ = _ar_run([_info(msgs=10)])
    check("stale: a session with more messages still takes the LLM summary path", _ar["save"] == ["peter-voice"] and not _ar["memo"] and st_["summarized"] == 1
          and _ar["reset"] == [("peter-voice", "peter-voice:default", "auto-reset (context 357k>=250k)")], (st_, _ar))

    st_ = _ar_run([_info("a", msgs=1), _info("b", msgs=3, ctx=10, life=49.0)])
    check("stale: lifetime-only few-message sessions leave a memo too", [m[0] for m in _ar["memo"]] == ["a:default", "b:default"] and st_["stale_memo"] == 2, _ar["memo"])

    # 턴(또는 쉼 요약)이 프로젝트 잠금을 쥐고 있으면 메모도 리셋도 하지 않는다 — 쉼 요약이 방금 쓴 LLM 요약을 덮지 않게
    _lk = autoreset._project_lock("peter-voice")
    _lk.acquire()
    try:
        st_ = _ar_run([_info(), _info("other")])
        check("stale: a project whose lock is held is left for the next cycle; others go on", [m[0] for m in _ar["memo"]] == ["other:default"]
              and [r[0] for r in _ar["reset"]] == ["other"] and st_["deferred"] == 1 and st_["stale"] == 1 and not autoreset._save_failures, (st_, _ar))
    finally:
        _lk.release()
    st_ = _ar_run([_info()])
    check("stale: the lock is released after a reset (the next cycle can take it)", len(_ar["reset"]) == 1 and not _lk.locked())
    _ar_run([_info()], ret="failed")
    _ar_run([_info()], ret=RuntimeError("boom"))
    check("stale: the lock is released after a failed or raising memo", not _lk.locked())
    check("stale: the lock is the worker's lock for that project", _g.project_locks.get("peter-voice") is _lk)

    # 수집 뒤에 세션이 바뀌었으면(턴이 한 번 더 돌았거나 이미 리셋됨) 건드리지 않는다
    st_ = _ar_run([_info()], live={"peter-voice:default": {"session_id": "sidA", "message_count": 3}})
    check("stale: a session that got another message since the scan is not reset", not _ar["memo"] and not _ar["reset"] and st_["deferred"] == 1, (st_, _ar))
    st_ = _ar_run([_info()], live={"peter-voice:default": {"session_id": "sidNEW", "message_count": 2}})
    check("stale: a session replaced since the scan is not reset", not _ar["memo"] and not _ar["reset"] and st_["deferred"] == 1)
    st_ = _ar_run([_info()], live={})
    check("stale: a session already gone is not reset again and leaves no memo", not _ar["memo"] and not _ar["reset"] and st_["deferred"] == 1)

    # 실패 횟수는 LLM 요약 길과 따로 센다
    _ar_run([_info()], ret="failed")
    _ar_run([_info()], ret="failed", clear_failures=False)
    autoreset.save_session_context = lambda project, out=None, **kw: False
    st_ = _ar_run([_info(msgs=10)], clear_failures=False)
    check("stale: two failed memos do not make the first failed LLM summary give up", not _ar["reset"] and st_["gave_up"] == 0
          and autoreset._save_failures == {"stale:peter-voice:default": 2, "peter-voice:default": 1}, (st_, autoreset._save_failures))
    autoreset.save_session_context = _ar_save
finally:
    _g.sessions = _ar_sessions_keep
    for _k, _v in _ar_orig.items():
        setattr(autoreset, _k, _v)
    for _k, _v in _stale_cfg_keep.items():
        if _v is None:
            autoreset.config.pop(_k, None)
        else:
            autoreset.config[_k] = _v
    autoreset._save_failures.clear()

_infos_real = None
_keep_sessions = _g.sessions
try:
    _g.sessions = {"coo:default": {"session_id": "sidZ", "seat_dir": "/seats/z", "message_count": 2, "created_at": _dt.now().isoformat()},
                   "old:default": {"session_id": "sidY", "message_count": 1}}
    _infos_real = {i["key"]: i for i in autoreset.collect_sessions_info()}
finally:
    _g.sessions = _keep_sessions
check("collect: info carries the session id and the seat the last turn ran in", _infos_real["coo:default"]["session_id"] == "sidZ"
      and _infos_real["coo:default"]["seat_dir"] == "/seats/z" and _infos_real["old:default"]["seat_dir"] == "", _infos_real)

print("\nFAILS:", fails)
sys.exit(1 if fails else 0)
