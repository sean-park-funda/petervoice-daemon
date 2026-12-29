#!/usr/bin/env python3
"""코덱스 도구 이벤트 시험 (2026-12-29, evolution D-20261229-1).
코덱스 0.180.0 의 --json 줄(2026-12-29 진짜 코덱스를 두 번 불러 받은 모양 — 경로 · 도구 이름 · 검색어는 바꿨다)을 가짜 코덱스가 내고,
run_codex 를 끝까지 돌려 도구 줄 · 화면에 보낸 글 · 시간 상한을 본다. 서버 · 진짜 코덱스는 부르지 않는다.
실행: python3 scripts/test_codex_tool_events.py
"""
import json
import logging
import stat
import sys
import tempfile
import threading
import time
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


# ── 가짜 코덱스: 파일에 적힌 순서대로 줄을 내고, 숫자는 그만큼 쉰다
td = Path(tempfile.mkdtemp(prefix="codex-events-"))
work = td / "work"
work.mkdir()
script = td / "script.json"
fake = td / "codex"
fake.write_text(f"#!{sys.executable}\nimport json, sys, time\nfor x in json.load(open({str(script)!r})):\n"
                "    time.sleep(x) if isinstance(x, (int, float)) else print(json.dumps(x), flush=True)\n", encoding="utf-8")
fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

sent, logs, saved = [], [], {}
cr.CODEX_CMD = str(fake)
cr.g.claude_semaphore = threading.BoundedSemaphore(1)   # 턴이 칸을 안 돌려주면 다음 턴이 여기서 멈춘다
cr.api_request = lambda key, method, path, body=None, **k: sent.append(body["text"]) if path == "/api/bot/reply" else None
cr.codex_seats.choose = lambda *a, **k: None
cr.codex_seats.begin = cr.codex_seats.end = lambda *a, **k: None
cr.get_codex_session_id = lambda p: None
cr.get_codex_session_seat = lambda p: None
cr.get_codex_session_ctx = lambda p: {}
cr.update_codex_session = lambda p, sid, **k: saved.update({p: sid})
cr.get_project_dir = lambda p: str(work)
cr._fetch_project_settings = lambda p: {}
cr.get_current_task = lambda p: None
cr.get_task_description = lambda p, t: ""
cr.build_system_prompt = lambda *a: "지침"
cr.fetch_prompt_from_supabase = lambda *a, **k: ""
cr.get_prompt_file = lambda p: None
cr._new_session_memo = lambda p: ""
cr.resolve_codex = lambda *a: (None, "other-provider")
cr._resolve_codex_effort = lambda *a: None
cr._report_codex_usage = lambda *a, **k: None
cr.resolve_user_id = lambda: None
cr.read_guard.with_note = lambda c, p: c
cr.read_guard.guarded = lambda p: False
cr.read_guard.wrap = lambda cmd, *a: cmd


class Keep(logging.Handler):
    def emit(self, r):
        logs.append(r.getMessage())


cr.logger.handlers, cr.logger.propagate = [Keep()], False
cr.logger.setLevel(logging.INFO)


def turn(events, **limits):
    sent.clear(), logs.clear()
    script.write_text(json.dumps(events), encoding="utf-8")
    cr.config.update({"api_key": "k", "bot_name": "t", "claude_stdout_timeout_sec": 60, "claude_hard_timeout_sec": 60,
                      "claude_hard_timeout_with_tools_sec": 60, **limits})
    t = time.time()
    text, sid, lines, timed_out = cr.run_codex("안녕", "p")
    return text, lines, timed_out, time.time() - t


def both(item, **done):
    return [{"type": "item.started", "item": item}, {"type": "item.completed", "item": {**item, **done}}]


def wrap(n, inner):   # 0.180.0 은 도구마다 tool_call 껍데기로 감싼다
    box = {"id": f"item_{n}", "type": "tool_call", "tool": "exec"}
    return [{"type": "item.started", "item": box}, *inner, {"type": "item.completed", "item": box}]


def say(n, text):
    return {"type": "item.completed", "item": {"id": f"item_{n}", "type": "agent_message", "text": text}}


