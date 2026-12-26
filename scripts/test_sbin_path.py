#!/usr/bin/env python3
"""에이전트 CLI 를 띄우는 env 의 PATH 끝에 /usr/sbin · /sbin 을 채우는지 (2026-12-25 · evolution D-20261225-1).

옛 설치 plist 는 데몬 PATH 에 둘이 없어 도구 셸에서 md5 · lsof · sysctl · mount · ping · ifconfig 가 command not found 였다.
실행: python3 scripts/test_sbin_path.py
"""
import os
import re
import subprocess
import sys
from pathlib import Path

# 표준 라이브러리 queue/logging 을 먼저 올린다 — scripts/daemon/queue.py 가 sys.path 앞에 오면 urllib3 가 그걸 집어 import 가 깨진다
import queue  # noqa: F401,E402
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

from daemon import limits  # noqa: E402
from daemon.limits import add_sbin_path, build_claude_env  # noqa: E402

fails = 0
OLD = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"                       # 옛 설치 plist 의 PATH
NEW = "/Users/x/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"   # 지금 설치 스크립트가 넣는 PATH
TOOLS = ("md5", "sysctl", "lsof", "mount", "ping", "ifconfig")


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


def found(path):
    """그 PATH 의 zsh 가 이름만으로 찾는 도구들."""
    out = subprocess.run(["/bin/zsh", "-f", "-c", "for c in " + " ".join(TOOLS) + "; do command -v $c >/dev/null && echo $c; done"],
                         env={"PATH": path, "HOME": os.environ.get("HOME", "/")}, capture_output=True, text=True, timeout=20).stdout
    return tuple(out.split())


keep = limits.sys.platform
try:
    limits.sys.platform = "darwin"
    check("old plist PATH: both are appended at the end, in order", add_sbin_path({"PATH": OLD})["PATH"] == OLD + ":/usr/sbin:/sbin")
    check("what was already there keeps its order (nothing found before changes)", add_sbin_path({"PATH": OLD})["PATH"].split(":")[:4] == OLD.split(":"))
    check("current install PATH: unchanged", add_sbin_path({"PATH": NEW})["PATH"] == NEW)
    check("only one missing: only that one is added", add_sbin_path({"PATH": "/usr/bin:/usr/sbin:/bin"})["PATH"] == "/usr/bin:/usr/sbin:/bin:/sbin")
    check("twice is the same as once", add_sbin_path(add_sbin_path({"PATH": OLD}))["PATH"] == OLD + ":/usr/sbin:/sbin")
    check("no PATH: none is invented", "PATH" not in add_sbin_path({"LANG": "C"}))
    check("empty PATH: left empty (an empty entry would mean the current folder)", add_sbin_path({"PATH": ""})["PATH"] == "")
    check("other keys are untouched and the same dict comes back", (lambda e: add_sbin_path(e) is e and e["LANG"] == "C")({"PATH": OLD, "LANG": "C"}))
    limits.sys.platform = "linux"
    check("not macOS (cloud host): unchanged", add_sbin_path({"PATH": OLD})["PATH"] == OLD)
finally:
    limits.sys.platform = keep

keep_path = os.environ.get("PATH")
try:
    os.environ["PATH"] = OLD
    env = build_claude_env({}, None)
    want = OLD + ":/usr/sbin:/sbin" if sys.platform == "darwin" else OLD
    check("claude env built from an old-plist daemon carries both", env.get("PATH") == want, env.get("PATH"))
finally:
    if keep_path is None:
        os.environ.pop("PATH", None)
    else:
        os.environ["PATH"] = keep_path

if sys.platform == "darwin":   # 실제 셸로: 옛 PATH 에서는 여섯 모두 못 찾고, 채운 PATH 에서는 여섯 모두 찾는다
    before, after = found(OLD), found(add_sbin_path({"PATH": OLD})["PATH"])
    check("real shell, old PATH: none of the six is found (the problem)", before == (), before)
    check("real shell, filled PATH: all six are found", after == TOOLS, after)

# 실행 지점: 도구 셸을 여는 에이전트 CLI 를 띄우는 곳은 모두 지난다(소스로 본다 — 부르는 줄이 그 env 를 만든 바로 뒤에 있는지)
src = (ROOT / "daemon" / "claude_runner.py").read_text()
check("codex env goes through it, and that env is the one handed to the CLI",
      re.search(r"codex_env = add_sbin_path\(\{\s*\*\*os\.environ", src) is not None and src.count("codex_env = ") == 1 and "env=codex_env," in src)
check("gemini env goes through it, and that env is the one handed to the CLI",
      re.search(r"gemini_env\.update\(\{[^}]*\}\)\n\s*add_sbin_path\(gemini_env\)", src) is not None and src.count("gemini_env = ") == 1 and "env=gemini_env," in src)
check("claude env goes through it", re.search(r'env\["LANG"\] = "en_US\.UTF-8"\n    add_sbin_path\(env\)', (ROOT / "daemon" / "limits.py").read_text()) is not None)
summon = (ROOT / "daemon" / "summon.py").read_text()
check("summoned expert env goes through it after the secrets are merged",
      re.search(r"env\[k\] = v\n    add_sbin_path\(env\)", summon) is not None and summon.count("env=env") == 1)

# 인계선: 데몬에서 부모 환경을 복사해 자식 env 를 만드는 곳. 수가 달라지면 새 실행 지점이 생긴 것이다 —
# 도구 셸을 여는 에이전트 CLI 면 add_sbin_path 를 지나게 하고, 아니면(인증 · 사용량 · 빌드) 그대로 두고, 아래 표를 고친다.
KNOWN = {"claude_runner.py": 3,   # 인증 프로브(도구 없음) · codex(지남) · gemini(지남)
         "limits.py": 1,          # build_claude_env(지남)
         "summon.py": 1,          # 소환 전문가(지남)
         "heartbeat.py": 1,       # claude -p /usage 폴백(도구 없음)
         "relogin.py": 3,         # auth status · login(도구 없음)
         "site_manager.py": 1,    # 사이트 빌드(에이전트 아님)
         "team.py": 1}            # 에이전트 아님
COPY = re.compile(r'os\.environ\.copy\(\)|dict\(os\.environ\)|os\.environ\.items\(\)|\*\*os\.environ|__import__\("os"\)\.environ|env=os\.environ')
seen = {p.name: len(COPY.findall(p.read_text())) for p in sorted((ROOT / "daemon").glob("*.py"))}
seen = {k: v for k, v in seen.items() if v}
check("no new place builds a child env from the daemon's own (see the table above this line)", seen == KNOWN, seen)

print("\nFAILS:", fails)
sys.exit(1 if fails else 0)
