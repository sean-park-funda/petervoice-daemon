#!/usr/bin/env python3
"""구독이 끝난 계정 자리에서 다른 자리로 옮겨 같은 턴을 다시 돌리는지 (2026-12-26 해지 계정 사고 — 턴 4번 실패).

실행: python3 scripts/test_plan_ended_switch.py   (네트워크 없음 · 임시 폴더의 config.json 과 가짜 CLI · 가짜 훅)
가짜 CLI 는 CLAUDE_CONFIG_DIR 로 자리를 가려, 끝난 자리면 실제 CLI 2.1.358 의 오류 result 를 낸다.
"""
import json
import queue  # noqa: F401  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from daemon import limits  # noqa: E402
from daemon import claude_runner as cr  # noqa: E402

FAILS = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  {detail!r}"))
    if not cond:
        FAILS.append(label)


PERSONAL = ("Claude Code can't use your Claude subscription, usually because your plan has ended or a payment is past due "
            "· Pay or renew at https://claude.ai/settings/billing (if you just paid, try again shortly)")
ORG = ("Claude Code can't use your Claude subscription, usually because your organization's payment is past due, its plan has "
       "ended, or you don't have a seat that includes Claude Code · Ask an owner of your organization")
NOT_IN_PLAN = "Claude Code isn't included in your plan · Upgrade to Pro to keep going: https://claude.ai/upgrade"

print("[문구]")
for t in (PERSONAL, ORG, NOT_IN_PLAN):
    check(f"구독 끝남: {t[:46]}…", limits.is_plan_ended_error(t))
    check("  한도 · 인증 만료로는 읽지 않는다", limits.detect_usage_limit(t) is None and not cr._text_signals_auth_expired(t))
for t in ("You've hit your weekly limit · resets Oct 31, 3am (UTC)", "Failed to authenticate: OAuth session expired", "", None,
          "Your plan has ended up being longer than expected"):
    check(f"아님: {str(t)[:40]!r}", not limits.is_plan_ended_error(t))

_td = tempfile.TemporaryDirectory(prefix="pv-plan-ended-")   # 끝나면 지워진다
tmp = Path(_td.name)
cfg_path, hook_log, spawn_log = tmp / "config.json", tmp / "hook.log", tmp / "spawn.log"

fake_cli = tmp / "claude"
fake_cli.write_text(f'''#!{sys.executable}
import json, os, sys
seat = os.path.basename(os.environ.get("CLAUDE_CONFIG_DIR", ""))
open({str(spawn_log)!r}, "a").write(seat + "\\n")
out = lambda e: print(json.dumps(e), flush=True)
mode = open({str(tmp / "mode")!r}).read().strip()
out({{"type": "system", "subtype": "init", "session_id": "s-" + seat}})
if seat == "ended":
    if mode == "stderr":
        sys.stderr.write({PERSONAL!r}); sys.exit(1)
    out({{"type": "assistant", "message": {{"model": "<synthetic>", "content": [{{"type": "text", "text": {PERSONAL!r}}}]}}, "session_id": "s-ended"}})
    out({{"type": "result", "subtype": "success", "is_error": True, "result": {PERSONAL!r}, "session_id": "s-ended"}})
    sys.exit(1)
out({{"type": "assistant", "message": {{"model": "m", "content": [{{"type": "text", "text": "OK from " + seat}}]}}, "session_id": "s-" + seat}})
out({{"type": "result", "subtype": "success", "is_error": False, "result": "OK from " + seat, "session_id": "s-" + seat}})
''')
fake_cli.chmod(0o755)
hook = tmp / "hook.py"
hook.write_text(f'''import json, sys
open({str(hook_log)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
p = {str(cfg_path)!r}
c = json.load(open(p))
if c.get("next"):
    c["claude_seat"] = c["next"]
    json.dump(c, open(p, "w"))
''')

SEATS = {"ended": {"config_dir": str(tmp / "ended")}, "good": {"config_dir": str(tmp / "good")}}
said = []
limits.DAEMON_DIR = str(tmp)
limits.ensure_agents_md_ignored = lambda d: None
cr.CLAUDE_CMD = str(fake_cli)
cr.api_request = lambda k, m, p, body=None, timeout=30, **kw: (said.append(body["text"]) if p == "/api/bot/reply" else None) or {}
cr._fetch_project_settings = lambda p: {}
cr.build_project_prompt = lambda p: "sys"
cr.get_project_dir = lambda p: str(tmp)
cr.update_session_by_key = lambda *a, **k: None
cr.reset_session = lambda *a, **k: None
cr.get_session_id = lambda p: None
cr.resolve_user_id = lambda: None
cr.record_cap_hit = lambda *a, **k: None
cr.config["api_key"] = "k"
cr.g.claude_semaphore = threading.Semaphore(2)


def turn(mode, config):
    for p in (hook_log, spawn_log):
        p.write_text("")
    (tmp / "mode").write_text(mode)
    cfg_path.write_text(json.dumps(config))
    limits._seat_state.update(mtime=None)
    limits._seat_hook_last.clear()
    said.clear()
    r = cr.run_claude("안녕", "zz_plan_ended_test")
    return r[0], spawn_log.read_text().split(), hook_log.read_text().strip()


HOOK = f"{sys.executable} {hook}"
base = {"claude_seat": "ended", "claude_seats": SEATS, "claude_seat_limit_hook": HOOK}

print("[한 턴]")
for mode in ("result", "stderr"):
    text, spawns, hooks = turn(mode, {**base, "next": "good"})
    check(f"{mode}: 옮긴 자리에서 같은 턴이 답한다", text == "OK from good" and spawns == ["ended", "good"], (text, spawns))
    check(f"{mode}: 훅에 --plan-ended 를 붙여 한 번 부른다", hooks == "--limited-seat ended --plan-ended", hooks)
    check(f"{mode}: 채팅에 「구독 끝남」 안내 한 줄", any("구독 끝남 — 자리 ended → good" in s for s in said), said)
text, spawns, hooks = turn("result", base)
check("갈 곳 없음: 한 번만 띄우고 결제 안내 원문이 나간다", text.strip() == PERSONAL and spawns == ["ended"], (text, spawns))
text, spawns, hooks = turn("result", {"claude_seat": "ended", "claude_seats": SEATS})
check("훅 없는 맥(고객): 지금과 같다", text.strip() == PERSONAL and spawns == ["ended"] and hooks == "", (text, spawns, hooks))
text, spawns, hooks = turn("result", {**base, "claude_seat": "good"})
check("평소 자리: 훅을 부르지 않는다", text == "OK from good" and hooks == "", (text, hooks))

print("\nFAILS:", len(FAILS))
sys.exit(1 if FAILS else 0)
