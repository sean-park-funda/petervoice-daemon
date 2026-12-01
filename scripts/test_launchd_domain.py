#!/usr/bin/env python3
"""launchd 영역 고르기 · 기기 포탈 포트 시험 (2026-12-01).

실행: python3 scripts/test_launchd_domain.py   (네트워크 · launchctl 없음, 1초 안팎)
① 화면에 로그인한 계정(고객 맥 · 지금까지의 모든 설치)은 명령과 등록 파일 내용이 **한 글자도 바뀌지 않는다**
② 화면 로그인이 없는 계정은 user/<uid> 영역 + LimitLoadToSessionType=Background
③ 기기 데몬은 서버가 정해 준 포탈 포트를 쓰고, 본기기 · 값이 없으면 3000 그대로.
"""
import os
import plistlib
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="pv-domain-test-")
sys.argv = [sys.argv[0], "--config-dir", _TMP]   # 실제 ~/.claude-daemon 을 건드리지 않는다

import daemon.globals as g  # noqa: E402
from daemon import launchd_domain as ld  # noqa: E402
import daemon.site_manager as sm  # noqa: E402

assert str(g.DAEMON_DIR) == _TMP, g.DAEMON_DIR
FAILS = []
UID = os.getuid()


def check(label, cond):
    print(("  ok   " if cond else "  FAIL ") + label)
    if not cond:
        FAILS.append(label)


class R:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


runs: list[list[str]] = []
gui_rc = 0          # launchctl print gui/<uid> 의 종료값 — 0 이면 화면 로그인 영역이 있다
manager = "Aqua"    # launchctl managername — 이 프로세스의 세션


def fake_run(cmd, *a, **kw):
    runs.append(list(cmd))
    if cmd[:2] == ["launchctl", "managername"]:
        return R(0, manager + "\n")
    if cmd[:2] == ["launchctl", "print"] and cmd[2] == f"gui/{UID}":
        return R(gui_rc)
    return R(0)


ld.subprocess.run = fake_run
sm.subprocess.run = fake_run


def set_gui(present: bool, session: str | None = None):
    global gui_rc, manager
    gui_rc = 0 if present else 125
    manager = session or ("Aqua" if present else "Background")
    ld.reset_cache()
    runs.clear()


# ── ① 영역 고르기 ────────────────────────────────────────────────
print("[영역 고르기]")
set_gui(True)
check("화면 로그인 계정 → gui/<uid>", ld.domain() == f"gui/{UID}" and ld.target("x.y") == f"gui/{UID}/x.y")
d = {"Label": "x", "RunAtLoad": True}
out = ld.with_session(d)
check("화면 로그인 계정의 등록 파일 내용은 그대로(같은 dict · 같은 내용)", out is d and d == {"Label": "x", "RunAtLoad": True})
n = len(runs)
ld.domain(); ld.target("a"); ld.with_session({})
check("판정은 잠깐 기억한다(launchctl 을 매번 부르지 않는다)", len(runs) == n)
set_gui(False)
check("화면 로그인이 없는 계정 → user/<uid>", ld.domain() == f"user/{UID}" and ld.target("x.y") == f"user/{UID}/x.y")
check("그 계정의 등록 파일에는 Background 세션 줄이 들어간다",
      ld.with_session({"Label": "x"}) == {"Label": "x", "LimitLoadToSessionType": "Background"})


# 하나만 아니라고 해서는 「없다」가 되지 않는다 — launchctl 한 번의 일시 오류로 화면 로그인 맥의 등록 파일이 바뀌면 안 된다
set_gui(False, session="Aqua")
check("세션이 Aqua 면 gui 조회가 실패해도 gui", ld.domain() == f"gui/{UID}" and ld.with_session({"a": 1}) == {"a": 1})
set_gui(True, session="Background")
check("gui 영역이 있으면 세션이 Background 여도 gui(ssh 로 띄운 데몬)", ld.domain() == f"gui/{UID}")
set_gui(True)
ld.domain()
gui_rc, manager = 125, ""
check("한 번 본 화면 로그인 영역은 프로세스가 사는 동안 믿는다", ld.domain() == f"gui/{UID}" and ld.with_session({"a": 1}) == {"a": 1})
set_gui(False)
ld.domain()
gui_rc, manager = 0, "Aqua"
check("「없다」는 잠깐만 기억한다(그 안에는 다시 묻지 않는다)", ld.domain() == f"user/{UID}")
ld._no_gui_at[UID] -= 31
check("기억이 지나면 다시 물어 바로잡는다", ld.domain() == f"gui/{UID}")


