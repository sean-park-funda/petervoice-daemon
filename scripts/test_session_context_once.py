#!/usr/bin/env python3
"""인계 메모(「이전 세션 컨텍스트」) 한 번 주입 시험 (2026-12-02).
 - 새 세션의 시스템 프롬프트에 메모가 정확히 한 번 들어간다(2026-05-14 ~ 12-02 에는 두 번 들어갔다)
 - 이어가는 세션 · 데모 · 메모 없음이면 0번
 - _run_claude 가 메모를 다시 붙이지 않는다(붙이는 곳은 build_project_prompt 하나)
실행: python3 scripts/test_session_context_once.py
"""
import ast
import sys
from pathlib import Path

import queue  # noqa: F401,E402  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

from daemon import claude_runner as cr  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


HEAD = "# 이전 세션 컨텍스트"
MEMO = f"{HEAD}\n아래는 인계 메모입니다.\n\n요약 본문 — 결정 3건"

# ── build_project_prompt 가 부르는 바깥 의존을 전부 가짜로 바꾼다(네트워크 · 파일 없음)
state = {"sid": None, "memo": MEMO, "memo_calls": 0}


def fake_memo(project):
    state["memo_calls"] += 1
    return state["memo"]


cr.get_current_task = lambda project: "default"
cr.get_task_description = lambda project, task: ""
cr.build_system_prompt = lambda project, task, desc: "SYS"
cr.fetch_prompt_from_supabase = lambda name, **kw: f"<{name}>"
cr.get_prompt_file = lambda project: None
cr._load_wiki_index = lambda project: "WIKI"
cr.build_connected_services_note = lambda: ""
cr.apply_roster_placeholder = lambda text: text
cr.get_session_id = lambda project, task="default": state["sid"]
cr._build_session_context_prompt = fake_memo

logged = []


class _Log:
    def info(self, msg, *a, **k):
        logged.append(str(msg))

    def __getattr__(self, name):
        return lambda *a, **k: None


cr.logger = _Log()


def build(project="proj-a"):
    state["memo_calls"] = 0
    del logged[:]
    return cr.build_project_prompt(project)


# ── 새 세션: 한 번
out = build()
check("새 세션 — 메모가 정확히 한 번", out.count(HEAD) == 1, f"count={out.count(HEAD)}")
check("새 세션 — 메모 조회도 한 번", state["memo_calls"] == 1, f"calls={state['memo_calls']}")
check("새 세션 — 메모는 프롬프트 맨 끝", out.endswith(MEMO))
check("새 세션 — 주입 로그 한 줄(길이 포함)",
      [m for m in logged if m.startswith("Injecting session context for proj-a")] == [f"Injecting session context for proj-a ({len(MEMO)} chars)"],
      str(logged))

# ── 이어가는 세션: 0번
state["sid"] = "abc-123"
out = build()
check("이어가는 세션 — 메모 없음", HEAD not in out and state["memo_calls"] == 0)
check("이어가는 세션 — 주입 로그 없음", not [m for m in logged if "Injecting session context" in m])

# ── 메모가 없는 새 세션: 0번, 로그 없음
state["sid"] = None
state["memo"] = ""
out = build()
check("메모 없음 — 0번 · 로그 없음", HEAD not in out and not [m for m in logged if "Injecting session context" in m])

# ── 데모: 메모를 찾지도 않는다
state["memo"] = MEMO
out = build("demo_x")
check("데모 — 메모 없음 · 조회 없음", HEAD not in out and state["memo_calls"] == 0)

# ── _run_claude 는 메모를 다시 붙이지 않는다(소스 검사)
src = (ROOT / "daemon" / "claude_runner.py").read_text(encoding="utf-8")
tree = ast.parse(src)
calls = {}
for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_build_session_context_prompt":
            calls.setdefault(fn.name, 0)
            calls[fn.name] += 1
check("_run_claude 안에 메모 주입 호출 없음", "_run_claude" not in calls, str(calls))
check("build_project_prompt 안에 한 번", calls.get("build_project_prompt") == 1, str(calls))
check("주입 로그 줄은 소스에 한 곳", src.count("Injecting session context for") == 1, str(src.count("Injecting session context for")))

print(f"\n{'OK' if not fails else 'FAILED'} — 실패 {fails}")
sys.exit(1 if fails else 0)
