#!/usr/bin/env python3
"""자기 폴더 없이 프로젝트 폴더에서 돌던 방에 전용 폴더를 준다 — 하던 대화는 그대로 이어진다.

    python3 scripts/room_folder.py [--config-dir ~/.claude-daemon] [--name 영문이름] [--apply] 1717

새 브랜치는 데몬이 폴더를 저절로 주지만(2026-10-29), 그 전에 만든 방은 파일이 프로젝트 폴더에 있어 건드리지 않는다. 그런 방에
회사 직원을 초대하려면 폴더가 있어야 한다: 문서탭이 열리고, 읽기 막이가 그 방의 자리를 알아본다.
하는 일: ① <부모 폴더>/branches/<번호>-<영문이름> 을 만든다 ② 하던 대화의 기록을 새 폴더 자리로 복사한다(CLI 는 폴더마다 기록을
따로 찾는다) ③ 서버에 그 폴더를 적는다. 자료 파일은 옮기지 않는다 — 담당 프롬프트에 `docs/…` 처럼 짧게 적은 경로가 있으면 전체 경로로 고친다.
--apply 가 없으면 무엇을 할지만 보여 준다. 폴더는 한 번 정하면 바꿀 수 없다(서버가 막는다). 클로드 엔진 방만 된다.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("branch", type=int)
ap.add_argument("--name", default="")
ap.add_argument("--config-dir", default="~/.claude-daemon")
ap.add_argument("--apply", action="store_true")
a = ap.parse_args()
sys.argv = [sys.argv[0], "--config-dir", os.path.expanduser(a.config_dir)]   # daemon.globals 가 읽는다
import queue  # noqa: E402,F401
import logging.handlers  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parent))
from daemon import read_guard as rg  # noqa: E402
from daemon.api import api_request  # noqa: E402
from daemon.branches import branch_folder_slug, fetch_branch  # noqa: E402
from daemon.config import load_config  # noqa: E402
from daemon.globals import SESSIONS_PATH, config  # noqa: E402
from daemon.supabase import _fetch_project_settings, get_project_dir  # noqa: E402

load_config()
room = fetch_branch(a.branch)
if not room:
    raise SystemExit(f"#{a.branch}: 서버에서 방을 찾지 못했습니다")
if room.get("directory"):
    raise SystemExit(f"#{a.branch}: 이미 폴더가 있습니다 — {room['directory']}")
if (room.get("engine") or "claude") != "claude":
    raise SystemExit(f"#{a.branch}: 클로드 엔진 방만 됩니다 (지금 {room['engine']})")
now = get_project_dir(f"branch:{a.branch}")
base = ((fetch_branch(int(room["parent_branch_id"])) or {}).get("directory") if room.get("parent_branch_id") else "") \
    or _fetch_project_settings(room.get("project_id", "")).get("directory") or now
slug = branch_folder_slug(a.name or room.get("title", ""))
new = f"{base.rstrip('/')}/branches/{a.branch}" + (f"-{slug}" if slug else "")
sessions = json.loads(SESSIONS_PATH.read_text()) if SESSIONS_PATH.exists() else {}
ids = {v.get("session_id") for k, v in sessions.items() if k == f"branch:{a.branch}" or k.startswith(f"branch:{a.branch}:")} - {None}
# 자리(계정)마다 가장 최근 것 하나 — 전에 폴더가 바뀐 적이 있으면 같은 대화의 사본이 여러 폴더에 있다
found = [(sorted(Path(root).glob(f"*/{sid}.jsonl"), key=lambda p: p.stat().st_mtime), sid) for root in rg._transcript_roots(None) for sid in sorted(ids)]
logs = [(ps[-1], sid) for ps, sid in found if ps]
print(f"#{a.branch} {room.get('title', '')}\n  지금 도는 폴더  {now}\n  새 폴더         {new}\n  옮겨 갈 대화    {len(logs)}개" + ("" if logs or not ids else "  ⚠️ 하던 대화의 기록을 찾지 못했습니다 — 대화가 새로 시작됩니다"))
if not a.apply:
    raise SystemExit("  (보여 주기만 했습니다. 하려면 --apply)")
if any(time.time() - p.stat().st_mtime < 120 or subprocess.run(["pgrep", "-f", sid], capture_output=True).returncode == 0 for p, sid in logs):
    raise SystemExit("  지금 일하고 있거나 방금까지 일하던 방입니다 — 2분 뒤에 다시 하세요(하는 도중의 글이 빠질 수 있습니다)")
os.makedirs(new, exist_ok=True)


def copy() -> None:
    for p, sid in logs:
        dest = p.parent.parent / rg._slug(rg._real(new))
        dest.mkdir(exist_ok=True)
        mine = dest / p.name
        if mine.exists() and mine.stat().st_size >= p.stat().st_size:
            continue   # 두 번째 복사: 원본이 자라지 않았거나, 새 폴더에서 벌써 대화가 이어졌다 — 덮지 않는다
        shutil.copy2(p, mine)
        if (p.parent / sid).is_dir():   # 큰 도구 결과 · 서브에이전트 기록
            shutil.copytree(p.parent / sid, dest / sid, dirs_exist_ok=True)


copy()
res = api_request(config.get("api_key", ""), "PATCH", "/api/bot/branch", body={"id": a.branch, "directory": new}, timeout=15)
if not res or "error" in res:
    raise SystemExit(f"  서버에 적지 못했습니다 — 바뀐 것 없음(빈 폴더와 기록 사본만 남음): {res}")
copy()   # 그 사이에 이어진 대화까지
print("  끝 — 다음 글부터 새 폴더에서 이어집니다")