def boom(*a, **kw):
    raise OSError("no launchctl")


ld.subprocess.run = boom
ld.reset_cache()
check("판정하지 못하면 지금까지의 동작(gui)", ld.domain() == f"gui/{UID}" and ld.with_session({"a": 1}) == {"a": 1})
ld.subprocess.run = fake_run

# ── ② 포탈 포트 ─────────────────────────────────────────────────
print("\n[포탈 포트]")
g.config.clear()
check("기본 3000", sm.home_portal_port() == 3000)
g.config["home_portal_port"] = 3100
check("config 값이 있으면 그것", sm.home_portal_port() == 3100)
bad = []
for v in ("x", 80, 70000, None, 0, "", [3100]):
    g.config["home_portal_port"] = v
    bad.append(sm.home_portal_port())
check("이상한 값은 기본값으로", bad == [3000] * 7)
g.config.clear()

# ── ③ 홈포탈 시작 — 명령과 등록 파일 ─────────────────────────────
print("\n[홈포탈 시작 — 화면 로그인 계정은 지금까지와 같다]")
plist_dir = Path(_TMP) / "LaunchAgents"
plist_dir.mkdir()
sm.PLIST_DIR = plist_dir
sm.SITES_DIR = Path(_TMP) / "sites"
api_calls = []
sm.api_request = lambda key, method, path, body=None, **kw: api_calls.append((method, path, body)) or None
sm._resolve_username = lambda u=None: u or "fixture"
g.config.update({"cloudflare_tunnel_id": "tid", "api_key": "k"})
PLIST = plist_dir / "com.petervoice.home-portal.plist"

set_gui(True)
res = sm.start_home_portal("fixture")
lc = [c for c in runs if c[0] == "launchctl" and c[1] in ("bootout", "bootstrap", "kickstart")]
check("올리는 명령은 gui/<uid> 하나", lc == [["launchctl", "bootstrap", f"gui/{UID}", str(PLIST)]])
pl = plistlib.loads(PLIST.read_bytes())
check("등록 파일 칸은 지금까지와 같은 8개 · 세션 줄 없음",
      sorted(pl) == ["EnvironmentVariables", "KeepAlive", "Label", "ProgramArguments", "RunAtLoad",
                     "StandardErrorPath", "StandardOutPath", "ThrottleInterval"])
check("포트 3000 으로 띄우고 3000 으로 등록한다",
      pl["ProgramArguments"][-2:] == ["--port", "3000"] and api_calls[-1][2]["port"] == 3000 and res["port"] == 3000)
runs.clear()
sm.start_home_portal("fixture")
lc = [c for c in runs if c[0] == "launchctl" and c[1] in ("bootout", "bootstrap")]
check("다시 띄울 때는 내리고 올린다(같은 영역)",
      lc == [["launchctl", "bootout", f"gui/{UID}", str(PLIST)], ["launchctl", "bootstrap", f"gui/{UID}", str(PLIST)]])
runs.clear()
sm.stop_home_portal()
check("내릴 때도 같은 영역", ["launchctl", "bootout", f"gui/{UID}", str(PLIST)] in runs and not PLIST.exists())

print("\n[홈포탈 시작 — 화면 로그인이 없는 기기, 서버가 정한 포트]")
set_gui(False)
g.config["home_portal_port"] = 3100
res = sm.start_home_portal("fixture")
lc = [c for c in runs if c[0] == "launchctl" and c[1] in ("bootout", "bootstrap")]
check("user/<uid> 에 올린다", lc == [["launchctl", "bootstrap", f"user/{UID}", str(PLIST)]])
pl = plistlib.loads(PLIST.read_bytes())
check("등록 파일에 Background 세션 줄 · 포트 3100",
      pl.get("LimitLoadToSessionType") == "Background" and pl["ProgramArguments"][-2:] == ["--port", "3100"])
check("서버에도 3100 으로 등록한다", api_calls[-1][2]["port"] == 3100 and res["port"] == 3100)
runs.clear()
check("서비스 조회도 같은 영역", sm._job_main_pid("com.petervoice.home-portal") is None
      and runs[-1] == ["launchctl", "print", f"user/{UID}/com.petervoice.home-portal"])

print("\n" + ("ALL PASS" if not FAILS else f"FAILED {len(FAILS)}: " + "; ".join(FAILS)))
sys.exit(1 if FAILS else 0)
