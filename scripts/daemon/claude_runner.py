"""Claude/Codex CLI execution: run_claude(), run_codex(), and rewrite_for_voice()."""

import os
import sys
import glob
import json
import time
import base64
import hashlib
import math
from datetime import datetime, timezone
import select
import shlex
import subprocess
from pathlib import Path

import re

from daemon.globals import (
    IS_WINDOWS, CLAUDE_CMD, CODEX_CMD, GEMINI_CMD, PROMPTS_DIR, SECRETS_ENV_PATH,
    MAX_CONTEXT_OVERFLOW_RETRIES, DEFAULT_GEMINI_MODEL,
    config, sessions_lock, shutdown_event, logger,
)
from daemon.limits import (
    build_claude_env, add_sbin_path, detect_cap_hit, record_cap_hit, cap_notice,
    detect_usage_limit, usage_limit_notice, is_plan_ended_error,
    start_account_cooldown, clear_account_cooldown, account_cooldown_notice,
    seat_config_dir, active_seat, run_seat_limit_hook,
    account_policy, account_mismatch_warning, resolve_account_name,
)
import daemon.globals as g
import signal
import threading

import external_notice  # scripts/ 바로 아래 — 외부 relay 가 고정 문구로 끝났다는 표시 (2026-11-23)

from daemon.utils import _strip_ansi, count_dirty_files, mark_interrupted, popen_retry_missing_binary
from daemon.api import api_request
from daemon.supabase import (
    resolve_user_id, _fetch_project_settings, _fetch_recent_conversation,
    get_project_dir, use_branch_directory, fetch_prompt_from_supabase, check_stop_requested, clear_stop_requested,
    get_stop_request,
)
from daemon.sessions import (
    get_session_id, update_session, update_session_by_key,
    reset_session, session_key,
    save_session_context, _save_session_summary, _build_session_context_prompt, save_lost_session_memo,
    save_codex_fresh_memo,
    get_codex_session_id, get_codex_session_ctx, update_codex_session, reset_codex_session,
    get_codex_session_seat,
    get_gemini_session_id, update_gemini_session, reset_gemini_session,
)
from daemon.tasks import get_current_task, get_task_description
from daemon.advisor import get_advisor, clear_advisor, stderr_blames_advisor
import model_families  # scripts/ 바로 아래 — 종류 이름 → 실제 버전 (2026-12-25)
from daemon.models import resolve_claude, resolve_codex
from daemon import codex_seats
from daemon import live_turns
from daemon import read_guard
from daemon.dispatch import is_automatic
from daemon.prompts import get_prompt_file, build_system_prompt, build_connected_services_note, apply_roster_placeholder


# ── 종료 드레인 센티널 ─────────────────────────────────────────
# 드레인 상한 초과로 턴이 kill됐음을 나타내는 내부 마커.
# worker/team은 이 값을 받으면 응답 전송·dequeue를 모두 건너뛴다
# → 메시지가 큐에 남아 재시작 후 _recover_after_restart가 --resume으로 재처리.
SHUTDOWN_INTERRUPTED = "__PV_SHUTDOWN_INTERRUPTED__"


# ── 인증만료 감지 & 재로그인 트리거 (macOS 셀프서비스) ─────────────
# 완전 로그아웃(hoon 사례)은 401 텍스트 없이 exit 1 + stderr 빈값으로 새어나가고,
# `claude auth status`는 거짓보고(loggedIn:true)하므로 status 로는 판별 불가.
# → plain 프로브(echo | claude -p -- "ok")로 인증만료를 확정한다.
_AUTH_EXPIRED_MARKERS = (
    "not logged in", "please run /login", "please run `/login`",
    "run /login", "invalid authentication", "authentication_error",
    "oauth token has expired",
    # karl(2026-07-09) 실사고: 실제 문구가 위에 없어 자동감지 실패했던 케이스 보완.
    # "Failed to authenticate: OAuth session expired and could not be refreshed"
    "failed to authenticate", "session expired", "could not be refreshed",
)


def _auth_diag(spawn_concurrency: int) -> str:
    """인증만료 시점의 진단 정보. 만료 순간 병렬 스폰이 겹치면 refresh-token 갱신 경합으로
    토큰 패밀리가 폐기된다는 가설(2026-07-10~15 연쇄 로그아웃)을 데이터로 확증하기 위함."""
    idle = (time.time() - g.last_claude_ok) if g.last_claude_ok else -1
    return f"[auth-diag concurrent_spawns={spawn_concurrency} idle_before={idle:.0f}s]"


