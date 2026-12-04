#!/usr/bin/env python3
"""CLI 업데이트 시점 정책 · 두 벌 플랫폼 패키지 감지 · 실행 파일 공백 재시도 시험 (2026-11-16).

실행: python3 scripts/test_auto_updater_policy.py   (네트워크 없음, 1초 안팎)
배경: 11/15 23:53 맥미니 커널 패닉 → 자동로그인 32초 뒤 업데이터가 npm 설치를 돌려 기계를 더 눌렀고,
      11/10~15 Claude CLI 2.1.325 설치가 5분마다 실패(두 벌 플랫폼 패키지)하며 실행 파일 공백으로 턴 16건이 Errno 2 로 죽었다.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from daemon.syncers.auto_updater import CliUpdatePolicy, AutoUpdater  # noqa: E402
from daemon.utils import popen_retry_missing_binary  # noqa: E402

FAILS = []


def check(cond, label):
    print(("  ok   " if cond else "  FAIL ") + label)
    if not cond:
        FAILS.append(label)


class Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


# ── 1. 시점 정책 ──
print("\n[CliUpdatePolicy]")
clk = Clock(0.0)
pol = CliUpdatePolicy(boot_grace_sec=900, max_defer_sec=6 * 3600, retry_sec=6 * 3600, clock=clk)
ok, why = pol.decide("2.1.325", inflight=0)
check(not ok and why == "boot grace", f"t=0: deferred during boot grace ({why})")
clk.t = 899
check(pol.decide("2.1.325", 0) == (False, "boot grace"), "t=899: still boot grace")
clk.t = 1000
ok, why = pol.decide("2.1.325", inflight=3)
check(not ok and "in flight" in why, f"t=1000, 3 turns running: deferred ({why})")
ok, why = pol.decide("2.1.325", inflight=0)
check(ok, "t=1000, idle: go")
# 실패 백오프
pol.note_failure("2.1.325")
check(pol.decide("2.1.325", 0) == (False, "failed earlier"), "same version right after a failure: skipped")
clk.t = 1000 + 6 * 3600 - 1
check(pol.decide("2.1.325", 0) == (False, "failed earlier"), "5h59m later: still skipped")
clk.t = 1000 + 6 * 3600 + 1
check(pol.decide("2.1.325", 0)[0], "6h later: retried")
clk.t = 2000
pol.note_failure("2.1.325")
ok, why = pol.decide("2.1.326", 0)
check(ok, f"a newer version resets the back-off ({why!r})")
# 최대 미룸: 바쁜 기계라도 6시간 넘게 미루지 않는다
pol2 = CliUpdatePolicy(boot_grace_sec=0, max_defer_sec=6 * 3600, retry_sec=6 * 3600, clock=clk)
clk.t = 10_000
check(pol2.decide("2.1.330", 5) == (False, "5 turn(s) in flight"), "busy: deferred")
clk.t = 10_000 + 6 * 3600 - 10
check(not pol2.decide("2.1.330", 5)[0], "busy 5h59m: still deferred")
clk.t = 10_000 + 6 * 3600 + 10
check(pol2.decide("2.1.330", 5)[0], "busy 6h+: installed anyway (max_defer)")
pol2.note_success()
clk.t = 20_000
check(pol2.decide("2.1.331", 5) == (False, "5 turn(s) in flight"), "after success the defer window restarts for the next version")
# 미룸 로그는 같은 사유로 한 번만
pol3 = CliUpdatePolicy(boot_grace_sec=0, clock=clk)
check(pol3.should_log_defer("2.1.330", "2 turn(s) in flight"), "first defer logged")
check(not pol3.should_log_defer("2.1.330", "7 turn(s) in flight"), "same reason (count differs) not logged again")
check(pol3.should_log_defer("2.1.330", "failed earlier"), "different reason logged")
check(pol3.should_log_defer("2.1.331", "failed earlier"), "different version logged")
# in_boot_grace
clk.t = 0
pol4 = CliUpdatePolicy(boot_grace_sec=900, clock=clk)
check(pol4.in_boot_grace(), "in boot grace at t=0")
clk.t = 901
check(not pol4.in_boot_grace(), "out of boot grace at t=901")

# ── 1b. 복구(repair) 판단 — 실행 파일이 없으면 턴 유무·6h 백오프와 무관하게, 부팅 완충과 30분 간격만 (2026-11-17) ──
print("\n[CliUpdatePolicy.decide_repair]")
clk5 = Clock(0.0)
pol5 = CliUpdatePolicy(boot_grace_sec=900, retry_sec=6 * 3600, repair_retry_sec=1800, clock=clk5)
check(pol5.decide_repair() == (False, "boot grace"), "t=0: repair waits for boot grace")
clk5.t = 901
pol5.note_failure("2.1.326")                      # 같은 버전 설치가 방금 실패했어도
check(pol5.decide_repair() == (True, ""), "after boot grace: repair goes even though the version failed earlier")
pol5.note_repair_attempt()
ok, why = pol5.decide_repair()
check(not ok and why.startswith("repair tried"), f"right after an attempt: deferred ({why})")
clk5.t = 901 + 1799
check(not pol5.decide_repair()[0], "29m59s later: still deferred")
clk5.t = 901 + 1800
check(pol5.decide_repair()[0], "30m later: retried")
pol5.note_repair_attempt(); pol5.note_success()
check(pol5.decide_repair()[0], "note_success clears the repair back-off")

# ── 2. 두 벌 플랫폼 패키지 감지 ──
print("\n[stray platform packages]")
up = AutoUpdater()
with tempfile.TemporaryDirectory() as tmp:
    scope = Path(tmp) / "@anthropic-ai"
    (scope / "claude-code").mkdir(parents=True)
    check(up._stray_platform_packages({}, root=tmp) == [], "only the main package → none")
    (scope / "claude-code-darwin-arm64").mkdir()
    (scope / "claude-code" / "node_modules" / "@anthropic-ai" / "claude-code-darwin-arm64").mkdir(parents=True)
    check(up._stray_platform_packages({}, root=tmp) == ["claude-code-darwin-arm64"],
          "top-level platform copy detected (nested copy inside the main package is not stray)")
    (scope / "claude-code-linux-x64").mkdir()
    check(up._stray_platform_packages({}, root=tmp) == ["claude-code-darwin-arm64", "claude-code-linux-x64"],
          "every top-level claude-code-* sibling listed")
    check(up._stray_platform_packages({}, root=os.path.join(tmp, "nope")) == [], "missing root → none, no exception")
check(up._stray_platform_packages({}, root="") == [], "empty root → none")

# ── 2b. 실행 파일 없음 판별 · 죽은 npm 찌꺼기 정리 · 설치 타임아웃 처리 (2026-11-17) ──
print("\n[missing binary / leftovers / install timeout]")
with tempfile.TemporaryDirectory() as td:
    empty_env = {"PATH": td}
    check(up._claude_version(empty_env) == "", "claude missing → _claude_version returns '' (no exception)")
    check(up._claude_present(empty_env) is None, "claude missing → _claude_present None")
    fake = Path(td) / "claude"
    fake.write_text("#!/bin/sh\necho \"9.9.9 (Claude Code)\"\n"); fake.chmod(0o755)
    check(up._claude_present(empty_env) == str(fake), "executable on PATH → _claude_present finds it")
    check(up._claude_version(empty_env) == "9.9.9", "fake claude --version parsed")
    root = Path(td) / "node_modules"
    scope = root / "@anthropic-ai"
    for n in (".claude-code-2DTsDk1V", ".claude-code-abc", "claude-code", "claude-code-darwin-arm64"):
        (scope / n).mkdir(parents=True)
    gone = up._remove_retired_leftovers(str(root))
    check(gone == [".claude-code-2DTsDk1V", ".claude-code-abc"], f"retired dot-dirs removed: {gone}")
    check(sorted(os.listdir(scope)) == ["claude-code", "claude-code-darwin-arm64"], "live package dirs untouched")
    check(up._remove_retired_leftovers("") == [] and up._remove_retired_leftovers(str(Path(td) / "nope")) == [], "no root / no scope → nothing")

import subprocess as _sp
import daemon.globals as _g
_real_run = _sp.run
def _timeout_run(cmd, **kw):
    raise _sp.TimeoutExpired(cmd, kw.get("timeout"))
_sp.run = _timeout_run
try:
    ok, why = up._npm_install_claude({"PATH": "/nonexistent"}, "2.1.326")
finally:
    _sp.run = _real_run
check(not ok and "timed out" in why, f"npm install timeout → (False, …timed out…): {why[:60]}")
check(_g.cli_install_inflight is False, "cli_install_inflight reset after timeout")
check(up._install_timeout() >= 300, f"install timeout floor 300s (got {up._install_timeout()})")

# ── 3. 실행 파일 공백 재시도 ──
print("\n[popen_retry_missing_binary]")
clk = Clock(0.0)
calls = []
resolved = iter(["", "/opt/homebrew/bin/claude"])


def popen(cmd):
    calls.append(list(cmd))
    if len(calls) < 3:
        raise FileNotFoundError(2, "No such file or directory", cmd[0])
    return {"proc": cmd[0]}


def sleep(sec):
    clk.t += sec


class Log:
    def __init__(self):
        self.warned = []

    def warning(self, m):
        self.warned.append(m)


log = Log()
proc = popen_retry_missing_binary(popen, ["claude", "-p"], resolve=lambda: next(resolved, "/opt/homebrew/bin/claude"),
                                  retry_sec=120, interval=3, log=log, sleep=sleep, clock=clk)
check(proc == {"proc": "/opt/homebrew/bin/claude"}, f"third attempt succeeded with re-resolved path ({proc})")
check(len(calls) == 3 and calls[0][0] == "claude" and calls[2][0] == "/opt/homebrew/bin/claude", f"cmd[0] re-resolved: {[c[0] for c in calls]}")
check(len(log.warned) == 1 and "missing" in log.warned[0], f"warned exactly once ({len(log.warned)})")
check(clk.t == 6, f"slept 2×3s = {clk.t}s")

clk = Clock(0.0)
n = [0]


def always_missing(cmd):
    n[0] += 1
    raise FileNotFoundError(2, "No such file", cmd[0])


try:
    popen_retry_missing_binary(always_missing, ["claude"], retry_sec=10, interval=3, sleep=sleep, clock=clk)
    check(False, "should have raised after the deadline")
except FileNotFoundError:
    check(True, f"raised after deadline ({n[0]} attempts over {clk.t}s)")
check(n[0] == 5, f"attempts bounded by retry_sec/interval (+1): {n[0]}")

# 설치 중(extend_while True)에는 기한을 max_sec 까지 늘린다 (2026-11-17)
clk_e = Clock(0.0)
busy_until = [20.0]
calls_e = [0]
def popen_until_20(c):
    calls_e[0] += 1
    if clk_e.t < 20.0:
        raise FileNotFoundError(2, "No such file or directory", c[0])
    return {"ok": clk_e.t}
def sleep_e(sec):
    clk_e.t += sec
res = popen_retry_missing_binary(popen_until_20, ["claude"], retry_sec=6, interval=3, max_sec=60,
                                 extend_while=lambda: clk_e.t < busy_until[0], sleep=sleep_e, clock=clk_e, log=log)
check(res == {"ok": 21.0}, f"kept waiting past 6s while the install ran, succeeded at t={res}")
check(any("install in progress" in w for w in log.warned), "logged the extension once")
clk_e.t = 0.0
try:
    popen_retry_missing_binary(lambda c: (_ for _ in ()).throw(FileNotFoundError(2, "x", c[0])), ["claude"], retry_sec=6, interval=3,
                               max_sec=30, extend_while=lambda: True, sleep=sleep_e, clock=clk_e)
    check(False, "should have raised at max_sec")
except FileNotFoundError:
    check(30.0 <= clk_e.t <= 33.0, f"install never finished → raised at max_sec ({clk_e.t}s)")
clk_e.t = 0.0
try:
    popen_retry_missing_binary(lambda c: (_ for _ in ()).throw(FileNotFoundError(2, "x", c[0])), ["claude"], retry_sec=6, interval=3,
                               max_sec=60, extend_while=lambda: False, sleep=sleep_e, clock=clk_e)
    check(False, "should have raised at retry_sec")
except FileNotFoundError:
    check(6.0 <= clk_e.t <= 9.0, f"no install running → raised at retry_sec ({clk_e.t}s)")

n[0] = 0
try:
    popen_retry_missing_binary(always_missing, ["claude"], retry_sec=600, interval=3, sleep=sleep, clock=Clock(0.0),
                               should_stop=lambda: True)
    check(False, "should have raised when shutdown requested")
except FileNotFoundError:
    check(n[0] == 1, f"stops retrying on shutdown ({n[0]} attempt)")

try:
    popen_retry_missing_binary(lambda c: (_ for _ in ()).throw(PermissionError("x")), ["claude"], retry_sec=10)
    check(False, "other errors must propagate")
except PermissionError:
    check(True, "other OSError subclasses propagate immediately")

# ── 4. 실행 파일이 '있는데 못 도는' 경우 — npm 이 남긴 글자 파일(Errno 8), 2026-12-05 안형수 대표 맥 85분 정지 ──
print("\n[stub binary: Errno 8 Exec format error]")
import errno as _errno
import time as _time

STUB = "Error: claude native binary not installed.\n\nEither postinstall did not run or the platform package is missing.\n"

def fresh_updater():
    u = AutoUpdater()
    u._claude_policy = CliUpdatePolicy(boot_grace_sec=0)
    return u

with tempfile.TemporaryDirectory() as td:
    env = {"PATH": td}
    stub = Path(td) / "claude"
    stub.write_text(STUB); stub.chmod(0o755)          # 셔뱅 없는 글자 파일 + 실행 권한 = 그날의 bin/claude.exe
    u = fresh_updater()
    try:
        v = u._claude_version(env)
        check(v == "", "stub file → _claude_version returns '' instead of raising OSError")
    except OSError as e:
        check(False, f"stub file must not raise out of _claude_version ({e})")
    check(u._claude_exec_errno == _errno.ENOEXEC, f"errno remembered as ENOEXEC (got {u._claude_exec_errno})")
    check(u._claude_present(env) == str(stub), "stub is 'present' — this is why the Errno 2 path never saw it")

    repairs = []
    u._repair_claude_cli = lambda _e, reason: repairs.append(reason)
    u._latest_claude_version = lambda _e: (_ for _ in ()).throw(AssertionError("must not look for updates while broken"))
    u._update_claude_cli(env)
    check(repairs == [] and u._claude_broken_seen == 1, "first sighting of a non-runnable binary → counted, no repair yet")
    u._update_claude_cli(env)
    u._update_claude_cli(env)
    check(repairs == [] and u._claude_broken_seen == 3,
          "seen again within BROKEN_MIN_AGE (kicked checks come 20s apart) → still no repair: it may be someone's install mid-way")
    u._claude_broken_since -= u.BROKEN_MIN_AGE + 1      # 처음 본 지 1분이 지났다
    u._update_claude_cli(env)
    check(len(repairs) == 1 and "Errno 8" in repairs[0], f"still a stub after the minimum watch → repair, reason names Errno 8: {repairs[-1:]}")

    # 실행 확인이 제시간에 안 끝나면 '모름' — 깨짐으로 세지 않고, 예외로도 안 나간다(codex 점검이 이어서 돈다)
    u3 = fresh_updater()
    u3._claude_version = lambda _e, path="claude": (_ for _ in ()).throw(_sp.TimeoutExpired("claude", 10))
    u3._repair_claude_cli = lambda _e, reason: repairs.append("timeout-must-not-repair")
    try:
        u3._update_claude_cli(env); u3._update_claude_cli(env); u3._update_claude_cli(env)
        check(u3._claude_broken_seen == 0 and "timeout-must-not-repair" not in repairs,
              "`claude --version` timing out (busy machine) is not counted as broken and does not raise")
    except Exception as e:
        check(False, f"timeout leaked out of _update_claude_cli: {e!r}")

    # 멀쩡해지면 카운터가 풀리고, repair_only 점검은 새 버전을 찾지 않는다
    stub.write_text("#!/bin/sh\necho \"9.9.9 (Claude Code)\"\n")
    u2 = fresh_updater()
    u2._claude_broken_seen = 1
    u2._latest_claude_version = lambda _e: (_ for _ in ()).throw(AssertionError("repair_only must not query npm"))
    u2._update_claude_cli(env, repair_only=True)
    check(u2._claude_broken_seen == 0, "healthy binary resets the broken counter; repair_only stops before the update check")

# 업데이트 직후 실행 파일이 글자 파일로 남는 그날의 순서: npm rc 0 → 실행 확인 실패 → 깨끗한 재설치 1회
print("\n[update leaves a stub → clean reinstall in the same check]")
def scripted_updater(versions, clean_result):
    u = fresh_updater()
    seq = list(versions)
    u._claude_version = lambda _e, path="claude": seq.pop(0)
    u._latest_claude_version = lambda _e: "2.1.337"
    u._foreign_install = lambda _e: (False, "")
    u._remove_stray_platform_packages = lambda _e: []
    u._npm_install_claude = lambda _e, latest: (True, "")
    u._claude_present = lambda _e: "/x/bin/claude"
    calls = []
    def clean(_e, latest):
        calls.append(latest)
        return clean_result
    u._clean_reinstall_claude = clean
    return u, calls

_cmd_before = _g.CLAUDE_CMD
try:
    u, calls = scripted_updater(["2.1.336", ""], "2.1.337")
    u._update_claude_cli({})
    check(calls == ["2.1.337"], "broken right after the install → clean reinstall runs in the same check (no 85-minute wait)")
    check(u._claude_policy._fail is None and u._claude_broken_seen == 0, "clean reinstall worked → no failure recorded")

    u, calls = scripted_updater(["2.1.336", ""], "")
    u._update_claude_cli({})
    check(calls == ["2.1.337"] and u._claude_broken_seen == 2,
          "clean reinstall failed too (network still down) → next check repairs at once, without waiting for two sightings")
    check(u._claude_policy.decide_repair()[0], "…and the repair back-off has not been spent by the update path")

    # npm 자체가 실패했는데 실행 파일이 못 도는 채로 남은 경우
    u, calls = scripted_updater(["2.1.336", ""], "")
    u._npm_install_claude = lambda _e, latest: (False, "npm error code 1: network")
    u._update_claude_cli({})
    check(calls == [] and u._claude_broken_seen == 2, "failed npm install that leaves the binary unusable → repair on the next check")
    u, calls = scripted_updater(["2.1.336", "2.1.336"], "")
    u._npm_install_claude = lambda _e, latest: (False, "npm error code 1: network")
    u._update_claude_cli({})
    check(u._claude_broken_seen == 0, "failed npm install that rolled back to a working binary → nothing to repair")
finally:
    _g.CLAUDE_CMD = _cmd_before

# 우리 설치 직후 깨진 것을 직접 확인한 경우 — 다음 점검은 관측 시간을 기다리지 않는다
with tempfile.TemporaryDirectory() as td:
    stub = Path(td) / "claude"; stub.write_text(STUB); stub.chmod(0o755)
    u = fresh_updater()
    u._claude_broken_seen, u._claude_broken_confirmed = 2, True
    repairs = []
    u._repair_claude_cli = lambda _e, reason: repairs.append(reason)
    u._update_claude_cli({"PATH": td})
    check(len(repairs) == 1, "stub confirmed right after our own install → the very next check repairs (no extra minute)")

# 다른 npm 이 claude-code 를 깔고 있는 중이면 끼어들지 않는다 (사람 · CLI 자체 갱신 · 같은 맥의 다른 계정 데몬)
print("\n[another npm is installing → wait, bounded]")
u = fresh_updater()
u._foreign_install = lambda _e: (False, "")
u._latest_claude_version = lambda _e: "2.1.337"
cleaned = []
u._clean_reinstall_claude = lambda _e, latest: cleaned.append(latest) or "2.1.337"
u._claude_present = lambda _e: None
u._other_npm_running = lambda: True
u._repair_claude_cli({}, "binary missing (Errno 2)")
u._repair_claude_cli({}, "binary missing (Errno 2)")
check(cleaned == [] and u._claude_policy._repair_at is None, "another npm running → our repair waits (nothing removed, back-off untouched)")
u._npm_busy_since -= u._install_timeout() + 1
u._repair_claude_cli({}, "binary missing (Errno 2)")
check(cleaned == ["2.1.337"], "…but only up to the install limit — a stuck npm does not block the repair forever")
u = fresh_updater()
check(u._other_npm_running() in (True, False), "_other_npm_running answers without raising on this machine")
import re as _re
for line, want in (("node /opt/homebrew/bin/npm install -g @anthropic-ai/claude-code@2.1.337 --no-audit", True),
                   ("npm i -g @anthropic-ai/claude-code", True),
                   ("npm rm -g @anthropic-ai/claude-code @anthropic-ai/claude-code-darwin-arm64", True),
                   ("/opt/homebrew/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe -p hi", False),
                   ("npm exec @anthropic-ai/claude-code", False),
                   ("npm install -g @openai/codex", False)):
    check(bool(_re.search(AutoUpdater._NPM_CLAUDE_RE, line)) is want, f"npm pattern {'matches' if want else 'ignores'}: {line[:60]}")

# 깨끗한 재설치는 지우는 단계부터 '설치 중' — 그 사이 시작한 턴이 기다린다
print("\n[clean reinstall marks install-in-flight from the removal step]")
with tempfile.TemporaryDirectory() as td:
    u = fresh_updater()
    u._npm_root = lambda _e: td
    u._claude_present = lambda _e: None
    seen_flags = []
    def _fake_run(cmd, **kw):
        if cmd[:1] == ["npm"]:
            seen_flags.append((cmd[1], _g.cli_install_inflight))
        return _sp.CompletedProcess(cmd, 0, "", "")
    _sp.run = _fake_run
    try:
        u._clean_reinstall_claude({"PATH": td}, "2.1.337")
    finally:
        _sp.run = _real_run
    check([c for c, _ in seen_flags if c in ("rm", "install")] == ["rm", "install"] and all(f for _, f in seen_flags),
          f"cli_install_inflight is up during npm rm and npm install ({seen_flags})")
    check(_g.cli_install_inflight is False, "…and down again afterwards")

# 다른 OS 계정이 깐 전역 설치 — 이 계정은 못 쓴다
print("\n[install owned by another account]")
with tempfile.TemporaryDirectory() as td:
    root = Path(td) / "lib" / "node_modules"
    scope = root / "@anthropic-ai"
    scope.mkdir(parents=True)
    u = fresh_updater()
    u._npm_root = lambda _e: str(root)
    check(u._foreign_install({}) == (False, ""), "writable global root → ours")
    if os.geteuid() != 0:
        scope.chmod(0o555)
        try:
            foreign, owner = u._foreign_install({})
            check(foreign and owner, f"read-only @anthropic-ai → foreign install, owner named ({owner})")
            cleaned = []
            u._clean_reinstall_claude = lambda _e, latest: cleaned.append(latest) or ""
            u._latest_claude_version = lambda _e: "2.1.337"
            u._repair_claude_cli({}, "binary at /x not runnable (Errno 8 Exec format error)")
            check(cleaned == [] and u._claude_policy._repair_at is None,
                  "repair is not attempted on someone else's install (no npm rm, back-off untouched)")
            logged = u._foreign_logged_at
            u._repair_claude_cli({}, "again")
            check(u._foreign_logged_at == logged, "the 'cannot repair from this account' error is logged once per 30 minutes")
            # 업데이트도 시도하지 않는다
            u._claude_version = lambda _e, path="claude": "2.1.336"
            installs = []
            u._npm_install_claude = lambda _e, latest: installs.append(latest) or (True, "")
            u._update_claude_cli({})
            check(installs == [], "update is left to the owning account's daemon")
        finally:
            scope.chmod(0o755)
    if os.geteuid() != 0:
        bare = Path(td) / "bare" / "node_modules"      # @anthropic-ai 가 (주인 쪽 재설치 중이라) 잠깐 없는 순간
        bare.mkdir(parents=True); bare.chmod(0o555)
        try:
            u._npm_root = lambda _e: str(bare)
            check(u._foreign_install({})[0], "scope folder absent but the global root itself is read-only → still foreign")
        finally:
            bare.chmod(0o755)
    u._npm_root = lambda _e: str(Path(td) / "nope")
    check(u._foreign_install({}) == (False, ""), "no global root yet → not judged foreign (npm decides)")
    u._npm_root = lambda _e: ""
    check(u._foreign_install({}) == (False, ""), "npm root unknown → not judged foreign")

# 턴 쪽: Errno 8 도 기다렸다 다시 시도하고, 실패할 때마다 업데이터를 깨운다
print("\n[popen retry: Errno 8 · kick]")
def enoexec(c):
    raise OSError(_errno.ENOEXEC, "Exec format error", c[0])

def _adv(c):
    def _sleep(sec):
        c.t += sec
    return _sleep

kicks = []
n[0] = 0
def stub_then_ok(c):
    n[0] += 1
    if n[0] < 4:
        enoexec(c)
    return "PROC"
clk4 = Clock(0.0)
res = popen_retry_missing_binary(stub_then_ok, ["claude"], retry_sec=30, interval=3,
                                 sleep=_adv(clk4), clock=clk4, on_broken=lambda: kicks.append(clk4.t))
check(res == "PROC" and n[0] == 4, f"Errno 8 is retried until the binary runs ({n[0]} attempts)")
check(len(kicks) == 3, f"each failed attempt kicks the updater ({len(kicks)} kicks)")

clk5 = Clock(0.0)
try:
    popen_retry_missing_binary(enoexec, ["claude"], retry_sec=9, interval=3, sleep=_adv(clk5), clock=clk5,
                               on_broken=lambda: (_ for _ in ()).throw(RuntimeError("kick failed")))
    check(False, "should have raised at retry_sec")
except OSError as e:
    check(e.errno == _errno.ENOEXEC and 9.0 <= clk5.t <= 12.0, f"still a stub at the deadline → the Errno 8 is raised ({clk5.t}s); a failing kick is ignored")

clk6 = Clock(0.0)
def stub_until_40(c):
    if clk6.t < 40:
        enoexec(c)
    return "PROC"
res = popen_retry_missing_binary(stub_until_40, ["claude"], retry_sec=6, interval=3, max_sec=120,
                                 sleep=_adv(clk6), clock=clk6, extend_while=lambda: True)
check(res == "PROC", f"repair in progress → the turn waits past retry_sec for a stub too ({clk6.t}s)")

try:
    popen_retry_missing_binary(lambda c: (_ for _ in ()).throw(OSError(_errno.EACCES, "Permission denied", c[0])), ["claude"], retry_sec=10)
    check(False, "EACCES must propagate")
except OSError as e:
    check(e.errno == _errno.EACCES, "errors that waiting cannot fix (EACCES) still propagate immediately")

# 업데이터: 점검 사이에 깨우면 CLI 만 당겨 본다 (간격 제한)
print("\n[updater kick between checks]")
u = fresh_updater()
u.CHECK_INTERVAL = 0.5
seen = []
u._update_claude_cli = lambda _e, repair_only=False: seen.append(repair_only)
_g.cli_check_kick.set()
t0 = _time.monotonic()
u._sleep_until_next_check()
check(seen == [True], f"a kick runs one repair-only CLI check ({seen})")
check(not _g.cli_check_kick.is_set(), "kick flag cleared")
check(_time.monotonic() - t0 >= 0.45, "…and the sleep still lasts until the next regular check")
seen.clear()
u._last_kick_check = _time.monotonic()      # 방금 봤다 — 20초 안의 깨움은 건너뛴다
_g.cli_check_kick.set()
u._sleep_until_next_check()
check(seen == [], "kicks inside KICK_MIN_INTERVAL are dropped (no check per retry)")
seen.clear()
u._last_kick_check = 0.0
u._update_claude_cli = lambda _e, repair_only=False: (_ for _ in ()).throw(RuntimeError("boom"))
_g.cli_check_kick.set()
try:
    u._sleep_until_next_check()
    check(True, "an exception inside the kicked check does not kill the updater loop")
except Exception as e:
    check(False, f"kicked check leaked an exception: {e}")
_g.cli_check_kick.clear()

print()
if FAILS:
    print(f"FAILED {len(FAILS)}: {FAILS}")
    sys.exit(1)
print("all passed")
