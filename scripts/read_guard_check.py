#!/usr/bin/env python3
"""읽기 막이 점검 — 방마다 막을 폴더의 무엇이 열리고 막히는지 실제로 열어 보고 표로 보여 준다. 아무것도 바꾸지 않는다.

    python3 scripts/read_guard_check.py [--conf 시험할_read_guard.json] [--config-dir ~/.claude-daemon] 방 [방 …]
    예) python3 scripts/read_guard_check.py --conf /tmp/new.json branch:1713 branch:1717 kanban:12

--conf 를 주면 지금 켜진 설정은 그대로 두고 그 파일을 기준으로 본다(회사 맥에 두기 전에 확인). 방은 모두 「직원이 들어온 방」으로 친다.
표: 열림 = 읽을 수 있음 · 막힘 = 못 읽음 · 일부 = 폴더는 닫혔고 안의 일부만 열림. 파일 내용은 출력하지 않는다.
끝값: 0 정상 · 1 표에 적은 폴더가 없거나 안 열림(그 방의 일이 멈춘다) · 2 막이가 서지 않음
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("rooms", nargs="+")
ap.add_argument("--conf")
ap.add_argument("--config-dir", default="~/.claude-daemon")
ap.add_argument("--cwd", action="append", default=[], metavar="방=폴더", help="서버에 묻지 않고 그 방이 도는 폴더를 정한다")
a = ap.parse_args()
sys.argv = [sys.argv[0], "--config-dir", os.path.expanduser(a.config_dir)]   # daemon.globals 가 읽는다
import queue  # noqa: E402,F401
import logging.handlers  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parent))
from daemon import read_guard as rg  # noqa: E402

live = rg._dir()
cwds = dict(c.split("=", 1) for c in a.cwd)
if len(cwds) < len(a.rooms):
    from daemon.config import load_config
    from daemon.supabase import get_project_dir
    load_config()


def folder_of(room: str) -> str:
    if room in cwds:
        return cwds[room]
    kind, _, num = room.partition(":")
    if kind == "branch":
        from daemon.branches import fetch_branch
        found = fetch_branch(int(num))
        if not found:
            raise SystemExit(f"{room}: 서버에서 방을 찾지 못했습니다")
        if found.get("directory"):
            return found["directory"]
    return get_project_dir(room)


work = Path(tempfile.mkdtemp(prefix="read-guard-check-"))
conf = json.loads(Path(os.path.expanduser(a.conf) if a.conf else live / "read_guard.json").read_text(encoding="utf-8"))
conf["rooms"] = a.rooms
(work / "read_guard.json").write_text(json.dumps(conf, ensure_ascii=False), encoding="utf-8")
rg._dir = lambda: work
bad = 0


def opens(rules: str, path: str) -> bool:
    cmd = ["/bin/ls", path] if os.path.isdir(path) else ["/usr/bin/head", "-c", "1", path]
    return subprocess.run([rg.SANDBOX_EXEC, "-f", rules, *cmd], capture_output=True, timeout=30).returncode == 0


for room in a.rooms:
    cwd = folder_of(room)
    print(f"\n■ {room} — 도는 폴더 {cwd}")
    if room in (conf.get("open_rooms") or []):
        print("  막지 않는 방(open_rooms)")
        continue
    try:
        rules = rg.prepare(room, cwd)
        allow, listed = rg.allowed(rg.load(), room)
    except rg.ReadGuardError as e:
        print(f"  막이가 서지 않음: {e}")
        bad = 2
        continue
    if not listed:
        print("  allow 표에 이 방의 줄이 없음")
    for p in conf["private"]:
        full = os.path.expanduser(p)
        inside = sorted(os.listdir(full))
        got = [n for n in inside if opens(rules, os.path.join(full, n))]
        state = "열림" if opens(rules, full) else "일부" if got else "막힘"
        print(f"  {state}  {p}" + (f"  → 열리는 것 {len(got)}/{len(inside)}: {', '.join(got)}" if state == "일부" else ""))
    for p in dict.fromkeys(allow):
        full = os.path.expanduser(p)
        why = "없음" if not os.path.exists(full) else "안 열림" if not opens(rules, full) else ""
        if why:
            print(f"  ⚠️ 표에 적었는데 {why}: {p}")
            bad = max(bad, 1)
sys.exit(bad)