def _text_signals_auth_expired(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    if "401" in text:
        return True
    return any(m in low for m in _AUTH_EXPIRED_MARKERS)


# ── 모델별 한도 폴백 체인 ──────────────────────────────────────
# "Switch to another model" 은 에러 메시지 자체가 말하는 처방이다. 모델별 주간 쿼터는 서로
# 독립이라 한 단계만 내려가도 대개 살아난다. sonnet 은 더 내리지 않는다 — 거기서 막혔다면
# 계정 전체가 소진된 것에 가깝고, haiku 로 내려서 나오는 결과는 자율 루프에 오히려 해롭다.
# 내려갈 곳은 종류로 적는다 — 버전은 웹의 표가 정한다(예전엔 Opus 5 · Sonnet 5 가 박혀 있어 한도 때 옛 버전으로 내려갔다).
_MODEL_FALLBACK = (
    ("fable", "opus"),
    ("opus", "sonnet"),
)


def _fallback_model(current: str) -> str | None:
    explicit = resolve_claude(config.get("limit_fallback_model"), default=False)
    if explicit and explicit != current:
        return explicit
    low = (current or "").lower()
    for needle, family in _MODEL_FALLBACK:
        target = resolve_claude(family)
        if needle in low and target != current:
            return target
    return None


def _probe_auth_expired(config_dir: str | None = None) -> bool:
    """원인 불명 오류(exit≠0 & stderr 빈값 & 응답 빈값) 시 plain 프로브로 인증만료 확정.
    Keychain/credentials 는 절대 건드리지 않는다 — 읽기만 하는 무해한 프로브."""
    if IS_WINDOWS:
        return False
    try:
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        env["LANG"] = "en_US.UTF-8"
        if config_dir:
            env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(config_dir)
        r = subprocess.run(
            [CLAUDE_CMD, "-p", "--", "ok"],
            input="", capture_output=True, text=True, timeout=30, env=env,
        )
        out = (r.stdout or "") + (r.stderr or "")
        return _text_signals_auth_expired(out)
    except Exception as e:
        logger.warning(f"[auth-probe] failed: {e}")
        return False


def resolve_account_config_dir(project: str) -> str | None:
    """프로젝트/브랜치/칸반의 계정(브랜치 → 부모 → 루트, limits.resolve_account_name)에 해당하는 CLAUDE_CONFIG_DIR (default 면 None).
    worker 의 명시적 재로그인 트리거에서 멀티계정을 올바른 config 로 띄우기 위함 — 본 턴과 같은 해석이어야 한다."""
    try:
        cd = seat_config_dir(resolve_account_name(project))
        return os.path.expanduser(cd) if cd else None
    except Exception:
        return None


def _trigger_relogin(project: str, config_dir: str | None = None) -> str:
    """인증만료 확정 시 재로그인 플로우를 시작하고, 유저에게 보낼 즉시 안내문을 반환.
    실제 로그인 URL 은 relogin 엔진이 준비되는 대로 채팅에 별도 안내한다.
    macOS 전용 — Windows 는 기존 수동 안내 유지."""
    # 이 턴은 실제 답 없이 끝난다 — 외부 relay 로 온 글이면 워커가 보낸 쪽에 알린다 (external_notice.py)
    external_notice.mark_dead_end("auth")
    if g.MEMBER_SPACE:
        return "회사 클로드의 로그인이 풀려 답하지 못했습니다. 회사 관리자에게 알려 주세요."
    if IS_WINDOWS:
        return "(Claude 인증이 만료되었습니다. 관리자에게 재로그인을 요청해주세요.)"
    # 카드 823(2026-11-18): 터미널 전용 폴더(팀원 방)는 엔진을 부르지 않고 터미널 안내문만 돌려준다.
    # 세 호출처(본문 401·stderr·프로브)는 그대로 — 정책 해석은 limits.account_policy 하나.
    pol = account_policy(config_dir)
    if pol and pol.get("relogin") == "terminal":
        logger.warning(f"[relogin] {project}: account {pol['label']} is terminal-only — terminal notice, no chat relogin")
        from daemon import relogin
        return relogin.terminal_login_notice(pol)
    try:
        from daemon import relogin
        relogin.start(project, config_dir=config_dir)
        return "⚠️ Claude 인증이 만료되어 재로그인을 시작합니다. 잠시 후 안내 링크를 보내드릴게요..."
    except Exception as e:
        logger.error(f"[relogin] trigger failed: {e}", exc_info=True)
        return "(Claude 인증이 만료되었습니다. 관리자에게 재로그인을 요청해주세요.)"


def _limit_dead_end(limit: dict) -> str:
    """계정 한도 안내문으로 턴을 끝낼 때 — 실제 답이 없었다는 표시를 남기고 안내문을 돌려준다
    (자리 교체·모델 폴백으로 다시 돌아 성공한 턴은 여기로 오지 않는다)."""
    external_notice.mark_dead_end("limited")
    return usage_limit_notice(limit)


def _kanban_card_dir(card: dict | None) -> str | None:
    """브랜치 보드의 카드(scope_branch_id)는 그 브랜치가 자기 폴더를 가지면 거기서 돈다. 아니면 None."""
    sb = (card or {}).get("scope_branch_id")
    if not sb:
        return None
    try:
        from daemon.branches import fetch_branch
        d = (fetch_branch(int(sb)) or {}).get("directory")
        return use_branch_directory(f"branch:{sb}", d) if d else None
    except Exception as e:
        logger.warning(f"[kanban] scope branch dir lookup failed for card: {e}")
        return None


def _load_wiki_index(project: str) -> str:
    """Load wiki/index.md for auto-memory injection. Returns empty string if not found."""
    project_dir = get_project_dir(project)
    if not project_dir:
        return ""
    try:
        from daemon import read_guard
        content = read_guard.read_own(project, project_dir, "wiki/index.md").strip()
        if not content:
            return ""
        return f"## 프로젝트 지식 인덱스 (자동 주입)\n\n{content}"
    except Exception:
        return ""


def _new_session_memo(project: str) -> str:
    """새 세션의 시스템 프롬프트 끝에 붙일 인계 메모(「이전 세션 컨텍스트」). 없으면 ''.
    붙이는 곳은 둘이고 한 세션에 한 번이다 — 루트 프로젝트는 build_project_prompt, 브랜치는 _run_claude 의 브랜치 길."""
    memo = _build_session_context_prompt(project)
    if memo:
        logger.info(f"Injecting session context for {project} ({len(memo)} chars)")
    return memo


def build_project_prompt(project: str) -> str:
    """Build the full system prompt for a project (extracted for team reuse)."""
    current_task = get_current_task(project)
    task_desc = get_task_description(project, current_task)
    sys_prompt = build_system_prompt(project, current_task, task_desc)

    system_prompt_pv = fetch_prompt_from_supabase("_petervoice_system", user_id_override=0) or ""

    is_demo = project.startswith("demo_")
    if is_demo:
        common_prompt = ""
    else:
        common_prompt = read_guard.guest_common(project, fetch_prompt_from_supabase("_common") or "")
        if common_prompt and "{동적으로 키 목록 삽입}" in common_prompt:
            secret_keys = []
            if SECRETS_ENV_PATH.exists():
                for line in SECRETS_ENV_PATH.read_text(encoding="utf-8").splitlines():
                    if "=" in line:
                        secret_keys.append(line.split("=", 1)[0])
            key_list = "\n".join(f"- {k}" for k in secret_keys) if secret_keys else "(없음)"
            common_prompt = common_prompt.replace("{동적으로 키 목록 삽입}", key_list)

    global_wiki = ""
    if not is_demo and not g.MEMBER_SPACE and read_guard.sees_company(project):   # 회사 전 프로젝트의 색인이다 — 직원 개인 공간 · 비밀값까지 닫은 방에는 넣지 않는다
        global_wiki_path = Path.home() / ".claude-daemon" / "global-graph" / "wiki" / "index.md"
        if global_wiki_path.exists():
            try:
                gw = global_wiki_path.read_text(encoding="utf-8").strip()
                if gw:
                    global_wiki = f"## 글로벌 지식 인덱스 (전 프로젝트, 자동 주입)\n\n{gw}"
            except Exception:
                pass

    if is_demo:
        prompt_file = get_prompt_file("_demo")
    else:
        prompt_file = get_prompt_file(project)
    prompt_content = prompt_file.read_text(encoding="utf-8") if prompt_file and prompt_file.exists() else ""

    # 인계 메모(이전 세션 컨텍스트)는 새 세션의 시스템 프롬프트에 여기서 한 번만 붙인다.
    # _run_claude 가 같은 조건으로 한 번 더 붙여 메모가 두 번 들어갔었다(2026-05-14 6e3eafc ~ 2026-12-02).
    session_context = ""
    if not get_session_id(project) and not is_demo:
        session_context = _new_session_memo(project)

    wiki_index = _load_wiki_index(project)

    connected_services = "" if is_demo or not read_guard.sees_company(project) else build_connected_services_note()

    combined = "\n\n".join(p for p in [sys_prompt, system_prompt_pv, common_prompt, connected_services, prompt_content, global_wiki, wiki_index, session_context] if p)
    # 프롬프트에 {담당자 명부}가 있으면 실시간 프로젝트·브랜치 목록으로 치환
    return apply_roster_placeholder(combined, project)


def _switch_seat_and_retry(seat: str | None, limit_retry: int, project: str, api_key: str, stream_to_chat: bool,
                           plan_ended: bool = False) -> bool:
    """계정(세션·주간) 한도에 걸렸거나 그 계정의 구독이 끝났을 때(plan_ended) 자동 교체 훅을 돌린다.
    다른 자리로 옮겨졌으면 True → 호출부가 같은 턴을 재시도.
    한 턴에서 한 번만(재시도한 턴이 또 걸리면 쿨다운 경로). 훅이 없는 머신(고객 전부)은 항상 False."""
    if limit_retry or not seat:
        return False
    new_seat = run_seat_limit_hook(seat, plan_ended=plan_ended)
    if not new_seat:
        return False
    why = "구독 끝남" if plan_ended else "한도"
    logger.warning(f"[seat] {project}: 자리 {seat} {why} → {new_seat} 로 옮겨 같은 턴 재시도")
    if stream_to_chat:
        api_request(api_key, "POST", "/api/bot/reply", {
            "text": f"(클로드 계정 {why} — 자리 {seat} → {new_seat} 로 자동 교체해 다시 시도합니다)",
            "project": project, "is_final": False,
        })
    return True


# ── 실행 중 전달(스트리밍 입력) 문맥 — 한 번의 run_claude 호출(재시도 재귀 포함)이 공유한다 ──
# 재시도는 같은 스레드에서 run_claude 를 다시 부르므로 스레드 로컬로 잇는다: 새 시도는 앞 시도의 창구를 닫고
# 「넣었는데 안 읽힌 메시지」를 이어받아 다시 넣는다. 맨 바깥 호출이 끝날 때 남은 것을 live_out 으로 돌려준다.
_live_tl = threading.local()


def run_claude(prompt: str, project: str, *args, live_out: list | None = None, live_base_auto: bool = False, **kwargs):
    """Claude CLI 한 턴. live_out(리스트)을 넘기면 config `stream_input` 이 켜진 데몬에서 스트리밍 입력으로 띄워
    실행 중에 메시지를 더 받을 수 있고(daemon/live_turns.py), 끝나면 live_out 에 「실행 중에 넣은 메시지」 항목들이
    담긴다(항목의 read 가 False 면 에이전트가 못 읽은 것 — 호출자가 평소 대기열로 돌려보낸다).
    live_base_auto = 이 턴을 시작시킨 글이 자동 메시지(릴레이 · 하트비트)인가 — 그런 턴에만 자동 메시지를 실행 중에 넣는다."""
    ctx = getattr(_live_tl, "ctx", None)
    if ctx is not None and ctx["project"] == project:
        return _run_claude(prompt, project, *args, **kwargs)   # 재시도(재귀) — 정리는 맨 바깥 호출이 한다
    prev_ctx = ctx
    ctx = _live_tl.ctx = {"project": project, "stream": live_out is not None, "live": None, "read": [],
                          "cancelled": [], "base_auto": bool(live_base_auto)}
    try:
        return _run_claude(prompt, project, *args, **kwargs)
    finally:
        _live_tl.ctx = prev_ctx
        last = ctx["live"]
        if last is not None:
            unread = last.abort()
            live_turns.unregister(project, last)
            ctx["read"] += [e for e in last.injected() if e["read"]]
            ctx["cancelled"] += last.cancelled()
            if unread and last.proc.poll() is None:
                # 입력을 닫아도 CLI 가 줄 선 메시지를 이어 돌 수 있다 — 그 메시지는 평소 대기열로 돌려보내므로 두 번 돌지 않게 끝낸다
                logger.warning(f"[live] {project}: process still alive with {len(unread)} unread mid-turn message(s) — terminating")
                try:
                    os.killpg(os.getpgid(last.proc.pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if live_out is not None:
                # 유저가 지워 거둔 통(cancelled)도 돌려준다 — 같이 탔던 자동 메시지를 호출자가 대기열로 되돌린다
                live_out[:] = ctx["read"] + unread + ctx["cancelled"]


def _run_claude(
    prompt: str,
    project: str,
    _retry_count: int = 0,
    _overload_retry: int = 0,
    # ── Team support (D7) ──
    session_key_override: str | None = None,
    prompt_override: str | None = None,
    stream_to_chat: bool = True,
    # 한 턴에서 나온 완결 발화들(result 이벤트별)을 받아갈 리스트.
    # 백그라운드 작업이 끝나며 턴이 재개되면 발화가 여러 개 생기고, 서로 시각이 다르다.
    # 리스트를 넘기면 각 발화가 따로 담긴다 → 호출자가 별도 메시지로 보낼 수 있다.
    # 안 넘기면 기존과 동일하게 합쳐진 response_text만 쓰면 된다.
    segments_out: list[str] | None = None,
    # 계정 한도(모델별) 폴백 재시도용 — 원래 모델 대신 이 모델로 1회 다시 띄운다
    model_override: str | None = None,
    _limit_retry: int = 0,
    # --advisor 때문에 CLI 가 죽어 플래그 없이 다시 띄우는 턴 (아래 안전망 전용)
    _skip_advisor: bool = False,
) -> tuple[str, str | None, list[str], bool]:
    api_key = config["api_key"]
    _orig_prompt = prompt  # 새 세션이면 아래에서 맥락이 앞에 붙는다 — 재시도는 원문으로

    # branch:{branch_id} → 부모 프로젝트 디렉토리 사용
    is_branch = project.startswith("branch:")
    is_kanban = project.startswith("kanban:")
    if is_branch:
        from daemon.branches import fetch_branch, build_branch_prompt, build_branch_context, ensure_branch_folder
        branch_id = int(project.split(":")[1])
        branch_data = ensure_branch_folder(fetch_branch(branch_id))  # 새 브랜치면 자기 폴더 배정
        real_project = branch_data.get("project_id", "general") if branch_data else "general"
        # 자기 작업 폴더가 있는 브랜치(프로젝트에서 넣은 것)는 그 폴더에서 돈다 — get_project_dir 가 처리
        project_dir = (use_branch_directory(project, branch_data["directory"])
                       if (branch_data or {}).get("directory") else get_project_dir(real_project))
    elif is_kanban:
        from daemon.kanban import build_kanban_prompt, _fetch_kanban_card
        kanban_card_id = int(project.split(":")[1])
        kanban_card = _fetch_kanban_card(kanban_card_id)
        real_project = kanban_card.get("project_id", "general") if kanban_card else "general"
        project_dir = _kanban_card_dir(kanban_card) or get_project_dir(real_project)
    else:
        project_dir = get_project_dir(project)

    # D7: session key override for team members
    _sid_key = session_key_override or session_key(project)
    with sessions_lock:
        sid = g.sessions.get(_sid_key, {}).get("session_id")

    is_demo = project.startswith("demo_")
    cmd = [
        CLAUDE_CMD, "-p",
        "--output-format", "stream-json",
        "--verbose",
    ]
    # 실행 중 전달(2026-11-30): 본 세션 턴만 스트리밍 입력으로 띄운다 — 팀 세션 · 외부 조립 프롬프트 · 데모 · 윈도우는 현행대로.
    _live_ctx = getattr(_live_tl, "ctx", None)
    _stream_in = bool(_live_ctx and _live_ctx.get("stream") and live_turns.enabled(config, IS_WINDOWS)
                      and not is_demo and session_key_override is None and prompt_override is None)
    if _stream_in:
        cmd.extend(["--input-format", "stream-json", "--replay-user-messages"])
    if not is_demo:
        cmd.append("--dangerously-skip-permissions")
    if g.MEMBER_SPACE:   # 회사 계정에 붙은 MCP 서버 · 회사 설정(훅 · 플러그인)은 쓰지 않는다
        cmd.extend(["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'])

    settings_project = real_project if (is_branch or is_kanban) else project
    proj_settings = _fetch_project_settings(settings_project)
    if proj_settings.get("chrome"):
        cmd.append("--chrome")

    branch_model = branch_data.get("model") if is_branch and branch_data else None
    # 모델: 브랜치 > 프로젝트 > 기기 config > 기본 종류(opus). model 칸에는 종류 이름(opus · fable · sonnet · haiku)이 들어 있고
    # 실제 버전은 웹의 표가 정한다 — 「종류만 고르고 그 안에서는 항상 최신」(2026-12-25 Sean · scripts/model_families.py).
    # 정식 ID 가 들어 있으면 그대로 넘긴다. 엔진=claude 인데 Codex 값(gpt-* · astra 등)이 남아 있으면 무시한다.
    _model_raw = model_override or branch_model or proj_settings.get("model")
    if model_families.is_codex_code(_model_raw):
        _model_raw = None
    model = resolve_claude(_model_raw or config.get("claude_model"))
    if model:
        cmd.extend(["--model", model])
    # effort: 브랜치 > 프로젝트 > 전역 config 순 (모델과 동일 우선순위)
    branch_effort = branch_data.get("effort") if is_branch and branch_data else None
    effort = branch_effort or proj_settings.get("effort") or config.get("claude_effort")
    if effort:
        cmd.extend(["--effort", effort])
    # 조언 모델(advisor): 이 담당에 켜 둔 값만, 본 세션 턴에만 붙인다(daemon/advisor.py — 플래그는 세션 한정).
    # 한도 폴백으로 모델을 바꿔 다시 띄운 턴·팀 세션·외부 조립 프롬프트·데모에는 붙이지 않는다.
    advisor_model = None
    if not (_skip_advisor or model_override or session_key_override or prompt_override is not None or is_demo):
        advisor_model = get_advisor(project)
        if advisor_model:
            cmd.extend(["--advisor", advisor_model])
    logger.info(f"[claude] project={project} model={model} effort={effort or '(none)'}"
                + (f" advisor={advisor_model}" if advisor_model else ""))

    if prompt_override is not None:
        # D7: externally assembled prompt (team lead / team member)
        combined = prompt_override
    elif is_branch and branch_data:
        # 브랜치: 시스템 프롬프트 + 새 세션이면 부모 맥락/브랜치 정보를 첫 메시지에 prepend
        combined = build_branch_prompt(branch_data)
        if not sid:
            context_block = build_branch_context(branch_data)
            prompt = f"{context_block}\n\n---\n\n{prompt}"
            # 리셋 뒤 새 세션이면 저장된 인계 메모를 루트 프로젝트와 같은 자리(시스템 프롬프트 끝)에 붙인다.
            # 브랜치 길에는 이 주입이 처음부터 없어(2026-05-09 ~ 12-04) 자동 리셋이 저장한 메모를 읽는 곳이 없었다
            # (카드 1111 — 8일 실측 저장 397 · 주입 0). 본 세션만: 팀 세션 키의 세션은 이 메모의 주인이 아니다.
            if session_key_override is None:
                _memo = _new_session_memo(project)
                if _memo:
                    combined = f"{combined}\n\n{_memo}" if combined else _memo
    elif is_kanban and kanban_card:
        # 칸반 카드: 시스템 프롬프트(규칙) + 새 세션이면 카드 정보를 첫 메시지에 prepend
        from daemon.kanban import build_kanban_card_context
        combined = build_kanban_prompt(kanban_card)
        if not sid:
            # 새 세션: 카드 배경 정보를 유저 메시지 앞에 붙임
            card_context = build_kanban_card_context(kanban_card)
            prompt = f"{card_context}\n\n---\n\n{prompt}"
    else:
        # 새 세션의 인계 메모는 build_project_prompt 가 붙인다 — 여기서 다시 붙이지 않는다(두 번 들어간다).
        combined = build_project_prompt(project)

    # Workspace rule: pin the agent to its working directory (single source of truth).
    # Covers all paths (project / branch / kanban / team) since project_dir is already resolved.
    if project_dir:
        workspace_note = (
            "## Workspace\n"
            f"`{project_dir}` is your working directory: the project root and single source of truth.\n"
            "- Create ALL files (code, docs, configs, build output) inside this directory only.\n"
            "- Never scaffold a project in a hand-picked path (e.g. ~/Projects/...); new apps "
            "(Next.js, etc.) go here, in the root or a subfolder.\n"
            "- Docs live in `docs/` under this directory (the web UI serves docs from there).\n"
            "- Need a different location? Don't move files yourself — ask the user to change the "
            "project's directory setting."
        )
        combined = (combined + "\n\n" + workspace_note) if combined else workspace_note

    combined = read_guard.with_note(combined, project)
    if combined:
        # D9-A: unique file per session key to avoid race condition with parallel team members
        _safe_key = _sid_key.replace(":", "_")
        combined_file = PROMPTS_DIR / f"_combined_{_safe_key}.md"
        combined_file.write_text(combined, encoding="utf-8")
        cmd.extend(["--append-system-prompt-file", str(combined_file)])

    bot_name = config.get("bot_name", "bot")

    # Resolve account — auto-reset session if account changed (must happen before --resume)
    # 브랜치 자체 계정 → 부모 브랜치 사슬 → 루트 프로젝트 (2026-11-18 카드 823, 팀원 방은 브랜치)
    account_name = resolve_account_name(project, branch_data=(branch_data if is_branch else None),
                                        proj_settings=proj_settings, kanban_card=(kanban_card if is_kanban else None))
    if sid:
        # D9-C: use _sid_key (not hardcoded session_key) for account lookup
        with sessions_lock:
            prev_account = g.sessions.get(_sid_key, {}).get("account") or "default"
        if prev_account != account_name:
            logger.info(f"Account changed for {project}: {prev_account} → {account_name}, auto-resetting session")
            save_session_context(project)
            reset_session(project, key_override=_sid_key)
            sid = None

    if sid:
        cmd.extend(["--resume", sid])

    if not _stream_in:
        cmd.extend(["--", prompt])   # 스트리밍 입력이면 본문은 stdin 첫 줄로 간다(아래 LiveTurn.first)
    account_config_dir = seat_config_dir(account_name)
    _seat = active_seat()
    if account_config_dir or _seat:
        logger.info(f"[{bot_name}] Claude: project={project}, dir={project_dir}, session={sid or 'new'}, account={account_name}"
                    + (f", seat={_seat}" if _seat else ""))
    else:
        logger.info(f"[{bot_name}] Claude: project={project}, dir={project_dir}, session={sid or 'new'}")

    # 계정 세션 한도 쿨다운 중이면 CLI 를 아예 띄우지 않는다. 계정 한도는 프로젝트들이
    # 나눠 쓰는 자원이라, 한 프로젝트가 계속 찔러대면 다른 프로젝트의 자율 루프까지 죽는다.
    # (2026-08-18 02:18~02:36 릴레이 백로그가 18분간 201회 헛스폰한 실사고)
    _cooldown_msg = account_cooldown_notice(account_name, account_config_dir)
    if _cooldown_msg:
        logger.warning(f"[limits] {project}: 계정 한도 쿨다운 중 — 스폰 생략 (account={account_name})")
        external_notice.mark_dead_end("limited")
        return (_cooldown_msg, sid, [], False)

    # 카드 823 ④ 계정 대조(경고만, 2026-11-18): 정책에 email 이 있는 폴더는 .claude.json 의 로그인 계정과 비교해
    # 다르면 그 방에 1회 알린다(폴더·계정 조합당 1회). 턴은 그대로 돈다 — 차단은 Sean 결정. 정책 없는 폴더는 늘 None.
    _mismatch = account_mismatch_warning(account_config_dir)
    if _mismatch:
        try:
            api_request(api_key, "POST", "/api/bot/reply", {"text": _mismatch, "project": project, "is_final": True})
        except Exception as e:  # noqa: BLE001 — 알림 실패가 턴을 막으면 안 된다
            logger.warning(f"[account] mismatch notice failed for {project}: {e}")

    total_usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "model": ""}
    _counted = False
    _spawn_concurrency = 0   # 진단용 기본값 (로그 경로에서 NameError 나지 않도록)

    # 세마포어는 이 함수에서 '반드시 한 번만' 반납한다.
    # 에러 분기들이 재귀 전에 release() 하고 finally 가 또 release() 했는데,
    # threading.Semaphore(BoundedSemaphore 아님)라 예외 없이 카운트만 +1 된다
    # → 재시도가 일어날 때마다 max_concurrent 가 영구히 늘어난다(동시 스폰 증가 = 한도 소진 가속).
    _sem_held = False

    def _release_semaphore():
        nonlocal _sem_held
        if _sem_held:
            _sem_held = False
            g.claude_semaphore.release()

    try:
        g.claude_semaphore.acquire()
        _sem_held = True
        # 인증만료 진단: 이 스폰 시점의 동시 실행 수 기록 (RT 갱신 레이스 가설 확증용)
        with g.claude_inflight_lock:
            g.claude_inflight += 1
            _spawn_concurrency = g.claude_inflight
        _counted = True
        # 상한 주입은 반드시 build_claude_env 경유 (limits.py) — 실행 지점이 5곳이라 직접 만들면 샌다
        claude_env = build_claude_env(config, account_config_dir)
        # 이 턴의 대화 라우팅 값 (브랜치면 branch:N, 칸반이면 kanban:N) —
        # browser-handoff 등 스킬이 API 회신을 정확한 대화로 받기 위해 사용.
        # basename $PWD 방식은 브랜치·공유 디렉토리에서 틀린다 (2026-07-30 실측)
        claude_env["PV_PROJECT"] = project
        # 실행 파일이 잠깐 없거나 못 돌면(업데이터의 npm 교체 공백 · 덜 깔린 글자 파일) 바로 죽지 않고 기다렸다 다시 시도한다
        # (2026-11-16, utils 참조). 실패할 때마다 업데이터를 깨워 복구를 당긴다 (2026-12-05).
        proc = popen_retry_missing_binary(
            lambda c: subprocess.Popen(
                read_guard.wrap(c, project, project_dir, claude_env),   # 개인정보 폴더 막이 — 설정이 없으면 c 그대로
                stdin=subprocess.PIPE if _stream_in else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=project_dir,
                env=claude_env,
                shell=IS_WINDOWS,
                # 강제 킬 에스컬레이션 시 killpg 로 자식(도구/서브에이전트)까지 정리하기 위해 그룹 분리
                start_new_session=not IS_WINDOWS,
            ),
            cmd, resolve=g._find_claude_cmd, retry_sec=config.get("claude_spawn_retry_sec", 120),
            log=logger, should_stop=shutdown_event.is_set,
            # 업데이터가 CLI 를 설치·복구하는 중이면 설치가 끝날 때까지 더 기다린다 — 고객 맥에서 3~5분 (2026-11-17)
            extend_while=lambda: getattr(g, "cli_install_inflight", False),
            max_sec=int(config.get("cli_install_timeout_sec", 900) or 900) + 60,
            on_broken=g.cli_check_kick.set,
        )

        # ── 실행 중 전달 창구 (스트리밍 입력일 때만) ──
        # 첫 메시지를 stdin 으로 넣고, 앞 시도(재시도 전)가 넣었는데 못 읽힌 메시지가 있으면 이어서 다시 넣는다.
        _live = None
        if _stream_in:
            _prev_live = _live_ctx.get("live")
            _carry = []
            if _prev_live is not None:
                _carry = _prev_live.abort()
                _live_ctx["read"] += [e for e in _prev_live.injected() if e["read"]]
                _live_ctx["cancelled"] += _prev_live.cancelled()
                live_turns.unregister(project, _prev_live)
            _live = live_turns.LiveTurn(project, proc, logger)
            _live.guarded = read_guard.full(list(proc.args))   # 막이 안에서 도는 턴인가 — 직원 글은 여기에만 넣는다
            _live.base_auto = bool(_live_ctx.get("base_auto"))
            if _prev_live is not None:
                # 재시도 — 턴은 하나다. 시작 시각과 「이미 읽힌 것」의 집계를 물려받는다(못 읽힌 것은 아래에서 다시 넣으며 센다).
                # 읽힌 것은 앞선 모든 시도의 누적(_live_ctx["read"])으로 센다 — 바로 앞 시도만 보면 재시도 2회째부터 상한이 풀린다
                _live.started = _prev_live.started
                _done = list(_live_ctx["read"])
                _live.auto_injected = sum(len(e["msgs"]) for e in _done if e.get("auto_only"))
                _live.human_injected = any(not e.get("auto_only") for e in _done)
            _live.first(prompt)
            for _e in _carry:
                _live.inject(_e["text"], _e["msgs"], carried=True, ephemeral=_e.get("ephemeral"),
                             auto_only=bool(_e.get("auto_only")))
            _live_ctx["live"] = _live
            live_turns.register(project, _live)
            if _carry:
                logger.info(f"[live] {project}: carried {len(_carry)} unread mid-turn message(s) into the retry")
        # 스트리밍 입력이면 stdout 을 직접 읽는다 — result 줄이 파이썬 버퍼에 남아 못 보면 입력을 못 닫아 서로 기다린다
        _lines = live_turns.PipeLines(proc.stdout) if _live is not None else None

        def _reap(timeout: float = 5):
            """오류로 이 프로세스를 버릴 때 끝나길 기다린다. 스트리밍 입력이면 입력부터 닫고(안 닫으면 안 끝난다),
            줄 선 메시지를 이어 도느라 안 끝나면 정리한다 — 안 읽힌 메시지는 다음 시도나 호출자가 이어받는다."""
            if _live is None:
                proc.wait(timeout=timeout)
                return
            _live.abort()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                proc.wait(timeout=timeout)

        # ── 멈춤 감지 폴러 (2초 간격, 별도 스레드 — 스트리밍 루프를 API 지연으로 막지 않기 위함) ──
        # 이 턴의 project 와 일치하는(또는 구형 웹의 전역) stop 요청만 잡는다.
        # 스트리밍 입력에서는 중단 뒤에도 프로세스가 살아 줄 선 메시지를 이어 돌 수 있어, 처리된 뒤(stop_event 해제) 다시 감시한다.
        stop_event = threading.Event()
        def _stop_poller():
            while not shutdown_event.is_set():
                if proc.poll() is not None:
                    return
                time.sleep(2.0)
                if stop_event.is_set():
                    continue
                uid = resolve_user_id()
                if not uid:
                    continue
                # 실행 중에 넣었고 아직 안 읽힌 사람 메시지가 있으면 「유저가 그 글을 지웠는가」를 같은 조회에 얹어 묻는다
                _watch = _live.waiting_human_ids() if (_live is not None and live_turns.cancel_supported()) else []
                try:
                    sr = get_stop_request(uid, midturn_ids=_watch)
                except Exception:
                    continue
                if _watch and sr.get("cancel_ids"):
                    live_turns.withdraw(_live, sr["cancel_ids"], project, logger)
                if sr.get("requested") and (not sr.get("project") or sr.get("project") == project):
                    stop_event.set()
        threading.Thread(target=_stop_poller, daemon=True).start()
        stop_initiated = False
        stop_forced = False
        stop_deadline = 0.0
        _interrupt_rid = None        # 보낸 중단 제어 요청(스트리밍 입력) — result 가 오면 풀린다
        _interrupt_sent_at = 0.0     # 마지막으로 중단 제어 요청을 보낸 시각
        _await_queued_since = 0.0    # result 뒤에도 안 읽힌 메시지가 있어 CLI 의 다음 턴을 기다리기 시작한 시각

        def _stop_note() -> str:
            # 막힌 방의 폴더에서는 git 을 돌리지 않는다 — 그 방의 비서가 저장소 설정(core.fsmonitor)에 적어 둔 명령이 막이 밖에서 돈다
            dirty = 0 if read_guard.guarded(project) else count_dirty_files(project_dir)
            note = "⏹ 작업이 중단되었습니다"
            if dirty:
                note += f" — 커밋되지 않은 변경 {dirty}개 파일이 남아 있습니다"
            return note + ". 이미 실행된 외부 작업(배포·발송 등)은 취소되지 않습니다."

        response_text = ""
        _cap_notified = False   # 폭주 상한 알림은 턴당 1회
        result_segments: list[str] = []
        # ── 텍스트 유실 수정 (2026-08-19, general 버그리포트) ──
        # 텍스트의 주 수집원은 assistant 이벤트의 text 블록이다. result 이벤트의 result
        # 필드는 '턴의 마지막 메시지'만 담으므로, "텍스트→도구→텍스트" 턴에서 앞 텍스트가
        # 통째로 사라졌다 (content_block_delta는 --include-partial-messages 없이는 안 옴).
        # _seg_start: 마지막 result 이후 수집분의 시작 위치 — result 마다 그 구간이 발화 1개.
        # _pending_boundary: result 를 지나 턴이 재개되면(백그라운드) 합본에 --- 경계를 넣는다.
        _seg_start = 0
        _pending_boundary = False
        new_session_id = sid
        last_stream_time = time.time()
        last_activity_time = time.time()
        process_start_time = time.time()
        # 시간 제한의 기준 시각. 실행 중에 넣은 사람 글을 에이전트가 읽으면 그 순간으로 다시 잡는다 — 예전에는 그 글이 다음 턴이 되어
        # 제한을 처음부터 받았다. 다시 안 잡으면 제한 28분째에 받은 지시가 2분 만에 잘린다(고객 설치의 기본 제한은 15 · 30분).
        _timeout_base = process_start_time
        last_tool_time = 0.0
        stdout_timeout = config.get("claude_stdout_timeout_sec", 600)
        hard_timeout = config.get("claude_hard_timeout_sec", 900)
        hard_timeout_with_tools = config.get("claude_hard_timeout_with_tools_sec", 1800)
        stream_interval = config.get("stream_interval_sec", 2.0)
        tool_lines = []
        total_usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "model": ""}
        _drain_deadline = None

        while True:
            if shutdown_event.is_set():
                # 드레인 종료: 진행 중 턴은 상한까지 완주시킨다.
                # 상한 초과 시에만 kill — 이때 응답을 보내지 않고 센티널을 반환해
                # 메시지가 큐에 남게 한다 (재시작 후 --resume 자동재개).
                if _drain_deadline is None:
                    _drain_sec = config.get("shutdown_drain_sec", 90)
                    _drain_deadline = time.time() + _drain_sec
                    if _live is not None:
                        _live.stop_accepting()   # 종료 중에는 실행 중 전달을 더 받지 않는다(새 메시지는 재시작 뒤 평소 경로로)
                    logger.info(f"[{bot_name}] Shutdown requested — draining claude turn for {project} (up to {_drain_sec}s)")
                elif time.time() >= _drain_deadline:
                    logger.warning(f"[{bot_name}] Drain limit exceeded for {project} — killing claude; message stays queued for auto-resume")
                    proc.kill()
                    return (SHUTDOWN_INTERRUPTED, new_session_id, tool_lines, False)

            # ── 멈춤 처리: SIGINT(협조적, Esc 상당) → 10초 내 미종료 시 killpg SIGTERM → 5초 후 SIGKILL ──
            # SIGINT 후에는 루프를 계속 돌며 stdout 을 드레인한다 — CLI 가 도구를 취소하고
            # 마지막 result 이벤트를 방출한 뒤 스스로 종료한다 (실측 확인, 계획서 D3).
            if stop_event.is_set() and not stop_initiated:
                stop_initiated = True
                stop_deadline = time.time() + 10
                uid = resolve_user_id()
                if uid:
                    clear_stop_requested(uid)
                # 스트리밍 입력이면 중단을 제어 요청으로 보낸다 — 도구만 취소되고 프로세스 · 세션은 남아, 줄 선 메시지가
                # 있으면 이어서 읽는다. 10초 안에 result 가 안 오면 아래 강제 종료로 넘어간다(기존 에스컬레이션 그대로).
                _interrupt_rid = _live.interrupt() if _live is not None else None
                if _interrupt_rid:
                    _interrupt_sent_at = time.time()
                    logger.info(f"[{bot_name}] Stop requested for {project} — sending interrupt control request")
                else:
                    logger.info(f"[{bot_name}] Stop requested for {project} — sending SIGINT")
                    try:
                        if IS_WINDOWS:
                            proc.terminate()
                        else:
                            proc.send_signal(signal.SIGINT)
                    except Exception as e:
                        logger.warning(f"[{bot_name}] SIGINT failed: {e}")
            if stop_initiated and proc.poll() is None and time.time() > stop_deadline:
                stop_forced = True
                logger.warning(f"[{bot_name}] Graceful stop timed out for {project} — killing process group")
                try:
                    if IS_WINDOWS:
                        proc.kill()
                    else:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                break

            elapsed = time.time() - _timeout_base
            effective_hard_timeout = hard_timeout_with_tools if last_tool_time > 0 else hard_timeout
            if elapsed > effective_hard_timeout:
                label = "with-tools" if last_tool_time > 0 else "no-tools"
                logger.error(f"[{bot_name}] Claude hard timeout ({label}, {effective_hard_timeout}s, elapsed {elapsed:.0f}s) for {project}, killing")
                proc.kill()
                return (f"(Claude 실행 시간 초과 - {elapsed:.0f}초 경과)", sid, tool_lines, True)

            if os.name == "nt":
                import threading as _thr
                _line_ready = _thr.Event()
                def _check_readable():
                    try:
                        if proc.stdout.readable():
                            _line_ready.set()
                    except Exception:
                        _line_ready.set()
                _t = _thr.Thread(target=_check_readable, daemon=True)
                _t.start()
                _t.join(timeout=2)
                ready = _line_ready.is_set()
            elif _lines is not None:
                raw = _lines.readline(2)
                ready = raw is not None
            else:
                # 2초 — 조용한 구간(긴 도구 실행 등)에도 멈춤 요청에 빠르게 반응
                ready_list, _, _ = select.select([proc.stdout], [], [], 2)
                ready = bool(ready_list)
            if not ready:
                if proc.poll() is not None:
                    break
                if _live is not None and _await_queued_since and time.time() - _await_queued_since > 30:
                    # 턴은 끝났는데 넣어 둔 메시지를 CLI 가 30초째 안 읽는다 — 입력을 닫아 끝내고, 그 메시지는 평소 대기열로 돌려보낸다
                    logger.warning(f"[live] {project}: queued mid-turn message(s) not picked up 30s after result — closing input")
                    _await_queued_since = 0.0
                    _live.abort()
                    continue
                if time.time() - last_activity_time > stdout_timeout:
                    logger.error(f"[{bot_name}] Claude stdout timeout ({stdout_timeout}s) for {project}, killing")
                    proc.kill()
                    return (f"(Claude 응답 시간 초과 - {stdout_timeout}초 동안 출력 없음)", sid, tool_lines, True)
                # (멈춤 처리는 루프 상단의 stop_event 메커니즘이 담당 — 폴러 스레드가 2초 간격 감지)
                continue

            if _lines is None:
                raw = proc.stdout.readline()
            if not raw:
                break

            last_activity_time = time.time()
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            # 폭주 상한에 걸렸는지 — CLI 가 사람이 읽을 문구로 알려준다(limits.py CAP_MESSAGES).
            # 턴당 1회만 알린다: 같은 상한 메시지가 반복돼 나오므로 채팅이 도배된다.
            if not _cap_notified:
                _cap_label = detect_cap_hit(line)
                if _cap_label:
                    _cap_notified = True
                    logger.warning(f"[limits] {project}: {_cap_label} 상한 도달 — 작업 일부 중단됨")
                    record_cap_hit(project, _cap_label, config)
                    if stream_to_chat:
                        api_request(api_key, "POST", "/api/bot/reply", {
                            "text": cap_notice(_cap_label), "project": project, "is_final": False,
                        })
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = event.get("type", "")

            if _live is not None and etype == "user" and event.get("isReplay"):
                # 넣은 메시지를 에이전트가 읽었다(첫 메시지의 되돌림은 mark_read 가 None)
                _await_queued_since = 0.0
                _read = _live.mark_read(event.get("uuid"))
                if _read:
                    _rids = [m.get("id") for m in _read["msgs"] if not is_automatic(m)]
                    logger.info(f"[live] {project}: mid-turn message read after {time.time() - _read['at']:.1f}s "
                                f"({','.join('#' + str(i) for i in live_turns.entry_ids(_read))})")
                    live_turns.post_state(_rids, "read", project)
                    if not _read.get("auto_only"):
                        # 사람 글 — 새 턴이었다면 받았을 시간을 준다(자동 메시지는 그대로). 앞에서 도구를 썼으면
                        # last_tool_time 이 남아 도구 있는 쪽 제한(더 긴 쪽)을 받는다 — 잘리는 쪽이 아니라 그대로 둔다
                        _timeout_base = time.time()
                continue

            if _live is not None and etype == "control_response":
                # 제어 요청의 답. 우리가 답을 읽는 것은 「대기 중 메시지 거두기」(pv-cancel-N)뿐이다 — 중단의 답은 result 로 판정한다
                if live_turns.on_control_response(_live, event, project, logger) and _await_queued_since and not _live.unread():
                    # 턴은 이미 끝났고 유저가 지운 그 글만 기다리던 중이었다 — 더 읽을 것이 없으니 입력을 닫는다
                    _await_queued_since = 0.0
                    _live.try_finish()
                continue

            if etype == "system" and "session_id" in event:
                new_session_id = event["session_id"]

            if etype == "result":
                _rusage = event.get("usage", {})
                if _rusage and _live is not None:
                    # 스트리밍 입력에서는 한 프로세스가 턴을 여러 번 돌 수 있고(중단 뒤 이어 읽기 등) result 의 usage 는
                    # 그 턴의 것만 담는다(2026-11-30 실측) — 더한다
                    total_usage["input"] += _rusage.get("input_tokens", 0) or 0
                    total_usage["output"] += _rusage.get("output_tokens", 0) or 0
                    total_usage["cache_read"] += _rusage.get("cache_read_input_tokens", 0) or 0
                    total_usage["cache_write"] += _rusage.get("cache_creation_input_tokens", 0) or 0
                elif _rusage:
                    total_usage["input"] = _rusage.get("input_tokens", 0)
                    total_usage["output"] = _rusage.get("output_tokens", 0)
                    total_usage["cache_read"] = _rusage.get("cache_read_input_tokens", 0)
                    total_usage["cache_write"] = _rusage.get("cache_creation_input_tokens", 0)

            if etype == "assistant":
                _amsg = event.get("message", {})
                total_usage["model"] = _amsg.get("model", "") or total_usage["model"]
                # 실행 중 전달에 대한 답(cat <<'PV_SAY')은 도구 줄이 아니라 본문 글로 다룬다 — 바로 보이게 이번 이벤트에서 흘려보낸다.
                msg_content, _said = live_turns.expand_say(_amsg.get("content", []))
                if _said:
                    last_stream_time = 0.0
                    logger.info(f"[live] {project}: mid-turn answer sent to chat ({_said} chars)")
                for block in msg_content:
                    if block.get("type") == "tool_use":
                        last_tool_time = time.time()
                        tool_name = block.get("name", "")
                        tool_input = block.get("input", {})
                        tool_detail = ""
                        if tool_name == "Bash":
                            # 여러 줄 명령(heredoc 등)의 줄바꿈을 한 줄로 접는다 — 줄바꿈이 남으면
                            # 웹이 둘째 줄부터를 본문 텍스트로 오인해 버블에 코드 조각이 섞여 보인다 (2026-08-20)
                            c = " ".join(tool_input.get("command", "").split())
                            tool_detail = f": {c[:80]}" if c else ""
                        elif tool_name in ("Read", "Write", "Edit"):
                            fp = tool_input.get("file_path", "")
                            tool_detail = f": {fp}" if fp else ""
                        elif tool_name in ("Glob", "Grep"):
                            pat = tool_input.get("pattern", "")
                            tool_detail = f": {pat}" if pat else ""
                        elif tool_name == "WebSearch":
                            q = tool_input.get("query", "")
                            tool_detail = f": {q[:60]}" if q else ""
                        elif tool_name == "WebFetch":
                            u = tool_input.get("url", "")
                            tool_detail = f": {u[:60]}" if u else ""
                        if tool_name:
                            tool_lines.append(f"🔧 {tool_name}{tool_detail}")
                            if stream_to_chat:
                                # 주기 틱과 동일한 포맷(도구줄 + 텍스트)으로 보낸다.
                                # 도구줄만 보내면 이미 보이던 중간 텍스트가 사라졌다 되살아나며
                                # 웹 버블이 깜빡인다 (2026-08-20 브랜치 #51).
                                _stream_txt = "\n".join(tool_lines)
                                if response_text:
                                    _stream_txt += "\n\n" + response_text
                                api_request(api_key, "POST", "/api/bot/reply", {
                                    "text": _stream_txt, "project": project, "is_final": False,
                                })
                    elif block.get("type") == "server_tool_use" and block.get("name") == "advisor":
                        # 조언 모델 호출(서버 도구) — 비용이 따로 드는 행동이라 도구줄에 보이게 한다
                        last_tool_time = time.time()
                        tool_lines.append("🔧 Advisor")
                    elif block.get("type") == "text":
                        # 도구 앞뒤의 모든 텍스트를 여기서 수집한다 (유일하게 완전한 소스)
                        _t = block.get("text", "")
                        if _t:
                            if _pending_boundary:
                                if response_text.strip():
                                    response_text = response_text.rstrip() + "\n\n---\n\n"
                                    _seg_start = len(response_text)
                                _pending_boundary = False
                            elif response_text and not response_text.endswith("\n\n"):
                                response_text += "\n\n"
                            response_text += _t

            if etype == "content_block_delta":
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta":
                    response_text += delta.get("text", "")

            now = time.time()
            if stream_to_chat and response_text and (now - last_stream_time) >= stream_interval:
                streaming = "\n".join(tool_lines) + "\n\n" + response_text if tool_lines else response_text
                api_request(api_key, "POST", "/api/bot/reply", {
                    "text": streaming, "project": project, "is_final": False,
                })
                last_stream_time = now

            if etype == "result" and _live is not None and (_interrupt_rid or (
                    event.get("subtype") == "error_during_execution" and time.time() - _interrupt_sent_at < 30)):
                # 중단 제어 요청을 보낸 뒤의 result — 프로세스는 살아 있다. 중단을 처리한 것으로 닫고 감시를 다시 연다.
                # (둘째 조건: 중단이 막 끝난 턴을 지나쳐 이어 돌던 다음 턴에 닿은 경우 — 그 result 도 중단으로 읽는다)
                if _interrupt_rid:
                    _interrupt_rid = None
                    stop_initiated = False
                    stop_event.clear()
                if event.get("is_error"):
                    _interrupt_sent_at = 0.0
                    if "session_id" in event:
                        new_session_id = event["session_id"]
                    _note = _stop_note()
                    _seg = response_text[_seg_start:].strip()
                    result_segments.append(f"{_seg}\n\n{_note}" if _seg else _note)
                    response_text = (response_text.rstrip() + "\n\n" + _note) if response_text.strip() else _note
                    _seg_start = len(response_text)
                    _pending_boundary = True
                    if not _live.try_finish():
                        _await_queued_since = time.time()
                        logger.info(f"[live] {project}: interrupted — {len(_live.unread())} queued mid-turn message(s) continue in the same process")
                    continue
                # (중단이 닿기 전에 턴이 정상으로 끝났다 — 아래 평소 처리로)

            if etype == "result":
                if "session_id" in event:
                    new_session_id = event["session_id"]
                _rtxt = event.get("result")
                if _live is not None:
                    # 턴이 끝났다(오류로 끝난 것도 — 아래 오류 분기가 따로 정리하지 않으면 입력이 열린 채 남는다). 넣었는데 안 읽힌 메시지가 없으면 입력을 닫는다(→ CLI 가 스스로 끝난다 · 백그라운드 작업이
                    # 남았으면 지금처럼 그것을 기다린다). 있으면 CLI 가 같은 프로세스에서 다음 턴으로 이어 읽으니 그 result 를 기다린다.
                    if not _live.try_finish():
                        _await_queued_since = time.time()
                if _rtxt and not event.get("is_error"):
                    # 한 claude -p 턴에서 result 이벤트가 여러 번 올 수 있다
                    # (run_in_background 서브에이전트 완료 시 턴이 재개되며 두 번째 result 발생).
                    # 각 result는 '다른 시각에 끝난' 별개의 발화 → result_segments 에 하나씩 담는다.
                    # 발화 본문은 assistant text 블록에서 이미 수집된 _seg_start 이후 구간이 정본이고,
                    # result 필드는 '마지막 메시지만' 담으므로 **이미 수집된 내용이면 덧붙이지 않는다**
                    # (덧붙이면 마지막 메시지가 두 번 나간다 — 유실 수정과 짝인 중복 가드).
                    _seg = response_text[_seg_start:].strip()
                    _rt = _rtxt.strip()
                    if not _seg:
                        # 이 구간에 assistant 텍스트가 없었다(구형 CLI 등) → result 가 유일한 소스
                        result_segments.append(_rtxt)
                        if response_text.strip():
                            response_text = response_text.rstrip() + "\n\n---\n\n" + _rtxt
                        else:
                            response_text = _rtxt
                    elif _rt and _rt not in _seg:
                        # result 에만 있는 꼬리가 있으면 보존 (정상 경로에선 _seg 가 _rt 를 포함)
                        result_segments.append(_seg + "\n\n" + _rtxt)
                        response_text = response_text.rstrip() + "\n\n" + _rtxt
                    else:
                        result_segments.append(_seg)
                    _seg_start = len(response_text)
                    _pending_boundary = True
                if event.get("is_error"):
                    error_text = str(event.get("error", "")) + str(event.get("result", ""))
                    _err_lc = error_text.lower()
                    # 어떤 분기로 가든 원문을 남긴다. 분기 라벨만 남으면 오분류를 못 잡는다.
                    logger.warning(f"[{bot_name}] CLI error for {project}: {error_text[:300]}")
                    # 이 맥의 CLI/계정이 그 모델을 못 쓴다(표의 새 버전을 옛 CLI 가 못 받거나, 박아 둔 옛 버전이 은퇴한 경우).
                    # 그 ID 를 한동안 접어 두고 종류 이름(CLI 별칭)으로 한 번 더 띄운다 — 그 CLI 가 아는 최신으로 돈다.
                    # 다시 띄운 턴의 model 은 종류 이름이라 이 가지로 또 들어오지 않는다.
                    _fam = model_families.family_of(model)
                    if (_fam in model_families.CLAUDE_FAMILIES and _fam != model
                            and model_families.is_model_unavailable_error(error_text)):
                        model_families.mark_unavailable(model)
                        logger.warning(f"[{bot_name}] [models] {model} unavailable on this machine for {project} → retrying with alias {_fam}")
                        if stream_to_chat:
                            api_request(api_key, "POST", "/api/bot/reply", {
                                "text": f"(이 기기의 Claude 가 {model} 을 받지 못해 {_fam} 으로 다시 시도합니다)",
                                "project": project, "is_final": False,
                            })
                        _reap()
                        _release_semaphore()
                        # 맥락을 붙이기 전의 원문으로 다시 띄운다 — 새 세션 첫 턴이면 맥락이 두 번 붙지 않게
                        return run_claude(_orig_prompt, project, _retry_count, 0,
                            session_key_override=session_key_override, prompt_override=prompt_override,
                            stream_to_chat=stream_to_chat, segments_out=segments_out,
                            model_override=model_override, _limit_retry=_limit_retry)
                    # 529 판정은 '상태코드 모양'일 때만. 예전엔 `"529" in error_text` 라서
                    # 숫자에 529가 우연히 섞이기만 해도 과부하로 오판했다.
                    # (예: "prompt is too long: 195529 tokens" → 컨텍스트 초과인데 과부하로 처리되어
                    #  세션 리셋 대신 같은 요청을 3번 재시도하고, 진짜 원인은 로그에 안 남음)
                    _is_overloaded = (
                        "overloaded" in _err_lc
                        or re.search(r"(?:status|code|error|http)\D{0,10}\b529\b", _err_lc) is not None
                        or "(529)" in error_text
                    )
                    if _is_overloaded:
                        MAX_OVERLOAD_RETRIES = 3
                        wait_times = [10, 30, 60]
                        if _overload_retry < MAX_OVERLOAD_RETRIES:
                            wait = wait_times[_overload_retry]
                            logger.warning(f"[{bot_name}] Overloaded (529) for {project}, retry {_overload_retry + 1}/{MAX_OVERLOAD_RETRIES} in {wait}s: {error_text[:300]}")
                            if stream_to_chat:
                                api_request(api_key, "POST", "/api/bot/reply", {
                                    "text": f"(Anthropic 서버 과부하, {wait}초 후 재시도 {_overload_retry + 1}/{MAX_OVERLOAD_RETRIES}...)", "project": project, "is_final": False,
                                })
                            _reap()
                            _release_semaphore()
                            time.sleep(wait)
                            # D9-B: forward team params on retry
                            return run_claude(prompt, project, _retry_count, _overload_retry + 1,
                                session_key_override=session_key_override, prompt_override=prompt_override, stream_to_chat=stream_to_chat,
                                segments_out=segments_out)
                        return ("(Anthropic 서버 과부하 - 잠시 후 다시 시도해주세요)", new_session_id, tool_lines, False)
                    # 이 계정의 구독이 끝났다 — 옮길 자리가 있으면 옮겨 같은 턴을 다시 돌린다.
                    # 옮길 곳이 없으면(자리 · 훅이 없는 고객 맥 포함) 지금처럼 CLI 원문(결제 안내)이 답으로 나간다.
                    if is_plan_ended_error(error_text) and _switch_seat_and_retry(
                            _seat, _limit_retry, project, api_key, stream_to_chat, plan_ended=True):
                        _reap()
                        _release_semaphore()
                        return run_claude(prompt, project, _retry_count, 0,
                            session_key_override=session_key_override, prompt_override=prompt_override,
                            stream_to_chat=stream_to_chat, segments_out=segments_out,
                            model_override=model_override, _limit_retry=_limit_retry + 1)
                    # 계정 사용 한도 — 세션 리셋도 재시도도 답이 아니다. 모델별이면 갈아타고,
                    # 세션창이면 리셋까지 전역으로 멈춘다. (2026-08-16~18 실사고, limits.py 주석 참조)
                    _limit = detect_usage_limit(error_text)
                    if _limit:
                        record_cap_hit(project, f"계정 한도({_limit['kind']}:{_limit['label']})", config)
                        _reap()
                        _release_semaphore()
                        if _limit["kind"] == "model":
                            _fb = _fallback_model(model) if _limit_retry == 0 else None
                            if _fb:
                                logger.warning(f"[{bot_name}] {model} limit for {project} → falling back to {_fb}")
                                if stream_to_chat:
                                    api_request(api_key, "POST", "/api/bot/reply", {
                                        "text": f"({_limit['label']} 한도 도달 — {_fb} 로 전환해 다시 시도합니다)",
                                        "project": project, "is_final": False,
                                    })
                                return run_claude(prompt, project, _retry_count, 0,
                                    session_key_override=session_key_override, prompt_override=prompt_override,
                                    stream_to_chat=stream_to_chat, segments_out=segments_out,
                                    model_override=_fb, _limit_retry=_limit_retry + 1)
                            return (_limit_dead_end(_limit), new_session_id, tool_lines, False)
                        _moved = _switch_seat_and_retry(_seat, _limit_retry, project, api_key, stream_to_chat)
                        if _moved:
                            return run_claude(prompt, project, _retry_count, 0,
                                session_key_override=session_key_override, prompt_override=prompt_override,
                                stream_to_chat=stream_to_chat, segments_out=segments_out,
                                model_override=model_override, _limit_retry=_limit_retry + 1)
                        start_account_cooldown("세션 한도", _limit.get("resets", ""), account_name, account_config_dir)
                        return (_limit_dead_end(_limit), new_session_id, tool_lines, False)
                    if "could not process image" in error_text.lower() or "invalid_request_error" in error_text.lower():
                        logger.warning(f"[{bot_name}] Image/request error for {project}, resetting session (retry {_retry_count + 1})")
                        conv = _fetch_recent_conversation(project, limit=10)
                        if conv:
                            _save_session_summary(project, f"[이미지 처리 오류로 자동 리셋 — 최근 대화 원본]\n\n{conv}")
                        reset_session(project, key_override=_sid_key)
                        _reap()
                        _release_semaphore()
                        if _retry_count >= MAX_CONTEXT_OVERFLOW_RETRIES:
                            return ("(이미지 처리 오류 - 세션이 초기화되었습니다. 다시 말씀해주세요.)", None, tool_lines, False)
                        return run_claude(prompt, project, _retry_count + 1, 0,
                            session_key_override=session_key_override, prompt_override=prompt_override, stream_to_chat=stream_to_chat,
                                segments_out=segments_out)
                    if "context" in error_text.lower() or "prompt is too long" in error_text.lower():
                        logger.warning(f"[{bot_name}] Context overflow for {project}, resetting (retry {_retry_count + 1})")
                        conv = _fetch_recent_conversation(project, limit=10)
                        if conv:
                            _save_session_summary(project, f"[컨텍스트 오버플로우로 자동 리셋 — 최근 대화 원본]\n\n{conv}")
                        reset_session(project, key_override=_sid_key)
                        _reap()
                        _release_semaphore()
                        if _retry_count >= MAX_CONTEXT_OVERFLOW_RETRIES:
                            return ("(컨텍스트 초과 - 최대 재시도 횟수 초과)", None, tool_lines, False)
                        return run_claude(prompt, project, _retry_count + 1, 0,
                            session_key_override=session_key_override, prompt_override=prompt_override, stream_to_chat=stream_to_chat,
                                segments_out=segments_out)
                    if _text_signals_auth_expired(error_text):
                        # Do NOT touch credentials/Keychain — Claude CLI manages its own token
                        # refresh, and deleting the Keychain entry can destroy the only valid
                        # credential source (file may be expired while Keychain is valid).
                        logger.warning(f"[{bot_name}] Auth expired for {project}: starting self-service re-login {_auth_diag(_spawn_concurrency)}")
                        proc.kill()
                        _release_semaphore()
                        return (_trigger_relogin(project, account_config_dir), new_session_id, tool_lines, False)

        proc.wait(timeout=300)

        stderr_output = proc.stderr.read().decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 and not response_text:
            logger.error(f"[{bot_name}] Claude exited {proc.returncode}: {stderr_output[:500]}")
            if advisor_model and stderr_blames_advisor(stderr_output):
                # --advisor 때문에 CLI 가 뜨지 못했다(구형 CLI 가 플래그를 모르거나 그 모델이 막힘).
                # 켜 둔 값 하나가 이 담당의 모든 턴을 죽이지 않도록 값을 걷어내고 플래그 없이 한 번 다시 띄운다.
                logger.warning(f"[{bot_name}] CLI rejected --advisor {advisor_model} for {project} — clearing and retrying without it")
                clear_advisor(project, f"CLI rejected --advisor {advisor_model}")
                _release_semaphore()
                _r = run_claude(_orig_prompt, project, _retry_count, 0,
                    session_key_override=session_key_override, prompt_override=prompt_override,
                    stream_to_chat=stream_to_chat, segments_out=segments_out,
                    model_override=model_override, _limit_retry=_limit_retry, _skip_advisor=True)
                if _r[0] == SHUTDOWN_INTERRUPTED:
                    # 워커가 이 값을 문자열 일치로 본다(큐에 남겨 재개) — 앞에 글을 붙이면 센티널이 깨진다
                    return _r
                _note = f"(조언 모델 {advisor_model} 을 이 기기의 Claude 가 받지 못해 껐습니다.)"
                if segments_out:
                    segments_out[0] = f"{_note}\n\n{segments_out[0]}"
                return (f"{_note}\n\n{_r[0]}", _r[1], _r[2], _r[3])
            if "context" in stderr_output.lower() or "prompt is too long" in stderr_output.lower():
                logger.warning(f"[{bot_name}] Context overflow (stderr) for {project}, resetting (retry {_retry_count + 1})")
                conv = _fetch_recent_conversation(project, limit=10)
                if conv:
                    _save_session_summary(project, f"[컨텍스트 오버플로우(stderr)로 자동 리셋 — 최근 대화 원본]\n\n{conv}")
                reset_session(project, key_override=_sid_key)
                _release_semaphore()
                if _retry_count >= MAX_CONTEXT_OVERFLOW_RETRIES:
                    return ("(컨텍스트 초과 - 최대 재시도 횟수 초과)", None, tool_lines, False)
                return run_claude(prompt, project, _retry_count + 1, 0,
                    session_key_override=session_key_override, prompt_override=prompt_override, stream_to_chat=stream_to_chat,
                                segments_out=segments_out)
            if "no conversation found" in stderr_output.lower():
                logger.warning(f"[{bot_name}] Invalid session for {project}, clearing and retrying")
                # 기록 파일을 잃은 세션은 요약을 시킬 수 없다 — 최근 대화 발췌를 인계 메모로 남기고 넘어간다.
                # 전에는 이 길만 저장이 없어 새 세션이 빈손으로 열렸다(2026-12-03~04 사주 이사 4건).
                # 메모를 읽는 세션만: 팀 세션 키의 세션 · 칸반 카드 · 데모는 인계 메모를 받지 않는다(쓰면 본 세션 메모를 덮거나 헛쓰기).
                if session_key_override is None and not is_kanban and not is_demo:
                    try:
                        save_lost_session_memo(project)
                    except Exception as e:
                        logger.error(f"[{bot_name}] Lost-session memo failed for {project}: {e}")
                reset_session(project, key_override=_sid_key)
                _release_semaphore()
                if _retry_count >= MAX_CONTEXT_OVERFLOW_RETRIES:
                    return ("(세션 오류 - 최대 재시도 횟수 초과)", None, tool_lines, False)
                return run_claude(prompt, project, _retry_count + 1, 0,
                    session_key_override=session_key_override, prompt_override=prompt_override, stream_to_chat=stream_to_chat,
                                segments_out=segments_out)
            if is_plan_ended_error(stderr_output) and _switch_seat_and_retry(
                    _seat, _limit_retry, project, api_key, stream_to_chat, plan_ended=True):
                _release_semaphore()
                return run_claude(prompt, project, _retry_count, 0,
                    session_key_override=session_key_override, prompt_override=prompt_override,
                    stream_to_chat=stream_to_chat, segments_out=segments_out,
                    model_override=model_override, _limit_retry=_limit_retry + 1)
            # 한도 문구가 stderr 로만 새는 경우(스트림에 result 이벤트가 안 온 턴)도 같이 잡는다
            _limit = detect_usage_limit(stderr_output)
            if _limit:
                record_cap_hit(project, f"계정 한도(stderr:{_limit['kind']})", config)
                _release_semaphore()
                if _limit["kind"] == "session":
                    if _switch_seat_and_retry(_seat, _limit_retry, project, api_key, stream_to_chat):
                        return run_claude(prompt, project, _retry_count, 0,
                            session_key_override=session_key_override, prompt_override=prompt_override,
                            stream_to_chat=stream_to_chat, segments_out=segments_out,
                            model_override=model_override, _limit_retry=_limit_retry + 1)
                    # account_name 을 빼먹으면 "default" 슬롯에 걸린다 — 정작 막힌 계정은
                    # 계속 헛스폰하고 멀쩡한 default 프로젝트 전체가 멈춘다(스폰 검사는
                    # account_name 으로 조회한다). 738행 stream 경로와 반드시 같은 키.
                    start_account_cooldown("세션 한도", _limit.get("resets", ""), account_name, account_config_dir)
                elif _limit_retry == 0 and _fallback_model(model):
                    _fb = _fallback_model(model)
                    logger.warning(f"[{bot_name}] {model} limit (stderr) for {project} → falling back to {_fb}")
                    return run_claude(prompt, project, _retry_count, 0,
                        session_key_override=session_key_override, prompt_override=prompt_override,
                        stream_to_chat=stream_to_chat, segments_out=segments_out,
                        model_override=_fb, _limit_retry=_limit_retry + 1)
                return (_limit_dead_end(_limit), new_session_id, tool_lines, False)
            # stderr 에 인증만료 텍스트가 직접 보이면 즉시 재로그인
            if _text_signals_auth_expired(stderr_output):
                logger.warning(f"[{bot_name}] Auth expired (stderr) for {project}: starting self-service re-login {_auth_diag(_spawn_concurrency)}")
                _release_semaphore()
                return (_trigger_relogin(project, account_config_dir), new_session_id, tool_lines, False)
            # 원인 불명(exit≠0 & stderr 빈값 & 응답 빈값) → plain 프로브로 인증만료 확정 (hoon 사례)
            if not stderr_output and _probe_auth_expired(account_config_dir):
                logger.warning(f"[{bot_name}] Auth expired (probe) for {project}: starting self-service re-login {_auth_diag(_spawn_concurrency)}")
                _release_semaphore()
                return (_trigger_relogin(project, account_config_dir), new_session_id, tool_lines, False)
            return (f"(Claude 오류: exit {proc.returncode})", new_session_id, tool_lines, False)

        if not response_text:
            response_text = "(작업 완료)" if tool_lines else "(응답 없음)"

        response_text = _strip_ansi(response_text)

        # ── 멈춤으로 끝난 턴: 정직한 중단 보고 (계획서 D5/D6/D7) ──
        if stop_initiated:
            note = _stop_note()
            if stop_forced:
                # 강제 킬 — 세션 transcript 가 온전치 않을 수 있으니 다음 턴에 상태확인 가드 주입
                mark_interrupted(project)
            result_segments.append(note)
            response_text = (response_text.rstrip() + "\n\n" + note) if response_text.strip() else note

        if response_text.strip().lower() == "prompt is too long" and _retry_count < MAX_CONTEXT_OVERFLOW_RETRIES:
            logger.warning(f"[{bot_name}] Prompt too long for {project}, resetting (retry {_retry_count + 1})")
            conv = _fetch_recent_conversation(project, limit=10)
            if conv:
                _save_session_summary(project, f"[프롬프트 초과로 자동 리셋 — 최근 대화 원본]\n\n{conv}")
            reset_session(project, key_override=_sid_key)
            _release_semaphore()
            return run_claude(prompt, project, _retry_count + 1, 0,
                session_key_override=session_key_override, prompt_override=prompt_override, stream_to_chat=stream_to_chat,
                                segments_out=segments_out)

        if new_session_id:
            # D7: save session by overridden key when team member
            _save_key = session_key_override or session_key(project)
            update_session_by_key(_save_key, new_session_id, account=account_name, seat_dir=account_config_dir)
            # 브랜치 세션 ID를 DB에도 동기화
            if is_branch and new_session_id != sid and not session_key_override:
                from daemon.branches import update_branch_session
                update_branch_session(int(project.split(":")[1]), new_session_id)

        if segments_out is not None:
            # response_text 와 동일하게 ANSI 이스케이프를 벗긴다.
            # (안 벗기면 발화가 2개 이상일 때만 raw escape 가 채팅에 노출되는 불일치가 생김)
            segments_out[:] = [t for t in (_strip_ansi(s).strip() for s in result_segments) if t]

        # 정상 완료 = 이 시점엔 access token 이 유효했다는 뜻 (토큰 신선도 기준점)
        g.last_claude_ok = time.time()
        # 한도도 풀렸다는 뜻 — 쿨다운이 걸려 있었다면(카나리아 통과) 즉시 해제
        clear_account_cooldown(account_name)
        return (response_text, new_session_id, tool_lines, False)

    except subprocess.TimeoutExpired:
        proc.kill()
        logger.error(f"[{bot_name}] Claude timed out for {project}")
        return ("(Claude 응답 시간 초과)", sid, [], True)
    except Exception as e:
        logger.error(f"[{bot_name}] Claude error: {e}")
        return (f"(Claude 실행 오류: {e})", sid, [], False)
    finally:
        if total_usage.get("model"):
            try:
                api_request(api_key, "POST", "/api/usage", body={
                    "project": project,
                    "model": total_usage["model"],
                    "input_tokens": total_usage["input"],
                    "output_tokens": total_usage["output"],
                    "cache_read_tokens": total_usage["cache_read"],
                    "cache_write_tokens": total_usage["cache_write"],
                    "msg_id": getattr(g.turn_tl, "msg_id", None),
                })
            except Exception as e:
                logger.warning(f"[{bot_name}] Usage report failed: {e}")
        if _counted:
            with g.claude_inflight_lock:
                g.claude_inflight -= 1
        try:
            _release_semaphore()
        except ValueError:
            pass


def rewrite_for_voice(text: str) -> str:
    """Rewrite Claude response via Haiku for voice-friendly output."""
    if not config.get("rewriter_enabled", False):
        return text
    if len(text) < 20:
        return text
    try:
        model = config.get("rewriter_model", "haiku")
        effort = config.get("rewriter_effort", "low")
        timeout = config.get("rewriter_timeout_sec", 25)

        cmd = [
            CLAUDE_CMD, "-p",
            "--model", model,
            "--effort", effort,
            "--dangerously-skip-permissions",
        ]

        prompt_file = Path(config.get(
            "rewriter_prompt_file",
            "~/.claude-daemon/rewriter_prompt.txt"
        )).expanduser()
        if prompt_file.exists():
            cmd.extend(["--append-system-prompt-file", str(prompt_file)])

        cmd.append(text)

        result = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=timeout, cwd=os.path.expanduser("~"),
            env=build_claude_env(config),
            shell=IS_WINDOWS,
        )

        rewritten = _strip_ansi(result.stdout.strip())
        if rewritten:
            logger.info(f"Rewriter: {len(text)} → {len(rewritten)} chars")
            return rewritten
        return text
    except subprocess.TimeoutExpired:
        logger.warning("Rewriter timed out, using original text")
        return text
    except Exception as e:
        logger.warning(f"Rewriter error: {e}, using original text")
        return text


# ─── Codex CLI execution ───────────────────────────────────────

# Codex 모델별 지원 effort — 웹 lib/modelCatalog.ts 의 동일 표와 맞춘다.
# (코덱스 CLI 가 서버에서 받아오는 ~/.codex/models_cache.json 기준)
# persistent(2026-12-18, GPT-6.3 Astra 부터): 「오래 걸리는 일을 계속 붙잡는」 단계. 순서의 맨 끝에 둬서, 이 단계가 없는 모델에서는
# 한 단계씩 내려 ultra · max 로 돈다. 턴 길이는 강도와 무관하게 데몬 제한(출력 없는 시간 · 전체 시간)이 그대로 끊는다.
_CODEX_EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]
_CODEX_FULL = ["low", "medium", "high", "xhigh", "max", "ultra"]
_CODEX_PERSISTENT = _CODEX_FULL + ["persistent"]
_CODEX_NO_ULTRA = ["low", "medium", "high", "xhigh", "max"]
_CODEX_BASIC = ["low", "medium", "high", "xhigh"]
CODEX_MODEL_EFFORTS = {
    "gpt-6.3-astra": _CODEX_PERSISTENT,   # 2026-12-18 웹 목록 등재분 — 서버 목록(models_cache.json)에 persistent 가 있는 첫 모델
    "gpt-6.2-astra": _CODEX_FULL,   # 2026-11-18 웹 목록 등재분 — effort 표는 GPT-6 Astra 와 같다고 둔다(웹과 같은 가정)
    "gpt-6.2-sol": _CODEX_FULL,
    "gpt-6.1-terra": _CODEX_FULL,   # 2026-12-18 웹 목록 등재분
    "gpt-6.1-sol": _CODEX_FULL,
    "gpt-6-astra": _CODEX_FULL,
    "gpt-6-sol": _CODEX_FULL,
    "gpt-6-luna": _CODEX_NO_ULTRA,
    "gpt-5.6-sol": _CODEX_FULL,
    "gpt-5.6-terra": _CODEX_FULL,
    "gpt-5.6-luna": _CODEX_NO_ULTRA,
    "gpt-5.5": _CODEX_BASIC,
    "gpt-5.4-mini": _CODEX_BASIC,
}


def _codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


_CODEX_DAY_MIN = 1440


def _finite_number(value) -> bool:
    """유한한 수인가 — bool · nan · inf 는 아니다 (세션 기록은 남이 쓴 파일이라 값의 꼴을 믿지 않는다)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _codex_usage_windows(rl: dict) -> dict:
    """rate_limits 의 한도 창(primary · secondary)을 배너의 두 칸(session · week)에 나눠 담는다.

    primary/secondary 라는 자리는 창 길이를 보장하지 않는다. 2026-09 부터 Pro · Business 는 primary 가 7일 창
    (window_minutes=10080) 하나뿐이고 secondary 가 없다. 무료는 30일 창(43200)이다. 자리로 가르면 7일 창이 「5시간」 칸에 들어간다
    (2026-12-20 Sean 신고 — 20일인데 5시간 한도 리셋이 22일로 보임).
    그래서 창 길이로 가른다: 하루 미만 → session 칸, 하루 이상 → week 칸. 두 창이 같은 쪽이면 뒤의 것을 남은 칸에 둔다.
    길이를 모르는 창은 예전처럼 자리로 담되 길이 칸(*_window_min)을 비운다 — 화면은 길이 칸으로 이름을 붙이므로
    「5시간」이라고 단정하지 않는다. 값을 버리지는 않는다: 좌석 고르기(codex_seats)가 이 사용률로 기준을 본다.
    """
    slots: dict = {"session": None, "week": None}
    for pos, by_position in (("primary", "session"), ("secondary", "week")):
        window = rl.get(pos)
        if not isinstance(window, dict):
            continue
        pct = window.get("used_percent")
        if not _finite_number(pct):
            continue  # 사용률이 없는 창은 보여 줄 것이 없다 — 칸을 차지하지 않게 한다
        minutes = window.get("window_minutes")
        if not _finite_number(minutes) or minutes <= 0:
            minutes = None
        want = by_position if minutes is None else ("session" if minutes < _CODEX_DAY_MIN else "week")
        other = "week" if want == "session" else "session"
        slot = want if slots[want] is None else (other if slots[other] is None else None)
        if slot is None:
            continue
        resets = window.get("resets_at")
        reset_iso = None
        if _finite_number(resets):
            try:
                reset_iso = datetime.fromtimestamp(resets, tz=timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                reset_iso = None  # 달력 밖의 시각 — 사용률만 남긴다
        slots[slot] = (round(pct), reset_iso, int(minutes) if minutes is not None else None)
    out = {}
    for name in ("session", "week"):
        pct, reset_iso, minutes = slots[name] or (None, None, None)
        out[f"{name}_pct"] = pct
        out[f"{name}_reset"] = reset_iso
        out[f"{name}_window_min"] = minutes
    return out


def _codex_window_name(minutes) -> str:
    """로그용 창 이름 — 300 → 5h, 10080 → 7d, 길이를 모르면 ?."""
    if not _finite_number(minutes) or minutes <= 0:
        return "?"
    if minutes < _CODEX_DAY_MIN:
        return f"{minutes / 60:g}h"
    return f"{minutes / _CODEX_DAY_MIN:g}d"


def _read_codex_usage(session_id: str | None, home: str | None = None) -> tuple[dict | None, dict | None]:
    """코덱스 세션 기록(rollout)에서 한도·토큰 사용량을 읽어 (limits, tokens) 반환.

    `codex exec --json` 스트림에는 한도 정보가 실려오지 않는다. 대신 코덱스가 남기는
    rollout JSONL 안에 `token_count` 이벤트로 rate_limits 와 누적 토큰이 들어 있어,
    턴이 끝난 뒤 그 파일의 마지막 값을 읽는다. (추가 API 호출 없음)

    한도에 막혀 턴이 실패한 경우 primary/secondary 가 null 이고
    rate_limit_reached_type 만 채워져 오므로, 그 값을 blocked_reason 으로 넘긴다.
    창을 두 칸에 나눠 담는 규칙은 _codex_usage_windows (자리가 아니라 창 길이로 가른다).
    """
    if not session_id:
        return None, None
    try:
        pattern = os.path.join(home or _codex_home(), "sessions", "**", f"*{session_id}*.jsonl")
        paths = glob.glob(pattern, recursive=True)
        if not paths:
            return None, None
        path = max(paths, key=os.path.getmtime)
        last = None
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if '"rate_limits"' in line:
                    last = line
        if not last:
            return None, None
        payload = json.loads(last).get("payload", {})
        rl = payload.get("rate_limits") or {}
        info = payload.get("info") or {}
        windows = _codex_usage_windows(rl)
    except Exception as e:
        logger.warning(f"[codex] usage read failed: {e}")
        return None, None

    limits = {
        **windows,
        "plan_type": rl.get("plan_type"),
        "blocked_reason": rl.get("rate_limit_reached_type"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    return limits, (info.get("total_token_usage") or None)


def _report_codex_usage(api_key: str, project: str, model: str | None, session_id: str | None,
                        home: str | None = None, seat: str | None = None):
    """코덱스 한도를 배너용으로, 토큰 사용량을 사용량 집계로 보고. 실패해도 턴에 영향 없음.
    home · seat 은 이 턴이 돈 좌석(codex_seats) — 그 좌석의 세션 기록과 로그인에서 읽고, 좌석별 한도로도 적어 둔다."""
    limits, tokens = _read_codex_usage(session_id, home)
    if limits:
        limits["model"] = model
        limits["account"] = _codex_account_email(home)
        if seat:
            codex_seats.record(seat, limits)
        try:
            api_request(api_key, "PATCH", "/api/bot/status",
                        body={"codex_usage_limits": limits}, timeout=10)
        except Exception as e:
            logger.warning(f"[codex] usage report failed: {e}")
    if tokens:
        try:
            api_request(api_key, "POST", "/api/usage", body={
                "project": project,
                "model": model or "codex",
                "input_tokens": tokens.get("input_tokens", 0),
                "output_tokens": tokens.get("output_tokens", 0),
                "cache_read_tokens": tokens.get("cached_input_tokens", 0),
                "cache_write_tokens": tokens.get("cache_write_input_tokens", 0),
                "msg_id": getattr(g.turn_tl, "msg_id", None),
            })
        except Exception as e:
            logger.warning(f"[codex] token report failed: {e}")
    if limits:
        shown = [
            f"{_codex_window_name(limits.get(f'{name}_window_min'))}={limits[f'{name}_pct']}%"
            for name in ("session", "week") if limits.get(f"{name}_pct") is not None
        ]
        logger.info(
            f"[codex] usage{f' seat={seat}' if seat else ''}: " + (" ".join(shown) or "unavailable")
            + (f" BLOCKED={limits['blocked_reason']}" if limits.get("blocked_reason") else "")
        )


def _codex_account_email(home: str | None = None) -> str | None:
    """코덱스가 로그인한 ChatGPT 계정 이메일 (배너 표시용). 토큰 값은 다루지 않는다."""
    try:
        with open(os.path.join(home or _codex_home(), "auth.json"), "r", encoding="utf-8") as f:
            tok = (json.load(f).get("tokens") or {}).get("id_token")
        if not tok:
            return None
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("email")
    except Exception:
        return None


def _resolve_codex_effort(effort: str | None, model: str | None) -> str | None:
    """UI effort 값을 해당 Codex 모델이 실제 지원하는 값으로 보정. 넘길 값이 없으면 None.

    미지원 값이면 지원되는 값 중 한 단계씩 낮춰 가장 가까운 값을 쓴다
    (예: GPT-5.5 에 ultra 요청 → xhigh). 표에 없는 신규 모델은 그대로 통과시킨다.
    """
    if not effort:
        return None
    e = str(effort).strip().lower()
    if e == "minimal":  # 예전 UI 잔재 — 현재 어떤 Codex 모델도 지원하지 않음
        e = "low"
    if e not in _CODEX_EFFORT_ORDER:
        return None
    supported = CODEX_MODEL_EFFORTS.get(model or "")
    if not supported:
        return e
    if e in supported:
        return e
    for cand in reversed(_CODEX_EFFORT_ORDER[:_CODEX_EFFORT_ORDER.index(e)]):
        if cand in supported:
            return cand
    return supported[0]


_AGENTS_MD_MARKER_START = "<!-- PETERVOICE-DAEMON-PROMPT-START -->"
_AGENTS_MD_MARKER_END = "<!-- PETERVOICE-DAEMON-PROMPT-END -->"
# 예전 데몬이 쓴 모양: 표지가 각각 한 줄을 통째로 차지한다
_AGENTS_MD_BLOCK_RE = re.compile(
    r"^[ \t]*" + re.escape(_AGENTS_MD_MARKER_START) + r"[ \t]*\r?\n"
    r"(?:.*?\r?\n)??"
    r"[ \t]*" + re.escape(_AGENTS_MD_MARKER_END) + r"[ \t]*\r?$",
    re.DOTALL | re.MULTILINE,
)


def _strip_agents_md_block(project_dir: str) -> str:
    """예전 데몬이 프로젝트 폴더 AGENTS.md 에 써 둔 프롬프트 스냅샷(표지 사이 블록)을 걷어낸다.

    2026-11-23 부터 코덱스 지침은 파일이 아니라 stdin 으로 넘긴다(아래 _codex_ctx_*). 그런데 코덱스는
    실행할 때마다(resume 포함) 작업 폴더의 AGENTS.md 를 다시 읽는다(0.171 실측). 쓰기만 멈추고 블록을
    남기면 낡은 지침을 끝없이 읽고, 같은 폴더를 쓰는 다른 브랜치의 역할이 섞인다 → 코덱스를 띄우기 전에
    데몬 블록만 걷어낸다. 예전에도 이 블록은 턴마다 통째로 덮어쓰던 자리다.

    - 표지는 **줄 전체가 표지일 때만** 인정한다(예전 데몬이 쓴 모양). 본문에서 표지 문자열을 언급만 한 파일은 안 건드린다.
    - 시작 표지만 있고 끝 표지가 없으면 지우지 않는다(어디까지가 데몬 것인지 알 수 없다) → "unterminated".
    - 표지 밖(유저가 직접 쓴 내용)과 줄바꿈 방식은 그대로 둔다. 블록을 빼면 아무것도 남지 않을 때만 파일을 지운다
      (그 파일은 데몬이 만든 것이다).
    반환: "none" | "stripped" | "removed" | "unterminated" | "error".
    """
    agents_path = os.path.join(project_dir, "AGENTS.md")
    try:
        if not os.path.isfile(agents_path):
            return "none"
        with open(agents_path, "r", encoding="utf-8", newline="") as f:
            existing = f.read()
        if _AGENTS_MD_MARKER_START not in existing:
            return "none"
        rest, n = _AGENTS_MD_BLOCK_RE.subn("\x00", existing)
        if not n:
            if re.search(r"(?m)^[ \t]*" + re.escape(_AGENTS_MD_MARKER_START) + r"[ \t]*\r?$", existing):
                logger.warning(f"Daemon prompt block in {agents_path} has no end marker — left untouched")
                return "unterminated"
            return "none"
        nl = "\r\n" if "\r\n" in existing else "\n"
        # 블록이 있던 자리(\x00) 앞뒤의 빈 줄을 한 줄 간격으로 잇는다
        parts = [p for p in (seg.strip("\r\n") for seg in rest.split("\x00")) if p.strip()]
        rest = (nl + nl).join(parts)
        if not rest.strip():
            if os.path.islink(agents_path):
                # 링크는 지우지 않는다(다른 파일을 가리킨다) — 내용만 비운다
                with open(agents_path, "w", encoding="utf-8", newline="") as f:
                    f.write("")
                return "stripped"
            os.remove(agents_path)
            return "removed"
        with open(agents_path, "w", encoding="utf-8", newline="") as f:
            f.write(rest + nl)
        return "stripped"
    except Exception as e:
        logger.warning(f"Failed to strip daemon block from {agents_path}: {e}")
        return "error"


# 코덱스 지침 전달(2026-11-23): 프로젝트 폴더에 파일을 쓰지 않고 stdin 으로 대화에 넣는다 (제미나이와 같은 처방).
#  - 새 세션 첫 턴: 지침 + 세션 맥락 + 유저 메시지를 stdin 으로 (PROMPT 자리에 "-").
#  - 재개 턴: 세션이 기억하므로 유저 메시지만 argv 로. 단 두 경우엔 지침을 다시 넣는다 —
#      legacy  : 표식(ctx_hash)이 없는 세션 = AGENTS.md 시절 세션. 지침을 대화로 받은 적이 없다.
#      refresh : 지침이 바뀌었다(해시 다름). 대화가 불어나지 않게 최소 간격(기본 6시간)을 둔다.
#  - 한계: 코덱스가 긴 대화를 자동 압축하면 stdin 으로 넣은 지침이 요약될 수 있다(제미나이와 같음). `/reset` 으로 회복.
_CODEX_CTX_OPEN = "<petervoice_system_instructions>"
_CODEX_CTX_CLOSE = "</petervoice_system_instructions>"
_CODEX_CTX_REFRESH_MIN_SEC = 6 * 3600


def _codex_ctx_hash(stable: str) -> str:
    return hashlib.sha256((stable or "").encode("utf-8")).hexdigest()[:16]


def _codex_ctx_decision(stable: str, sid: str | None, sess_ctx: dict, now: float,
                        min_refresh_sec: float = _CODEX_CTX_REFRESH_MIN_SEC) -> tuple[bool, str, str]:
    """이 턴에 지침을 stdin 으로 넣을지: (넣는다?, 사유, 해시).
    사유: new | legacy | refresh | same | throttled | empty. stable = 세션 맥락을 뺀 지침 본문."""
    if not (stable or "").strip():
        return (False, "empty", "")
    h = _codex_ctx_hash(stable)
    if not sid:
        return (True, "new", h)
    stored = (sess_ctx or {}).get("ctx_hash")
    if not stored:
        return (True, "legacy", h)
    if stored == h:
        return (False, "same", h)
    fed_at = (sess_ctx or {}).get("ctx_fed_at") or 0
    if now - float(fed_at) >= min_refresh_sec:
        return (True, "refresh", h)
    return (False, "throttled", h)


def _codex_ctx_payload(instructions: str, prompt: str, mode: str) -> str:
    """stdin 으로 넘길 한 덩어리: 머리말 + 지침(태그) + 유저 메시지."""
    if mode == "new":
        head = ("아래 태그 안은 피터보이스가 넣은 시스템 지침입니다(유저가 쓴 글이 아닙니다). "
                "이 대화 전체에 적용됩니다. 닫는 태그 뒤가 유저의 메시지입니다.")
    else:
        head = ("아래 태그 안은 피터보이스가 넣은 최신 시스템 지침입니다(유저가 쓴 글이 아닙니다). "
                "앞서 받은 지침이 있으면 이것으로 대체하고, 이 대화의 이후 턴 전체에 적용합니다. "
                "닫는 태그 뒤가 유저의 메시지입니다.")
    return f"{head}\n{_CODEX_CTX_OPEN}\n{instructions}\n{_CODEX_CTX_CLOSE}\n\n{prompt}"


# 코덱스 --json 의 item 가운데 도구가 아닌 것. 여기 없는 종류는 도구를 쓴 것으로 친다 — 0.180.0 에서 셸 명령의 이름이
# command → command_execution 으로 바뀐 뒤 도구를 쓴 턴이 전부 「도구 없음」으로 판정돼 1800초가 아니라 900초에 끊겼다
# (2026-12-29, evolution D-20261229-1). 이름이 또 바뀌면 상한은 그대로 길고, 모르는 이름이 로그에 한 번 남는다.
_CODEX_PLAIN_ITEMS = frozenset({"agent_message", "reasoning", "todo_list", "hook_prompt", "error"})
# 도구는 맞지만 보일 줄이 없는(또는 아직 없는) 것 — tool_call 은 다른 도구를 감싸는 껍데기다. 0.180.0 실행 파일의 이름 목록과 맞췄다
_CODEX_SILENT_TOOLS = frozenset({"tool_call", "web_search", "function_call_output", "sub_agent_activity"})
_CODEX_SHELL_WRAP = re.compile(r"^\S*/(?:zsh|bash|sh) -l?c (.+)$", re.S)


def _codex_tool_line(item: dict) -> tuple[bool, str | None]:
    """코덱스 item 하나 → (도구를 쓴 것인가, 채팅에 보일 도구 줄). 보일 것이 없으면 줄은 None
    (web_search 는 시작할 때 검색어가 비어 있고 끝날 때 온다)."""
    kind = item.get("type") or ""
    if not kind or kind in _CODEX_PLAIN_ITEMS:
        return False, None
    if kind in ("command_execution", "command"):   # command · exec_command 는 옛 코덱스의 이름
        cmd = item.get("command") or item.get("exec_command") or ""
        cmd = " ".join(map(str, cmd)) if isinstance(cmd, list) else str(cmd)
        wrapped = _CODEX_SHELL_WRAP.match(cmd)   # 코덱스가 붙인 `/bin/zsh -lc '…'` 는 벗기고 보인다
        if wrapped and len(cmd) > 2000:   # 파일을 통째로 써 넣는 긴 명령 — shlex 는 길이의 제곱으로 느려져(1MB 12초) 앞부분만 본다
            cmd = wrapped[1][:2000].lstrip("'\"")
        elif wrapped:
            try:
                parts = shlex.split(wrapped[1])
            except ValueError:
                parts = []
            cmd = parts[0] if len(parts) == 1 else wrapped[1]
        return True, f"🔧 Shell: {' '.join(cmd.split())[:80]}"
    if kind == "file_change":
        paths = [str(c.get("path") or "") for c in item.get("changes") or [] if isinstance(c, dict)] or [str(item.get("file_path") or "")]
        return True, f"🔧 FileChange: {paths[0]}" + (f" 외 {len(paths) - 1}개" if len(paths) > 1 else "")
    if kind == "mcp_tool_call":   # 인자는 보이지 않는다 — 대화 내용이 그대로 들어 있을 수 있다
        return True, f"🔧 {'.'.join(str(x) for x in (item.get('server'), item.get('tool')) if x) or 'MCP'}"
    if kind == "web_search":
        query = " ".join(str(item.get("query") or "").split())
        return True, f"🔧 WebSearch: {query[:60]}" if query else None
    return True, None


def _codex_session_lost(stderr: str) -> bool:
    """코덱스가 이어받을 세션을 못 찾았거나 세션을 못 열었는가 — 그러면 세션을 비우고 새 세션으로 다시 돈다.

    0.180 은 세션 기록 파일이 없으면 `thread/resume failed: no rollout found for thread id …` 라고 한다. 이 문구에는
    「session」도 「not found」도 없어서 2026-12-25 까지는 오류를 그대로 돌려줬고, 그 담당은 /reset 전까지 매 턴 실패했다."""
    low = (stderr or "").lower()
    return "session" in low or "not found" in low or "no rollout found" in low or "thread/resume" in low


def run_codex(prompt: str, project: str, _retry_count: int = 0) -> tuple[str, str | None, list[str], bool]:
    """Run Codex CLI and return (response_text, session_id, tool_lines)."""
    api_key = config["api_key"]
    _orig_prompt = prompt  # 아래에서 새 세션이면 대화 맥락을 앞에 붙인다 — 다시 돌릴 때는 원문으로

    # Resolve project directory (same logic as run_claude)
    is_branch = project.startswith("branch:")
    is_kanban = project.startswith("kanban:")
    if is_branch:
        from daemon.branches import fetch_branch, build_branch_prompt, build_branch_context, ensure_branch_folder
        branch_id = int(project.split(":")[1])
        branch_data = ensure_branch_folder(fetch_branch(branch_id))  # 새 브랜치면 자기 폴더 배정
        real_project = branch_data.get("project_id", "general") if branch_data else "general"
        # 자기 작업 폴더가 있는 브랜치(프로젝트에서 넣은 것)는 그 폴더에서 돈다 — get_project_dir 가 처리
        project_dir = (use_branch_directory(project, branch_data["directory"])
                       if (branch_data or {}).get("directory") else get_project_dir(real_project))
    elif is_kanban:
        from daemon.kanban import build_kanban_prompt, _fetch_kanban_card
        kanban_card_id = int(project.split(":")[1])
        kanban_card = _fetch_kanban_card(kanban_card_id)
        real_project = kanban_card.get("project_id", "general") if kanban_card else "general"
        project_dir = _kanban_card_dir(kanban_card) or get_project_dir(real_project)
    else:
        project_dir = get_project_dir(project)

    sid = get_codex_session_id(project)

    settings_project = real_project if (is_branch or is_kanban) else project

    # 좌석 고르기 (codex_seats) — ~/.codex-seats/seats.json 이 없는 맥은 seat 이 None 이고 지금처럼 기본 폴더로 돈다.
    seat, codex_home = None, None
    # 좌석 기능을 켜기 전에 만든 세션은 좌석 표시가 없다 — 기본 폴더가 좌석 폴더로 가는 링크였다면 그 좌석 세션으로 본다
    _session_seat = get_codex_session_seat(project) or (codex_seats.seat_of_home(_codex_home()) if sid else None)
    _pick = codex_seats.choose(project, real_project if (is_branch or is_kanban) else None, _session_seat)
    if _pick and _pick.get("refuse"):
        logger.warning(f"[{config.get('bot_name', 'bot')}] Codex: no usable seat for {project} — turn not run")
        return (_pick["refuse"], sid, [], False)
    if _pick:
        seat, codex_home = _pick["seat"], _pick["home"]
    # 코덱스 세션 기록은 그 턴이 돈 폴더 안에 있다 — 폴더가 달라지면 재개할 수 없으니 새 세션으로 시작한다
    # (아래에서 sid 가 없으면 대화 맥락을 다시 넣는다).
    if sid and not codex_seats.same_home(codex_seats.home_of(_session_seat) or _codex_home(), codex_home or _codex_home()):
        # 서버에 남아 있는 메모는 한참 전 것일 수 있다 — 최근 대화 발췌를 메모로 남기고 넘어간다(2026-12-15 · 본 세션 키만)
        try:
            save_codex_fresh_memo(project, seat_change=True)
        except Exception as e:
            logger.error(f"Codex seat-change memo failed for {project}: {e}")
        reset_codex_session(project, reason=f"seat {_session_seat or 'default'} → {seat or 'default'}")
        sid = None

    proj_settings = _fetch_project_settings(settings_project)

    # Build system prompt (reuse existing logic)
    # ctx_stable = 세션 맥락을 뺀 지침 본문 — 「지침이 바뀌었나」 해시는 이것으로만 낸다
    # (세션 맥락은 새 세션에만 붙으므로 넣으면 재개 턴마다 해시가 달라진다).
    if is_branch and branch_data:
        combined = build_branch_prompt(branch_data)
        ctx_stable = combined
        if not sid:
            context_block = build_branch_context(branch_data)
            prompt = f"{context_block}\n\n---\n\n{prompt}"
            # 새 세션이면 저장된 인계 메모를 지침 끝에 붙인다(claude 브랜치 길과 같은 자리). 코덱스 · 제미나이 브랜치 길에는
            # 이 주입이 없어 엔진을 바꾼 브랜치 · /reset 한 브랜치가 빈손으로 열렸다(2026-12-15). 해시(ctx_stable)에는 넣지 않는다.
            _memo = _new_session_memo(project)
            if _memo:
                combined = f"{combined}\n\n{_memo}" if combined else _memo
    elif is_kanban and kanban_card:
        from daemon.kanban import build_kanban_card_context
        combined = build_kanban_prompt(kanban_card)
        ctx_stable = combined
        if not sid:
            card_context = build_kanban_card_context(kanban_card)
            prompt = f"{card_context}\n\n---\n\n{prompt}"
    else:
        current_task = get_current_task(project)
        task_desc = get_task_description(project, current_task)
        sys_prompt = build_system_prompt(project, current_task, task_desc)
        system_prompt_pv = fetch_prompt_from_supabase("_petervoice_system", user_id_override=0) or ""
        common_prompt = read_guard.guest_common(project, fetch_prompt_from_supabase("_common") or "")
        if common_prompt and "{동적으로 키 목록 삽입}" in common_prompt:
            secret_keys = []
            if SECRETS_ENV_PATH.exists():
                for line in SECRETS_ENV_PATH.read_text(encoding="utf-8").splitlines():
                    if "=" in line:
                        secret_keys.append(line.split("=", 1)[0])
            key_list = "\n".join(f"- {k}" for k in secret_keys) if secret_keys else "(없음)"
            common_prompt = common_prompt.replace("{동적으로 키 목록 삽입}", key_list)
        prompt_file = get_prompt_file(project)
        prompt_content = prompt_file.read_text(encoding="utf-8") if prompt_file and prompt_file.exists() else ""
        session_context = ""
        if not sid:
            session_context = _new_session_memo(project)
        ctx_stable = "\n\n".join(p for p in [sys_prompt, system_prompt_pv, common_prompt, prompt_content] if p)
        combined = "\n\n".join(p for p in [ctx_stable, session_context] if p)

    combined = read_guard.with_note(combined, project)
    bot_name = config.get("bot_name", "bot")

    # 지침은 프로젝트 폴더 AGENTS.md 에 쓰지 않는다(2026-11-23) — 예전 데몬이 남긴 블록은 걷어내고 stdin 으로 넣는다.
    # 막힌 방의 폴더에는 데몬이 직접 쓰지 않는다 — 그 방의 비서가 놓아둔 바로가기를 따라가 다른 폴더의 파일을 고칠 수 있다
    _stripped = "none" if read_guard.guarded(project) else _strip_agents_md_block(project_dir)
    if _stripped in ("stripped", "removed"):
        logger.info(f"[{bot_name}] Codex: daemon prompt block {_stripped} from {os.path.join(project_dir, 'AGENTS.md')}")
    feed_ctx, ctx_mode, ctx_hash = _codex_ctx_decision(
        ctx_stable or combined, sid, get_codex_session_ctx(project), time.time(),
        float(config.get("codex_ctx_refresh_min_sec", _CODEX_CTX_REFRESH_MIN_SEC)),
    )
    # 지침을 넣는 턴은 PROMPT 자리에 "-" 를 주고 전체를 stdin 으로 넘긴다(argv 에 지침이 실리지 않는다)
    stdin_payload = _codex_ctx_payload(combined, prompt, ctx_mode) if feed_ctx else None
    prompt_arg = "-" if feed_ctx else prompt

    # Build command
    # Codex 모델 해석: model 컬럼 우선(통합 UI가 여기에 gpt-* 저장), codex_model은 하위호환 fallback.
    branch_model = branch_data.get("model") if is_branch and branch_data else None
    # model 칸의 종류 이름(astra · sol · terra · luna)은 웹의 표 + 이 좌석 계정의 서버 목록으로 실제 버전이 된다
    # (요금제마다 열리는 모델이 달라 계정 목록을 같이 본다 — scripts/model_families.py). 빈칸이면 그 계정의 1순위.
    # 정식 ID · 다른 공급자의 이름(`muse` 등)은 그대로 넘긴다. 엔진=codex 인데 Claude 값이 남아 있으면 빈칸으로 본다.
    model, _model_how = resolve_codex(
        branch_model or proj_settings.get("model") or proj_settings.get("codex_model"),
        codex_home or _codex_home(),
    )
    if not model and _model_how != "other-provider":   # 다른 공급자 좌석(로컬 모델 등)에는 OpenAI 이름을 넘기지 않는다 — 그 좌석 설정의 모델로 돈다
        model = config.get("codex_default_model")
        if model and model_families.is_claude_code(model):
            model = None
    use_model_flag = bool(model)
    # effort: 브랜치 > 프로젝트 > 전역 config 순 (run_claude 와 동일 우선순위).
    # Codex 는 --effort 플래그가 없어 `-c model_reasoning_effort=<값>` 으로 넘긴다.
    branch_effort = branch_data.get("effort") if is_branch and branch_data else None
    effort = _resolve_codex_effort(
        branch_effort or proj_settings.get("effort") or config.get("codex_effort"),
        model,
    )
    common_flags: list[str] = []
    if use_model_flag:
        common_flags.extend(["-m", model])
    if effort:
        common_flags.extend(["-c", f"model_reasoning_effort={effort}"])

    if sid:
        cmd = [
            CODEX_CMD, "exec",
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
        ]
        cmd.extend(common_flags)
        cmd.extend(["resume", sid, prompt_arg])
    else:
        cmd = [
            CODEX_CMD, "exec",
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "-C", project_dir,
        ]
        cmd.extend(common_flags)
        cmd.append(prompt_arg)

    logger.info(f"[{bot_name}] Codex: project={project}, dir={project_dir}, session={sid or 'new'}, model={model or 'default'}, effort={effort or '(model default)'}, ctx={ctx_mode}"
                + (f", seat={seat}" if seat else ""))

    # run_claude 와 동일한 이유로 한 번만 반납한다 (세션 오류 재시도 시 이중 release → 동시성 누수)
    _sem_held = False
    # 실패로 빠져나가도 finally 에서 사용량을 읽어야 하므로 미리 바인딩해 둔다.
    # (한도·크레딧 소진으로 턴이 실패한 경우야말로 배너에 꼭 떠야 하는 상태다)
    new_session_id = sid

    def _release_semaphore():
        nonlocal _sem_held
        if _sem_held:
            _sem_held = False
            codex_seats.end(seat)  # 칸을 잡을 때 같이 센 「이 좌석에서 도는 턴」을 같이 내린다 (release 가 실패해도 새지 않게 먼저)
            g.claude_semaphore.release()

    try:
        g.claude_semaphore.acquire()
        _sem_held = True
        codex_seats.begin(seat)
        # 좌석은 칸을 잡기 전에 골랐다 — 칸을 기다린 사이 그 좌석이 기준을 넘었거나 막혔으면 이 좌석으로 돌리지 않고 다시 고른다
        _seat_gone = codex_seats.unusable_now(seat) if seat else None
        if _seat_gone:
            logger.warning(f"[{bot_name}] Codex: seat {seat} became unusable while waiting ({_seat_gone}) — choosing again for {project}")
            new_session_id = None
            _release_semaphore()
            if _retry_count >= MAX_CONTEXT_OVERFLOW_RETRIES:
                return (f"코덱스 좌석 {seat} 을(를) 지금 쓸 수 없어 이 턴을 돌리지 않았습니다 — {_seat_gone}.", None, [], False)
            return run_codex(_orig_prompt, project, _retry_count + 1)
        codex_env = add_sbin_path({
            **os.environ,
            "LANG": "en_US.UTF-8",
        })
        if codex_home:
            codex_env["CODEX_HOME"] = codex_home
        # Inject OpenAI API key from daemon config if available
        openai_key = config.get("openai_api_key")
        if openai_key:
            codex_env["OPENAI_API_KEY"] = openai_key

        proc = subprocess.Popen(
            read_guard.wrap(cmd, project, project_dir, codex_env),
            stdin=subprocess.PIPE if feed_ctx else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=project_dir,
            env=codex_env,
            shell=IS_WINDOWS,
        )
        if feed_ctx:
            # 큰 프롬프트로 파이프가 차도 stdout 읽기와 교착하지 않도록 별도 스레드로 흘려 넣는다
            # stdin 은 무슨 일이 있어도 닫는다 — 안 닫히면 코덱스가 EOF 를 기다리며 출력 없이 멈춘다(600초 뒤 kill).
            # 깨진 이모지(단독 서로게이트)가 섞인 프롬프트는 encode 가 예외를 내므로 replace 로 넘긴다.
            def _feed(p=proc, data=stdin_payload):
                try:
                    p.stdin.write(data.encode("utf-8", errors="replace"))
                except Exception as e:
                    logger.warning(f"[{bot_name}] Codex stdin feed failed: {e}")
                finally:
                    try:
                        p.stdin.close()
                    except Exception:
                        pass
            threading.Thread(target=_feed, daemon=True).start()

        response_text = ""
        new_session_id = sid
        tool_lines = []
        used_tools = False      # 상한은 이것으로 정한다 — 첫 명령이 끝나기 전(시작만 온 때)에도 도구를 쓴 턴이다
        lined_items = set()     # 도구 줄을 이미 찍은 item id (시작 · 끝 두 번 온다)
        unknown_items = set()
        turn_completed = False
        saw_error = False
        got_message = False
        last_stream_time = time.time()
        last_activity_time = time.time()
        process_start_time = time.time()
        stdout_timeout = config.get("claude_stdout_timeout_sec", 600)
        hard_timeout = config.get("claude_hard_timeout_sec", 900)
        hard_timeout_with_tools = config.get("claude_hard_timeout_with_tools_sec", 1800)
        stream_interval = config.get("stream_interval_sec", 2.0)

        _drain_deadline = None
        # 이벤트가 몰려 오면 둘째 줄부터 파이썬 버퍼에 남아 다음 출력이 올 때까지 안 읽힌다 — 도구 시작 줄이 그렇게 늦었다(2026-12-29)
        lines = None if IS_WINDOWS else live_turns.PipeLines(proc.stdout)

        while True:
            if shutdown_event.is_set():
                # 드레인 종료 (run_claude와 동일): 상한까지 완주, 초과 시에만 kill+센티널
                if _drain_deadline is None:
                    _drain_sec = config.get("shutdown_drain_sec", 90)
                    _drain_deadline = time.time() + _drain_sec
                    logger.info(f"[{bot_name}] Shutdown requested — draining codex turn for {project} (up to {_drain_sec}s)")
                elif time.time() >= _drain_deadline:
                    logger.warning(f"[{bot_name}] Drain limit exceeded for {project} — killing codex; message stays queued for auto-resume")
                    proc.kill()
                    return (SHUTDOWN_INTERRUPTED, new_session_id, tool_lines, False)

            elapsed = time.time() - process_start_time
            # run_claude 와 동일 규칙: 도구를 한 번이라도 쓴 턴은 상한을 연장한다.
            # (연장 분기가 없어 코덱스만 900초에 끊기던 것을 맞춤 — 2026-09-16)
            effective_hard_timeout = hard_timeout_with_tools if used_tools else hard_timeout
            if elapsed > effective_hard_timeout:
                label = "with-tools" if used_tools else "no-tools"
                logger.error(f"[{bot_name}] Codex hard timeout ({label}, {effective_hard_timeout}s, elapsed {elapsed:.0f}s) for {project}, killing")
                proc.kill()
                return (f"(Codex 실행 시간 초과 - {elapsed:.0f}초 경과)", sid, tool_lines, True)

            if IS_WINDOWS:
                import threading as _thr
                _line_ready = _thr.Event()
                def _check_readable():
                    try:
                        if proc.stdout.readable():
                            _line_ready.set()
                    except Exception:
                        _line_ready.set()
                _t = _thr.Thread(target=_check_readable, daemon=True)
                _t.start()
                _t.join(timeout=2)
                ready = _line_ready.is_set()
            else:
                # 2초 — 조용한 구간(긴 도구 실행 등)에도 멈춤 요청에 빠르게 반응
                raw = lines.readline(2)
                ready = raw is not None

            if not ready:
                if proc.poll() is not None:
                    break
                if time.time() - last_activity_time > stdout_timeout:
                    logger.error(f"[{bot_name}] Codex stdout timeout ({stdout_timeout}s) for {project}, killing")
                    proc.kill()
                    return (f"(Codex 응답 시간 초과 - {stdout_timeout}초 동안 출력 없음)", sid, tool_lines, True)
                # Check stop request (project 매칭 — 구형 웹의 전역 stop 도 허용)
                uid = resolve_user_id()
                _sr = get_stop_request(uid) if uid else {"requested": False}
                if _sr.get("requested") and (not _sr.get("project") or _sr.get("project") == project):
                    logger.info(f"[{bot_name}] Stop requested for {project}, terminating codex process")
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    clear_stop_requested(uid)
                    partial = response_text.strip()
                    result = partial + "\n\n(작업이 중단되었습니다)" if partial else "(작업이 중단되었습니다)"
                    return (result, new_session_id, tool_lines, False)
                continue

            if lines is None:
                raw = proc.stdout.readline()
            if not raw:
                break

            last_activity_time = time.time()
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = event.get("type", "")

            if etype == "thread.started":
                new_session_id = event.get("thread_id")

            elif etype in ("item.started", "item.completed"):
                item = event.get("item") or {}
                item_type = item.get("type", "")

                if item_type == "agent_message" and etype == "item.completed":
                    got_message = True
                    msg = item.get("text", "")
                    response_text = response_text + "\n\n" + msg if response_text else msg
                    streaming = "\n".join(tool_lines) + "\n\n" + response_text if tool_lines else response_text
                    api_request(api_key, "POST", "/api/bot/reply", {
                        "text": streaming, "project": project, "is_final": False,
                    })
                    last_stream_time = time.time()

                else:
                    is_tool, tool_line = _codex_tool_line(item)
                    used_tools = used_tools or is_tool
                    if is_tool and not tool_line and item_type not in _CODEX_SILENT_TOOLS | unknown_items:
                        unknown_items.add(item_type)
                        logger.info(f"[{bot_name}] Codex: unknown item type {item_type!r} for {project} — counted as a tool")
                    # id 가 없는 item 은 시작과 끝을 맞춰 볼 수 없어 끝에서만 찍는다
                    item_id = item.get("id")
                    if tool_line and (item_id not in lined_items if item_id else etype == "item.completed"):
                        lined_items.add(item_id)
                        tool_lines.append(tool_line)
                        # 이미 보이던 중간 글을 같이 보낸다 — 도구 줄만 보내면 글이 사라졌다 되살아난다(run_claude 와 같은 모양)
                        api_request(api_key, "POST", "/api/bot/reply", {
                            "text": "\n".join(tool_lines) + (f"\n\n{response_text}" if response_text else ""),
                            "project": project, "is_final": False,
                        })

            elif etype == "turn.completed":
                turn_completed = True
                usage = event.get("usage", {})
                logger.info(f"[{bot_name}] Codex turn done for {project}: input={usage.get('input_tokens', '?')}, output={usage.get('output_tokens', '?')}")

            elif etype == "error":
                saw_error = True
                error_msg = event.get("message", str(event))
                logger.error(f"[{bot_name}] Codex error for {project}: {error_msg}")
                if not response_text:
                    response_text = f"(Codex 오류: {error_msg[:200]})"

        proc.wait(timeout=300)

        stderr_output = proc.stderr.read().decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 and not response_text:
            logger.error(f"[{bot_name}] Codex exited {proc.returncode}: {stderr_output[:500]}")
            # On session error, reset and retry
            if _codex_session_lost(stderr_output):
                logger.warning(f"[{bot_name}] Invalid codex session for {project}, resetting (retry {_retry_count + 1})")
                # 이어받지 못하는 세션 — claude 의 세션 못 찾음 길처럼 최근 대화 발췌를 인계 메모로 남기고 넘어간다(2026-12-15)
                try:
                    save_codex_fresh_memo(project)
                except Exception as e:
                    logger.error(f"[{bot_name}] Lost-session memo failed for {project}: {e}")
                reset_codex_session(project)
                _release_semaphore()
                if _retry_count >= MAX_CONTEXT_OVERFLOW_RETRIES:
                    return ("(Codex 세션 오류 - 최대 재시도 횟수 초과)", None, tool_lines, False)
                # 다시 돈 턴이 자기 한도를 보고한다 — 이 호출의 finally 가 죽은 세션의 옛 값으로 덮어쓰지 않게 비운다
                new_session_id = None
                return run_codex(prompt, project, _retry_count + 1)
            return (f"(Codex 오류: exit {proc.returncode})", new_session_id, tool_lines, False)

        if not response_text:
            response_text = "(작업 완료)" if used_tools else "(응답 없음)"

        if new_session_id:
            # 지침을 넣은 턴이 끝까지 돌았을 때만 표식을 남긴다 — 중간에 깨진 턴이면 다음 턴에 다시 넣는다
            # (두 번 들어가는 쪽이 지침 없는 세션보다 낫다).
            # turn.completed 를 안 내는 버전이어도 오류 없이 답이 왔으면 들어간 것으로 본다
            # (표식이 안 남으면 재개 턴마다 지침 전체를 다시 넣는 조용한 낭비가 된다).
            _ctx_ok = feed_ctx and (turn_completed or (got_message and not saw_error and proc.returncode == 0))
            update_codex_session(project, new_session_id, ctx_hash=ctx_hash if _ctx_ok else None, seat=seat)

        return (response_text, new_session_id, tool_lines, False)

    except subprocess.TimeoutExpired:
        proc.kill()
        logger.error(f"[{bot_name}] Codex timed out for {project}")
        return ("(Codex 응답 시간 초과)", sid, [], True)
    except FileNotFoundError:
        logger.error(f"[{bot_name}] Codex not installed on this machine ({CODEX_CMD})")
        return (
            "이 기기에는 Codex(OpenAI CLI)가 설치되어 있지 않습니다. "
            "Codex를 설치하고 로그인하면 이 모델을 사용할 수 있어요. "
            "그 전까지는 헤더에서 Claude 모델을 선택해 주세요.",
            sid, [], False,
        )
    except Exception as e:
        logger.error(f"[{bot_name}] Codex error: {e}")
        return (f"(Codex 실행 오류: {e})", sid, [], False)
    finally:
        # 성공·실패 어느 쪽으로 끝나든 한도를 갱신한다. 한도 보고는 부가 기능이다 — 여기서 예외가 나가면
        # 턴의 답이 예외로 바뀌고 아래 칸 반납이 건너뛰어진다(2026-12-20 리뷰).
        try:
            _report_codex_usage(api_key, project, model, new_session_id, home=codex_home, seat=seat)
        except Exception as e:
            logger.warning(f"[codex] usage report raised: {e}")
        try:
            _release_semaphore()
        except ValueError:
            pass


# ─── Gemini CLI engine (제3 엔진, 2026-10-14) ───────────────────────────────
# 코덱스 러너와 같은 계약: (response_text, session_id, tool_lines, timed_out).
# 차이 두 가지.
#  1) 컨텍스트(시스템 가이드+공통+역할+세션 맥락)는 프로젝트 폴더에 파일(GEMINI.md)로 쓰지 않고
#     새 세션 첫 턴에 stdin 으로 넘긴다 — 9/19 코덱스 AGENTS.md 사고(디스크 잔재가 그래프·git 으로
#     샘, 같은 폴더 브랜치끼리 덮어씀) 재발 방지. 재개 턴은 -p 만(세션이 기억한다, 10/14 실측).
#  2) 출력은 --output-format stream-json 을 줄 단위로 읽는다:
#     init(session_id) / tool_use / tool_result / message(role=assistant, delta) / result(stats).
# 근거·실측: docs/plans/2026-10-14-gemini-argon-engine-pilot-review.md

_GEMINI_STDERR_NOISE = ("256-color", "YOLO mode", "Skill conflict", "is overriding", "[STARTUP]", "Retrying with backoff")
_GEMINI_TOOL_LABELS = {
    "run_shell_command": "Shell", "read_file": "Read", "write_file": "Write", "replace": "Edit",
    "list_directory": "List", "glob": "Glob", "search_file_content": "Grep", "grep_search": "Grep",
    "read_many_files": "ReadMany", "google_web_search": "WebSearch", "web_fetch": "WebFetch",
    "activate_skill": "Skill", "save_memory": "Memory",
}


def _gemini_api_key() -> str | None:
    key = os.environ.get("GEMINI_API_KEY") or config.get("gemini_api_key")
    if key:
        return key
    try:
        if SECRETS_ENV_PATH.exists():
            for line in SECRETS_ENV_PATH.read_text(encoding="utf-8").splitlines():
                if line.startswith("GEMINI_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except Exception:
        pass
    return None


def _gemini_tool_brief(name: str, params) -> str:
    label = _GEMINI_TOOL_LABELS.get(name, name or "tool")
    if not isinstance(params, dict):
        return label
    for k in ("command", "file_path", "path", "absolute_path", "url", "query", "prompt", "pattern", "name", "skill_name"):
        v = params.get(k)
        if v:
            return f"{label}: {' '.join(str(v).split())[:80]}"
    return label


def _gemini_clean_stderr(text: str) -> str:
    lines = [l for l in _strip_ansi(text or "").splitlines() if l.strip() and not any(n in l for n in _GEMINI_STDERR_NOISE)]
    return "\n".join(lines)[:500]


def _engine_context(project: str) -> dict:
    """프로젝트/브랜치/칸반 식별 → 작업 폴더·설정·원본 데이터 (run_codex 와 같은 해석)."""
    ctx = {"is_branch": project.startswith("branch:"), "is_kanban": project.startswith("kanban:"),
           "branch_data": None, "kanban_card": None}
    if ctx["is_branch"]:
        from daemon.branches import fetch_branch, ensure_branch_folder
        ctx["branch_data"] = ensure_branch_folder(fetch_branch(int(project.split(":")[1])))
        real = ctx["branch_data"].get("project_id", "general") if ctx["branch_data"] else "general"
    elif ctx["is_kanban"]:
        from daemon.kanban import _fetch_kanban_card
        ctx["kanban_card"] = _fetch_kanban_card(int(project.split(":")[1]))
        real = ctx["kanban_card"].get("project_id", "general") if ctx["kanban_card"] else "general"
    else:
        real = project
    ctx["settings_project"] = real
    _kdir = _kanban_card_dir(ctx.get("kanban_card")) if ctx.get("is_kanban") else None
    ctx["project_dir"] = _kdir or (use_branch_directory(project, ctx["branch_data"]["directory"])
                          if (ctx.get("branch_data") or {}).get("directory") else get_project_dir(real))
    ctx["proj_settings"] = _fetch_project_settings(real)
    return ctx


def _engine_prompts(project: str, ctx: dict, sid: str | None, prompt: str) -> tuple[str, str]:
    """(결합 시스템 프롬프트, 유저 프롬프트). 새 세션이면 유저 프롬프트 앞에 브랜치/칸반/세션 맥락을 붙인다.
    run_codex 의 프롬프트 조립과 같은 내용 — 코덱스 쪽은 건드리지 않으려고 분리해 두었다."""
    if ctx["is_branch"] and ctx["branch_data"]:
        from daemon.branches import build_branch_prompt, build_branch_context
        combined = build_branch_prompt(ctx["branch_data"])
        if not sid:
            prompt = f"{build_branch_context(ctx['branch_data'])}\n\n---\n\n{prompt}"
            _memo = _new_session_memo(project)   # 새 세션이면 저장된 인계 메모(2026-12-15 — 코덱스 브랜치 길과 같다)
            if _memo:
                combined = f"{combined}\n\n{_memo}" if combined else _memo
        return combined, prompt
    if ctx["is_kanban"] and ctx["kanban_card"]:
        from daemon.kanban import build_kanban_prompt, build_kanban_card_context
        combined = build_kanban_prompt(ctx["kanban_card"])
        if not sid:
            prompt = f"{build_kanban_card_context(ctx['kanban_card'])}\n\n---\n\n{prompt}"
        return combined, prompt
    current_task = get_current_task(project)
    task_desc = get_task_description(project, current_task)
    sys_prompt = build_system_prompt(project, current_task, task_desc)
    system_prompt_pv = fetch_prompt_from_supabase("_petervoice_system", user_id_override=0) or ""
    common_prompt = read_guard.guest_common(project, fetch_prompt_from_supabase("_common") or "")
    if common_prompt and "{동적으로 키 목록 삽입}" in common_prompt:
        secret_keys = []
        if SECRETS_ENV_PATH.exists():
            for line in SECRETS_ENV_PATH.read_text(encoding="utf-8").splitlines():
                if "=" in line:
                    secret_keys.append(line.split("=", 1)[0])
        key_list = "\n".join(f"- {k}" for k in secret_keys) if secret_keys else "(없음)"
        common_prompt = common_prompt.replace("{동적으로 키 목록 삽입}", key_list)
    prompt_file = get_prompt_file(project)
    prompt_content = prompt_file.read_text(encoding="utf-8") if prompt_file and prompt_file.exists() else ""
    session_context = _new_session_memo(project) if not sid else ""
    combined = "\n\n".join(p for p in [sys_prompt, system_prompt_pv, common_prompt, prompt_content, session_context] if p)
    return combined, prompt


def run_gemini(prompt: str, project: str, _retry_count: int = 0) -> tuple[str, str | None, list[str], bool]:
    """Run Gemini CLI (headless, stream-json) and return (response_text, session_id, tool_lines, timed_out)."""
    api_key = config["api_key"]
    bot_name = config.get("bot_name", "bot")

    ctx = _engine_context(project)
    project_dir = ctx["project_dir"]
    branch_data = ctx["branch_data"]
    proj_settings = ctx["proj_settings"]
    sid = get_gemini_session_id(project)
    combined, prompt = _engine_prompts(project, ctx, sid, prompt)
    combined = read_guard.with_note(combined, project)

    # 모델: 브랜치 > 프로젝트 > config > 기본값. gemini-* 가 아닌 코드(claude/gpt 잔재)는 무시.
    branch_model = branch_data.get("model") if ctx["is_branch"] and branch_data else None
    model = branch_model or proj_settings.get("model") or proj_settings.get("gemini_model") or config.get("gemini_default_model")
    if not model or not str(model).startswith("gemini"):
        model = DEFAULT_GEMINI_MODEL

    gemini_key = _gemini_api_key()
    if not gemini_key:
        return (
            "이 기기에는 Gemini API 키가 없습니다. 설정 > 시크릿에 GEMINI_API_KEY 를 등록하면 이 엔진을 쓸 수 있어요. "
            "그 전까지는 엔진을 Claude 로 되돌려 주세요.",
            sid, [], False,
        )

    cmd = [GEMINI_CMD, "-m", model, "--yolo", "--output-format", "stream-json"]
    if sid:
        cmd.extend(["--resume", sid])
    cmd.extend(["-p", prompt])
    feed_stdin = bool(combined) and not sid   # 새 세션 첫 턴에만 컨텍스트를 stdin 으로

    logger.info(f"[{bot_name}] Gemini: project={project}, dir={project_dir}, session={sid or 'new'}, model={model}, "
                f"context={'stdin %dB' % len(combined.encode('utf-8')) if feed_stdin else 'resume'}")

    _sem_held = False
    new_session_id = sid
    proc = None

    def _release_semaphore():
        nonlocal _sem_held
        if _sem_held:
            _sem_held = False
            g.claude_semaphore.release()

    try:
        g.claude_semaphore.acquire()
        _sem_held = True
        gemini_env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        gemini_env.update({
            "LANG": "en_US.UTF-8",
            "GEMINI_API_KEY": gemini_key,
            "GEMINI_CLI_TRUST_WORKSPACE": "true",   # 폴더 신뢰 프롬프트 없이 헤드리스 실행
            "NO_COLOR": "1",
        })
        add_sbin_path(gemini_env)

        proc = subprocess.Popen(
            read_guard.wrap(cmd, project, project_dir, gemini_env),
            stdin=subprocess.PIPE if feed_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=project_dir,
            env=gemini_env,
            shell=IS_WINDOWS,
        )
        if feed_stdin:
            # 파이프 버퍼(64KB)보다 큰 컨텍스트를 동기로 쓰면 자식이 stdout 을 채울 때 교착할 수 있어 스레드로 흘린다.
            def _feed(p=proc, data=combined + "\n\n---\n\n"):
                try:
                    p.stdin.write(data.encode("utf-8", errors="replace"))
                except Exception as e:
                    logger.warning(f"[{bot_name}] Gemini stdin feed failed: {e}")
                finally:
                    # 무슨 일이 있어도 닫는다 — 안 닫히면 CLI 가 EOF 를 기다리며 멈춘다
                    try:
                        p.stdin.close()
                    except Exception:
                        pass
            threading.Thread(target=_feed, daemon=True).start()

        response_text = ""
        tool_lines: list[str] = []
        error_text = ""
        last_stream_time = time.time()
        last_activity_time = time.time()
        process_start_time = time.time()
        stdout_timeout = config.get("claude_stdout_timeout_sec", 600)
        hard_timeout = config.get("claude_hard_timeout_sec", 900)
        hard_timeout_with_tools = config.get("claude_hard_timeout_with_tools_sec", 1800)
        stream_interval = config.get("stream_interval_sec", 2.0)
        _drain_deadline = None

        def _stream_partial(force: bool = False):
            nonlocal last_stream_time
            if not force and time.time() - last_stream_time < stream_interval:
                return
            streaming = "\n".join(tool_lines) + "\n\n" + response_text if tool_lines else response_text
            if streaming.strip():
                api_request(api_key, "POST", "/api/bot/reply", {"text": streaming, "project": project, "is_final": False})
                last_stream_time = time.time()

        while True:
            if shutdown_event.is_set():
                if _drain_deadline is None:
                    _drain_sec = config.get("shutdown_drain_sec", 90)
                    _drain_deadline = time.time() + _drain_sec
                    logger.info(f"[{bot_name}] Shutdown requested — draining gemini turn for {project} (up to {_drain_sec}s)")
                elif time.time() >= _drain_deadline:
                    logger.warning(f"[{bot_name}] Drain limit exceeded for {project} — killing gemini; message stays queued for auto-resume")
                    proc.kill()
                    return (SHUTDOWN_INTERRUPTED, new_session_id, tool_lines, False)

            elapsed = time.time() - process_start_time
            effective_hard_timeout = hard_timeout_with_tools if tool_lines else hard_timeout
            if elapsed > effective_hard_timeout:
                label = "with-tools" if tool_lines else "no-tools"
                logger.error(f"[{bot_name}] Gemini hard timeout ({label}, {effective_hard_timeout}s, elapsed {elapsed:.0f}s) for {project}, killing")
                proc.kill()
                return (f"(Gemini 실행 시간 초과 - {elapsed:.0f}초 경과)", sid, tool_lines, True)

            if IS_WINDOWS:
                import threading as _thr
                _line_ready = _thr.Event()
                def _check_readable():
                    try:
                        if proc.stdout.readable():
                            _line_ready.set()
                    except Exception:
                        _line_ready.set()
                _t = _thr.Thread(target=_check_readable, daemon=True)
                _t.start()
                _t.join(timeout=2)
                ready = _line_ready.is_set()
            else:
                ready_list, _, _ = select.select([proc.stdout], [], [], 2)
                ready = bool(ready_list)

            if not ready:
                if proc.poll() is not None:
                    break
                if time.time() - last_activity_time > stdout_timeout:
                    logger.error(f"[{bot_name}] Gemini stdout timeout ({stdout_timeout}s) for {project}, killing")
                    proc.kill()
                    return (f"(Gemini 응답 시간 초과 - {stdout_timeout}초 동안 출력 없음)", sid, tool_lines, True)
                uid = resolve_user_id()
                _sr = get_stop_request(uid) if uid else {"requested": False}
                if _sr.get("requested") and (not _sr.get("project") or _sr.get("project") == project):
                    logger.info(f"[{bot_name}] Stop requested for {project}, terminating gemini process")
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    clear_stop_requested(uid)
                    partial = response_text.strip()
                    result = partial + "\n\n(작업이 중단되었습니다)" if partial else "(작업이 중단되었습니다)"
                    return (result, new_session_id, tool_lines, False)
                continue

            raw = proc.stdout.readline()
            if not raw:
                break
            last_activity_time = time.time()
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue   # 업데이트 안내 등 비-JSON 줄은 무시
            if not isinstance(event, dict):
                continue

            etype = event.get("type", "")
            if etype == "init":
                new_session_id = event.get("session_id") or new_session_id
            elif etype == "tool_use":
                tool_lines.append(f"🔧 {_gemini_tool_brief(event.get('tool_name', ''), event.get('parameters'))}")
                _stream_partial(force=True)
            elif etype == "tool_result":
                if event.get("status") not in (None, "success") and tool_lines:
                    tool_lines[-1] += " ✗"
            elif etype == "message":
                if event.get("role") == "assistant":
                    response_text += event.get("content") or ""
                    _stream_partial()
            elif etype == "result":
                st = event.get("stats") or {}
                logger.info(f"[{bot_name}] Gemini turn done for {project}: status={event.get('status')}, "
                            f"input={st.get('input_tokens', '?')}, output={st.get('output_tokens', '?')}, cached={st.get('cached', '?')}, "
                            f"tools={st.get('tool_calls', 0)}, {st.get('duration_ms', '?')}ms")
                if event.get("status") not in (None, "success"):
                    error_text = str(event.get("error") or event.get("message") or event.get("status"))
            elif etype == "error":
                error_text = str(event.get("message") or event.get("error") or event)
                logger.error(f"[{bot_name}] Gemini error event for {project}: {error_text[:300]}")

        proc.wait(timeout=300)
        stderr_output = _gemini_clean_stderr(proc.stderr.read().decode("utf-8", errors="replace"))

        if proc.returncode != 0 and not response_text:
            logger.error(f"[{bot_name}] Gemini exited {proc.returncode}: {stderr_output[:500]}")
            # 세션 파일이 사라졌거나 폴더가 바뀌어 재개 실패 → 세션 리셋 후 1회 재시도 (exit 42 "Error resuming session", 10/14 실측)
            if sid and ("resuming session" in stderr_output.lower() or "invalid session" in stderr_output.lower()):
                logger.warning(f"[{bot_name}] Invalid gemini session for {project}, resetting (retry {_retry_count + 1})")
                try:
                    save_codex_fresh_memo(project)   # 이어받지 못하는 세션 — 최근 대화 발췌를 인계 메모로(코덱스와 같은 함수)
                except Exception as e:
                    logger.error(f"[{bot_name}] Lost-session memo failed for {project}: {e}")
                reset_gemini_session(project)
                _release_semaphore()
                if _retry_count >= MAX_CONTEXT_OVERFLOW_RETRIES:
                    return ("(Gemini 세션 오류 - 최대 재시도 횟수 초과)", None, tool_lines, False)
                return run_gemini(prompt, project, _retry_count + 1)
            detail = error_text or stderr_output.splitlines()[0] if (error_text or stderr_output) else ""
            return (f"(Gemini 오류: exit {proc.returncode}{' - ' + detail[:200] if detail else ''})", new_session_id, tool_lines, False)

        if not response_text:
            if error_text:
                response_text = f"(Gemini 오류: {error_text[:200]})"
            else:
                response_text = "(작업 완료)" if tool_lines else "(응답 없음)"

        if new_session_id:
            update_gemini_session(project, new_session_id)

        return (response_text, new_session_id, tool_lines, False)

    except subprocess.TimeoutExpired:
        if proc:
            proc.kill()
        logger.error(f"[{bot_name}] Gemini timed out for {project}")
        return ("(Gemini 응답 시간 초과)", sid, [], True)
    except FileNotFoundError:
        logger.error(f"[{bot_name}] Gemini CLI not installed on this machine ({GEMINI_CMD})")
        return (
            "이 기기에는 Gemini CLI가 설치되어 있지 않습니다. `npm install -g @google/gemini-cli` 로 설치하고 "
            "시크릿에 GEMINI_API_KEY 를 등록하면 이 엔진을 쓸 수 있어요. 그 전까지는 엔진을 Claude 로 되돌려 주세요.",
            sid, [], False,
        )
    except Exception as e:
        logger.error(f"[{bot_name}] Gemini error: {e}")
        return (f"(Gemini 실행 오류: {e})", sid, [], False)
    finally:
        try:
            _release_semaphore()
        except ValueError:
            pass