START = [{"type": "thread.started", "thread_id": "th-1"}, {"type": "turn.started"}]
END = [{"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}]
SHELL = {"id": "item_2", "type": "command_execution", "command": "/bin/zsh -lc 'ls -la && sleep 2'", "aggregated_output": "", "exit_code": None, "status": "in_progress"}
FILES = {"id": "item_6", "type": "file_change", "changes": [{"path": "/w/a.txt", "kind": "update"}, {"path": "/w/b.txt", "kind": "add"}], "status": "in_progress"}
MCP = {"id": "item_8", "type": "mcp_tool_call", "server": "web", "tool": "read_page", "arguments": {"url": "https://비밀.example"}, "result": None, "error": None}
SEARCH = {"id": "item_10", "type": "web_search", "call_id": "exec-1", "query": "", "action": {"type": "other"}}

# ── 0.180.0 의 실제 순서
text, lines, timed_out, _ = turn(START + [say(0, "순서대로 합니다.")] + wrap(1, both(SHELL, exit_code=0, status="completed")) + wrap(5, both(FILES, status="completed"))
                                 + wrap(7, both(MCP, status="completed")) + wrap(9, both(SEARCH, query="python  latest\nrelease")) + [say(11, "끝")] + END)
want = ["🔧 Shell: ls -la && sleep 2", "🔧 FileChange: /w/a.txt 외 1개", "🔧 web.read_page", "🔧 WebSearch: python latest release"]
check("도구 넷이 한 줄씩(시작·끝·껍데기로 겹치지 않음)", lines == want, repr(lines))
check("답은 글만 이어 붙인 것", text == "순서대로 합니다.\n\n끝" and not timed_out, repr(text))
check("MCP 인자는 화면에도 기록에도 없다", not any("비밀" in x for x in sent + logs + lines))
check("도구 줄을 보낼 때 이미 보이던 글을 같이 보낸다", len(sent) == 6 and sent[1] == want[0] + "\n\n순서대로 합니다." and sent[-1] == "\n".join(want) + "\n\n순서대로 합니다.\n\n끝", repr(sent))
check("세션 저장", saved.get("p") == "th-1")
check("아는 종류는 「모르는 종류」로 적지 않는다", not any("unknown item" in x for x in logs), repr(logs))

# ── 시간 상한: 도구를 쓴 턴은 긴 쪽
slow = {"claude_hard_timeout_sec": 1, "claude_hard_timeout_with_tools_sec": 60}
for name, ev in (("첫 명령이 아직 도는 중(시작만 옴)", {"type": "item.started", "item": SHELL}),
                 ("껍데기만 옴", {"type": "item.started", "item": {"id": "x", "type": "tool_call", "tool": "exec"}}),
                 ("처음 보는 종류", {"type": "item.started", "item": {"id": "x", "type": "shell_run_v3"}})):
    text, lines, timed_out, sec = turn(START + [ev, 4.5, say(1, "됨")] + END, **slow)
    check(f"{name} → 짧은 상한에 끊기지 않는다", text == "됨" and not timed_out, f"{text!r} {sec:.1f}s {logs}")
    if "처음" in name:
        check("처음 보는 종류는 로그에 한 번 남는다", sum("'shell_run_v3'" in x for x in logs) == 1, repr(logs))
text, lines, timed_out, sec = turn(START + [{"type": "item.completed", "item": {"id": "r", "type": "reasoning", "text": "생각"}}, 20], **slow)
check("생각만 한 턴은 짧은 상한에 끊긴다(no-tools)", timed_out and sec < 10 and any("no-tools" in x for x in logs), f"{text!r} {sec:.1f}s")
text, lines, timed_out, sec = turn(START + [{"type": "item.started", "item": SHELL}, 20], claude_hard_timeout_sec=1, claude_hard_timeout_with_tools_sec=3)
check("도구를 쓴 턴도 긴 상한에는 끊긴다(with-tools)", timed_out and sec < 10 and any("with-tools" in x for x in logs) and lines == want[:1], f"{text!r} {sec:.1f}s {lines}")

L = cr._codex_tool_line
check("도구가 아닌 것", all(L({"type": k}) == (False, None) for k in ("agent_message", "reasoning", "todo_list", "hook_prompt", "error", "", None)))
check("줄 없이 도구로만 치는 것", all(L({"type": k}) == (True, None) for k in ("tool_call", "web_search", "function_call_output", "sub_agent_activity", "shell_run_v3")))

# ── 답 없이 끝난 턴 · 옛 코덱스 · 이상한 값
check("도구만 쓰고 말이 없으면 「작업 완료」", turn(START + wrap(1, [])  + END)[0] == "(작업 완료)")
check("도구도 말도 없으면 「응답 없음」", turn(START + END)[0] == "(응답 없음)")
old = turn(START + [{"type": "item.completed", "item": {"type": "command", "exec_command": "ls"}}, {"type": "item.completed", "item": {"type": "command", "exec_command": "pwd"}},
                    {"type": "item.completed", "item": {"type": "file_change", "file_path": "/w/c.txt"}}] + END)[1]
check("옛 이름(command·exec_command·file_path, id 없음)도 그대로", old == ["🔧 Shell: ls", "🔧 Shell: pwd", "🔧 FileChange: /w/c.txt"], repr(old))
odd = turn(START + [{"type": "item.completed", "item": None}, {"type": "item.completed"}, {"type": "item.completed", "item": {"id": "a", "type": "file_change", "changes": None}},
                    {"type": "item.completed", "item": {"id": "b", "type": "command_execution", "command": ["bash", "-lc", "ls"]}}, say(1, "됨")] + END)
check("빈 값·목록 값에도 턴이 깨지지 않는다", odd[0] == "됨" and odd[1] == ["🔧 FileChange: ", "🔧 Shell: bash -lc ls"], repr(odd))

for cmd, shown in (("/bin/bash -c 'echo \"a b\"'", 'echo "a b"'), ("/bin/zsh -lc ls", "ls"), ("/bin/zsh -lc 'python3 - <<'\"'\"'E'\"'\"'\nprint(1)\nE'", "python3 - <<'E' print(1) E"),
                   ("/bin/zsh -lc 'unclosed", "'unclosed"), ("git status", "git status"), ("C:\\Windows\\powershell.exe -Command ls", "C:\\Windows\\powershell.exe -Command ls")):
    got = L({"type": "command_execution", "command": cmd})[1]
    check(f"명령 보이는 모양: {shown[:30]}", got == f"🔧 Shell: {shown}", repr(got))
_t = time.time()
_huge = L({"type": "command_execution", "command": "/bin/zsh -lc 'cat > a.py <<E\n" + "x = 1\n" * 200000 + "E'"})[1]
check("1MB 짜리 명령도 바로(읽기를 붙잡지 않는다)", _huge.startswith("🔧 Shell: cat > a.py <<E x = 1") and time.time() - _t < 0.5, f"{time.time() - _t:.1f}s {_huge[:60]!r}")
check("긴 명령은 80자까지", len(L({"type": "command_execution", "command": "x" * 500})[1]) == len("🔧 Shell: ") + 80)

import shutil  # noqa: E402
shutil.rmtree(td)
print(f"\n{'ALL PASS' if not fails else str(fails) + ' FAIL'}")
sys.exit(1 if fails else 0)
