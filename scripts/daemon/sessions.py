"""Session management: load/save sessions, handle resets, session summaries."""

import os
import re
import json
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import daemon.globals as g
from daemon import read_guard
from daemon.limits import build_claude_env, seat_config_dir, resolve_account_name
from daemon.globals import (
    config, sessions_lock, shutdown_event, logger,
    DAEMON_DIR, SESSIONS_PATH, PENDING_RESETS_PATH, CODEX_SESSIONS_PATH, GEMINI_SESSIONS_PATH,
    CLAUDE_CMD, IS_WINDOWS, SESSION_MANAGER_PROJECT,
)
from daemon.supabase import resolve_user_id, get_project_dir, _fetch_project_settings, _fetch_recent_conversation
from daemon.api import api_request
from daemon.utils import _strip_ansi


def session_key(project: str, task: str = "default") -> str:
    return f"{project}:{task}"


def team_session_key(project: str, member_key: str, branch_id: int | None = None) -> str:
    suffix = f"branch-{branch_id}" if branch_id else "main"
    return f"{project}:{member_key}:{suffix}"


_SEAT_UNSET = object()


def update_session_by_key(key: str, session_id: str, account: str = "default", seat_dir=_SEAT_UNSET):
    """seat_dir: 이 턴이 돈 CLAUDE_CONFIG_DIR(기본 자리면 None). 프롬프트 캐시는 계정별이라, 쉼 요약(idlecompact)이
    「마지막 턴과 같은 자리인가」를 이 기록으로 본다. 넘기지 않은 호출은 기록을 건드리지 않는다."""
    now = datetime.now().isoformat()
    with sessions_lock:
        sess = g.sessions.setdefault(key, {"created_at": now, "message_count": 0})
        sess["session_id"] = session_id
        sess["last_used"] = now
        sess["message_count"] = sess.get("message_count", 0) + 1
        if account and account != "default":
            sess["account"] = account
        if seat_dir is not _SEAT_UNSET:
            sess["seat_dir"] = seat_dir or ""
    save_sessions()


def get_session_id(project: str, task: str = "default") -> str | None:
    key = session_key(project, task)
    with sessions_lock:
        return g.sessions.get(key, {}).get("session_id")


def update_session(project: str, session_id: str, task: str = "default", account: str = "default"):
    key = session_key(project, task)
    now = datetime.now().isoformat()
    with sessions_lock:
        sess = g.sessions.setdefault(key, {"created_at": now, "message_count": 0})
        sess["session_id"] = session_id
        sess["last_used"] = now
        sess["message_count"] = sess.get("message_count", 0) + 1
        if account and account != "default":
            sess["account"] = account
    save_sessions()


def clear_session(project: str, task: str = "default"):
    key = session_key(project, task)
    with sessions_lock:
        g.sessions.pop(key, None)
    save_sessions()


def load_sessions():
    try:
        if SESSIONS_PATH.exists():
            data = json.loads(SESSIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                g.sessions = data
                logger.info(f"Sessions loaded: {len(data)} active")
                return
    except Exception as e:
        logger.warning(f"Failed to load sessions: {e}")
    g.sessions = {}


def save_sessions():
    try:
        with sessions_lock:
            data = dict(g.sessions)
        SESSIONS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning(f"Failed to save sessions: {e}")


def reset_session(project: str, reason: str = "", key_override: str | None = None):
    key = key_override or session_key(project)
    with sessions_lock:
        removed = g.sessions.pop(key, None)
    if removed:
        save_sessions()
        logger.info(f"Session reset for {project}" + (f" ({reason})" if reason else ""))


def _process_pending_resets():
    if not PENDING_RESETS_PATH.exists():
        return
    try:
        projects = json.loads(PENDING_RESETS_PATH.read_text(encoding="utf-8"))
    except Exception:
        PENDING_RESETS_PATH.unlink(missing_ok=True)
        return
    if not projects:
        PENDING_RESETS_PATH.unlink(missing_ok=True)
        return
    for p in projects:
        project = p if isinstance(p, str) else p.get("project", "")
        if project:
            reset_session(project, reason="pending reset from previous run")
    PENDING_RESETS_PATH.unlink(missing_ok=True)
    logger.info(f"[pending-reset] Processed {len(projects)} resets")


def _save_session_summary(project: str, summary: str, server: bool = False) -> bool:
    """Save session summary via API. 서버에 실제로 저장됐을 때만 True —
    저장이 안 됐는데 리셋하면 새 세션이 빈손(또는 그 앞 리셋의 낡은 메모)으로 열린다."""
    if not server:
        from daemon import owner_turn
        kept = owner_turn.keep_memo(project, summary)
        if kept is not None:
            return kept
    api_key = config.get("api_key", "")
    if not api_key:
        return False
    result = api_request(api_key, "PATCH", "/api/bot/session-summary", body={
        "project": project,
        "summary": summary,
    }, timeout=10)
    if result and result.get("ok"):
        logger.info(f"Session summary saved for {project} ({len(summary)} chars)")
        return True
    logger.error(f"Failed to save session summary for {project}")
    return False


LOST_SESSION_HEAD = "[세션 기록 없음으로 자동 리셋 — 요약 없이 최근 대화 원본]"
LOST_SESSION_INTRO = ("이전 세션의 기록 파일을 찾지 못해 요약 없이 새 세션으로 넘어왔습니다. 아래 발췌보다 앞선 대화는 이 메모에 없으니 "
                      "필요하면 대화 조회 API 로 거슬러 올라가 확인하세요.")
LOST_SESSION_OLDER_MARK = "\n\n## 그 전에 저장돼 있던 인계 메모\n"
LOST_SESSION_OLDER_NOTE = ("잃은 세션이 시작되기 전에 저장된 것이라 낡았을 수 있습니다. 위 최근 대화와 어긋나면 최근 대화가 맞고, "
                           "여기 적힌 '원본 기록' 파일도 잃은 세션이 아니라 그 앞 세션의 것입니다.\n\n")
LOST_SESSION_OLDER_MAX = 40000   # 실측 메모는 5천~3만1천 자(2026-12-04) — 보통은 안 잘린다
# 요약 없이 리셋하는 또 하나의 길 — 자동 리셋의 「메시지 적은 세션」(autoreset 의 stale). 2026-12-05:
# 문맥 25만을 넘긴 세션도 메시지가 3건 이하면 이 길로 가서, 큰 작업을 한 세션이 메모 없이 지워졌다(Sean 맥 8일 254건 · 문맥 중앙값 28만).
STALE_RESET_HEAD = "[메시지 적은 세션 자동 리셋 — 요약 없이 최근 대화 원본]"
STALE_RESET_OLDER_NOTE = ("방금 리셋된 세션이 시작되기 전에 저장된 것이라 낡았을 수 있습니다. 위 최근 대화와 어긋나면 최근 대화가 맞고, "
                          "여기 적힌 '원본 기록' 파일도 방금 리셋된 세션이 아니라 그 앞 세션의 것입니다.\n\n")
# 요약 없이 새 세션으로 넘어가는 세 번째 길 — 담당의 엔진(claude · codex · gemini)이 바뀐 첫 턴(daemon/engine_handoff.py, 2026-12-15).
# 세션은 엔진마다 따로라 새 엔진은 앞 엔진의 세션을 이어받지 못한다. 전에는 서버에 남아 있던 낡은 메모로(브랜치는 메모 없이) 열렸다.
ENGINE_SWITCH_HEAD = "[엔진 전환 — 요약 없이 최근 대화 원본]"
ENGINE_SWITCH_OLDER_NOTE = ("엔진을 바꾸기 전에 저장된 것이라 낡았을 수 있습니다. 위 최근 대화와 어긋나면 최근 대화가 맞고, "
                            "여기 적힌 '원본 기록' 파일도 방금까지 일한 세션의 것이 아닐 수 있습니다.\n\n")
# AI 요약이 붙은 엔진 전환 메모의 머리말 — 위 발췌 머리말과 겹치지 않게 둔다(겹치면 다음에 층을 가를 때 요약이 발췌로 취급돼 버려진다)
ENGINE_SWITCH_SUMMARY_HEAD = "[엔진 전환 인계 요약]"
# 「발췌 + 그 전 메모」 꼴 메모의 머리말 · 층 안내 — 어느 길이 만든 것이든 다음에 같은 방식으로 층을 가른다
_EXCERPT_MEMO_HEADS = (LOST_SESSION_HEAD, STALE_RESET_HEAD, ENGINE_SWITCH_HEAD)
_EXCERPT_MEMO_OLDER_NOTES = (LOST_SESSION_OLDER_NOTE, STALE_RESET_OLDER_NOTE, ENGINE_SWITCH_OLDER_NOTE)


_EXCERPT_MSG_RE = re.compile(r"(?m)^(?=\[(?:유저|클로드)\] )")


def recent_excerpt_title(conv: str, turns: int, max_chars: int) -> str:
    """발췌 제목 줄. 「실린 메시지 N개 · 본문 속 줄머리는 │ 뒤에」를 적어 둔다 — 붙일 때(memo_view) 이 줄이 있고 조각 수가 N 인 발췌만
    메시지 단위로 줄인다. conv 는 `_fetch_recent_conversation` 이 만든 것이어야 한다(본문 속 `[유저] ` 줄머리를 「│ 」 뒤로 민다)."""
    n = len(_EXCERPT_MSG_RE.findall(conv))
    return (f"## 최근 대화 {turns}건 (발췌 — 메시지당 앞 {max_chars:,}자까지, 잘린 메시지는 [잘림] 표시 · 실린 메시지 {n}개 · "
            "본문 속 줄머리 [유저]·[클로드] 는 「│ 」 뒤에 인용)\n")


def compose_lost_session_memo(conv: str, prev: str, turns: int, max_chars: int, now: str,
                              head: str = LOST_SESSION_HEAD, intro: str = LOST_SESSION_INTRO,
                              older_note: str = LOST_SESSION_OLDER_NOTE) -> str:
    """세션 기록 파일을 잃고(`No conversation found`) 새 세션으로 넘어갈 때의 인계 메모 본문 — 순수 함수.
    head · intro · older_note 를 바꿔 요약 없이 리셋하는 다른 길(자동 리셋의 메시지 적은 세션)도 같은 꼴로 쓴다.
    요약을 시킬 세션이 없어 최근 대화 발췌가 전부다. 서버에 남아 있던 메모(잃은 세션이 시작되기 전에 저장된 것)는 버리지 않고
    뒤에 붙인다 — 발췌보다 오래된 결정은 거기에만 있다(2026-12-04 사주 이사: 12-02 결정이 발췌 20건 밖이었다).
    앞 메모도 이 길이 만든 것이면(세션을 거듭 잃은 담당) 그 발췌는 지금 발췌가 대신하고 그 안의 「그 전 메모」 층만 물려받는다 —
    통째로 겹쳐 넣으면 상한에서 잘리는 쪽이 정작 남겨야 할 요약 층이 된다."""
    mark = LOST_SESSION_OLDER_MARK.strip()
    # 발췌 안에 표지 줄과 같은 글이 있으면(이 코드를 다루는 대화) 다음에 층을 가를 때 엉뚱한 데서 갈린다 → 표지 모양만 깬다
    conv = conv.replace(mark, mark.replace("## ", "## (인용) ", 1))
    memo = (f"{head} (저장 {now})\n"
            f"{intro}\n\n"
            f"{recent_excerpt_title(conv, turns, max_chars)}{conv}")
    older = (prev or "").strip()
    if older.startswith(_EXCERPT_MEMO_HEADS):
        at = older.find(LOST_SESSION_OLDER_MARK)
        older = older[at + len(LOST_SESSION_OLDER_MARK):] if at >= 0 else ""
        for note in _EXCERPT_MEMO_OLDER_NOTES:
            if older.startswith(note):
                older = older[len(note):]
                break
        older = older.strip()   # 이미 상한을 거친 층이라 다시 자르지 않는다
    elif len(older) > LOST_SESSION_OLDER_MAX:
        total = len(older)
        older = older[:LOST_SESSION_OLDER_MAX] + f"\n…[잘림: 그 전 메모 {total:,}자 중 앞 {LOST_SESSION_OLDER_MAX:,}자만 표시]"
    if len(older) < 20:
        return memo
    return f"{memo}{LOST_SESSION_OLDER_MARK}{older_note}{older}"


def _save_excerpt_memo(project: str, label: str, **compose_kw) -> str:
    """LLM 호출 없이 최근 대화 발췌(+ 서버에 있던 메모)를 인계 메모로 저장한다. 돌려주는 값:
    saved · empty(남길 대화가 없다) · failed(최근 대화나 서버의 기존 메모를 못 읽었거나 저장이 안 됐다 — 있던 메모는 그대로).
    남길 대화가 없거나 기존 메모를 읽지 못하면 아무것도 쓰지 않는다 — 있던 메모를 지우는 것보다 그대로 두는 편이 낫다."""
    api_key = config.get("api_key", "")
    if not api_key:
        return "failed"
    turns = config.get("session_recent_turns", 20)
    max_chars = config.get("session_recent_max_chars", 3000)
    conv = _fetch_recent_conversation(project, limit=turns, max_chars=max_chars, none_on_error=True)
    if conv is None:
        logger.warning(f"{label} memo skipped for {project}: could not read the recent conversation")
        return "failed"
    if not conv:
        logger.warning(f"{label} memo skipped for {project}: no recent conversation")
        return "empty"
    import urllib.parse
    from daemon import owner_turn
    own = owner_turn.own_memo(project)
    res = ({"summary": own} if own is not None else
           api_request(api_key, "GET", f"/api/bot/session-summary?project={urllib.parse.quote(project)}", timeout=5))
    if res is None:
        logger.warning(f"{label} memo skipped for {project}: could not read the stored memo (kept as is)")
        return "failed"
    memo = compose_lost_session_memo(conv, res.get("summary") or "", turns, max_chars,
                                     datetime.now().strftime("%Y-%m-%d %H:%M"), **compose_kw)
    return "saved" if _save_session_summary(project, memo) else "failed"


def save_lost_session_memo(project: str) -> bool:
    """세션 기록 파일이 없어 새 세션으로 넘어가기 직전에 부른다 — 최근 대화 발췌를 인계 메모로 남긴다.
    전에는 이 길만 저장 없이 리셋해서 새 세션이 빈손으로(또는 한참 전 메모만 들고) 열렸다."""
    return _save_excerpt_memo(project, "Lost-session") == "saved"


def main_session_project(key: str) -> str | None:
    """세션 키 → 담당 키. 본 세션(`<루트>:default` · `branch:N:default`)만 — 팀원 · 칸반 · 데모 · 세션 매니저 키는 None.
    인계 메모를 읽고 쓰는 것은 본 세션뿐이다(다른 키로 쓰면 본 세션 메모를 덮거나 헛쓰기)."""
    if not key.endswith(":default"):
        return None
    project = key[: -len(":default")]
    if not project or project == SESSION_MANAGER_PROJECT or project.startswith("demo_"):
        return None
    if ":" in project:
        head, _, tail = project.partition(":")
        if head != "branch" or not tail.isdigit():
            return None
    return project


def stale_reset_intro(message_count: int, reason: str, transcript: str = "") -> str:
    """요약 없이 리셋된 세션의 인계 메모 머리 안내 — 순수 함수."""
    text = (f"이전 세션은 메시지가 {message_count}건뿐이라 AI 요약 없이 자동 리셋됐습니다({reason}). "
            "그 세션에서 오간 대화는 아래 최근 대화의 뒤쪽에 있습니다. 다만 답변은 메시지마다 앞부분만 남았고 도구 작업의 세부는 없으니, "
            "이어서 할 일이 그 세션의 작업에 기대면 `docs/` 의 해당 문서나 아래 대화 파일에서 확인하세요.")
    if transcript:
        text += f"\n방금 리셋된 세션의 대화 파일: `{transcript}` (크므로 Read 말고 Grep)"
    return text


def save_stale_reset_memo(key: str, session_id: str, message_count: int, reason: str, seat_dir: str | None = None) -> str:
    """자동 리셋이 「메시지 적은 세션」을 요약 없이 리셋하기 직전에 부른다 — 최근 대화 발췌를 인계 메모로 남긴다(LLM 호출 0).
    메시지가 적어도 문맥이 25만을 넘긴 세션은 큰 작업을 한 세션이다. 전에는 메모를 갱신하지 않아 새 세션이 그 앞 세션의 메모만 들고 열렸다
    (2026-12-05 peter-voice: 문맥 33만~36만 세션이 하루 네 번 그렇게 지워져 같은 메모가 세 번 주입됐다).
    메시지 3건 이하의 대화는 최근 20건 발췌 안에 다 들어온다. 돌려주는 값: saved · empty · failed · skip(메모를 읽지 않는 세션 키)."""
    project = main_session_project(key)
    if not project:
        return "skip"
    transcript = _session_transcript_path(session_id, seat_dir or None) if session_id else ""
    return _save_excerpt_memo(project, "Stale-reset", head=STALE_RESET_HEAD,
                              intro=stale_reset_intro(message_count, reason, transcript),
                              older_note=STALE_RESET_OLDER_NOTE)


def engine_switch_intro(prev: str, engine: str, transcript: str = "") -> str:
    """엔진이 바뀌어 새 세션으로 여는 담당의 인계 메모 머리 안내 — 순수 함수."""
    text = (f"이 담당의 엔진이 {prev} 에서 {engine} (으)로 바뀌어 새 세션으로 넘어왔습니다. 세션은 엔진마다 따로라 앞 엔진의 세션을 "
            "이어받지 못해, AI 요약 없이 최근 대화 발췌를 넘깁니다. 발췌의 `[클로드]` 는 엔진과 상관없이 그때 이 담당이 한 답변입니다. "
            "답변은 메시지마다 앞부분만 남았고 도구 작업의 세부는 없으니, 이어서 할 일이 앞 대화의 작업에 기대면 "
            "`docs/` 의 해당 문서나 대화 조회 API 로 확인하세요.")
    if transcript:
        text += f"\n앞 엔진(claude) 세션의 대화 파일: `{transcript}` (크므로 Read 말고 Grep)"
    return text


def save_engine_switch_memo(project: str, prev: str, engine: str, transcript: str = "") -> str:
    """엔진이 바뀐 첫 턴, 새 엔진을 새 세션으로 열기 직전에 부른다 — 최근 대화 발췌(+ 서버에 있던 메모)를 인계 메모로 남긴다(LLM 호출 0).
    돌려주는 값: saved · empty · failed · skip(메모를 읽지 않는 세션 키)."""
    if not main_session_project(session_key(project)):
        return "skip"
    return _save_excerpt_memo(project, "Engine-switch", head=ENGINE_SWITCH_HEAD,
                              intro=engine_switch_intro(prev, engine, transcript),
                              older_note=ENGINE_SWITCH_OLDER_NOTE)


SEAT_CHANGE_INTRO = ("이 담당의 코덱스 세션이 다른 좌석(로그인 폴더)으로 옮겨져 새 세션으로 넘어왔습니다. 코덱스 세션 기록은 좌석 폴더 안에 있어 "
                     "앞 세션을 이어받지 못해, 요약 없이 최근 대화 발췌를 넘깁니다. 아래 발췌보다 앞선 대화는 이 메모에 없으니 "
                     "필요하면 대화 조회 API 로 거슬러 올라가 확인하세요.")


def save_codex_fresh_memo(project: str, seat_change: bool = False) -> str:
    """코덱스 · 제미나이 세션을 이어받지 못해(좌석이 바뀜 · 세션 기록 없음) 새 세션으로 넘어가기 직전에 부른다.
    claude 의 세션 못 찾음 길(save_lost_session_memo)과 같은 발췌 메모. 본 세션 키만 — 칸반 카드 키는 skip."""
    if not main_session_project(session_key(project)):
        return "skip"
    if seat_change:
        return _save_excerpt_memo(project, "Codex-seat-change", intro=SEAT_CHANGE_INTRO)
    return _save_excerpt_memo(project, "Lost-session")


def _session_transcript_path(session_id: str, config_dir: str | None = None) -> str:
    """Claude Code 세션 원본 대화 파일(<config>/projects/<slug>/<sid>.jsonl) 경로. 못 찾으면 ''."""
    bases = [Path(config_dir).expanduser()] if config_dir else []
    bases.append(Path.home() / ".claude")
    for base in bases:
        try:
            for p in (base / "projects").glob(f"*/{session_id}.jsonl"):
                return str(p)
        except Exception:
            pass
    return ""


def retro_settings() -> dict:
    """비우기 전 회고 (2026-10-31 Sean 승인 — 문구 묶음이 아니라 세션 위생 계획 제안 4).
    config.json `session_retro`: {"enabled": true, "path": "docs/playbook.md", "max_lines": 15, "max_turns": 12, "timeout_sec": 420}"""
    d = {"enabled": True, "path": "docs/playbook.md", "max_lines": 15, "max_turns": 12, "timeout_sec": 420}
    raw = config.get("session_retro")
    if isinstance(raw, dict):
        d.update({k: v for k, v in raw.items() if v is not None})
    elif isinstance(raw, bool):
        d["enabled"] = raw
    return d


def build_retro_block(playbook_path: str, max_lines: int, today: str) -> str:
    """요약 호출에 앞세우는 회고 지시. 요약과 같은 `claude -p --resume` 한 번에 돌아 프리필(문맥 전체)은 한 번만 낸다.
    규칙은 인계 요약과 같다 — 대화에 실제로 있던 것만, 불확실은 표시(티켓 #29 날조 사고의 교훈)."""
    return (
        "세션이 곧 리셋됩니다. 두 가지를 **순서대로** 하세요.\n\n"
        f"[1] 회고를 파일에 남기기 — 이 세션에서 배운 것을 `{playbook_path}` 에 갱신하세요(없으면 만드세요. 파일 맨 위 제목은 "
        "`# 플레이북 — 이 담당자가 일을 더 잘하게 된 기록`).\n"
        f"    파일 제목 바로 아래에 `## 회고 {today} (세션 리셋 전)` 절을 **추가**합니다(기존 절은 지우지 말 것, 최신이 위). 항목은 세 가지뿐입니다:\n"
        "    - 잘 된 방법: 같은 일을 다음에 더 빨리·정확히 하는 데 쓸 절차·명령·판단 기준\n"
        "    - 실패·함정: 시간을 잃은 원인과 피하는 법\n"
        "    - 유저 피드백·규칙: 유저가 고치라고 했거나 확정한 기준\n"
        "    규칙: ① 이 대화에 실제로 있었던 것만, 줄 끝에 근거(날짜·요지)를 괄호로 ② 추측·일반론·이미 플레이북에 있는 내용은 쓰지 않는다 — "
        f"해당 없으면 그 항목에 '없음' ③ 세 항목 합쳐 {max_lines}줄 이내 ④ 외부 서비스(구글·쿠팡·네이버·결제·관공서·API 등) 경험은 "
        "`docs/lessons/<service>-<task>.md` 규칙대로 별도 파일에 ⑤ 자격증명 값·고객 개인정보는 적지 않는다 "
        "⑥ 플레이북이 400줄을 넘으면 가장 오래된 회고 절부터 `docs/playbook-archive.md` 로 옮긴다.\n"
        "    배운 것이 정말 없으면 파일을 만들지 말고 [2]로 넘어가세요.\n\n"
        "[2] 인계 요약 — 아래 지시대로 요약을 **마지막 응답 본문으로** 출력하세요 (파일에 쓴 회고 내용을 다시 적지 마세요).\n\n"
    )


def summary_call_env(config: dict, account_config_dir) -> dict:
    """비우기 직전 회고·인계 요약 호출의 env — 본 턴과 같되 **압축 창만 뺀다**.
    회고는 원문 전체를 봐야 한다. 압축 창(config claude_auto_compact_window, 2026-10-31 Sean 결정 40만)이 켜져 있으면
    문맥이 창을 넘은 세션은 이 턴 첫 호출에서 CLI 가 먼저 압축해 버려 회고가 압축 요약을 보고 쓰이게 된다.
    이 한 호출만 창을 빼서 비우기 직전 회고는 항상 전체 대화에서 나온다."""
    env = build_claude_env(config, account_config_dir)
    env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
    return env


_summary_inflight: set = set()
_summary_inflight_lock = threading.Lock()


def save_session_context(project: str, retro: bool | None = None, out: dict | None = None,
                         account_name: str | None = None, switch_to: tuple | None = None) -> bool:
    """Save session context before reset: ask Claude to summarize, then store.

    retro=False 면 회고 없이 요약만(기본 None = 전역 session_retro 대로). out 을 주면 결과를 채운다:
    kind = "summary"(AI 요약 저장) · "fallback"(요약 실패 → 최근 대화 원본만 저장) · "none"(저장 못 함) · "busy", usage/cost/turns = CLI result 값.
    서버 저장이 실패하면 False(kind "none") — 호출자는 리셋하지 않는다.
    account_name 을 주면 그 계정 라벨로 요약을 돌린다(호출자가 이미 해석해 자리를 판정한 경우 — 두 번 해석하다 어긋나지 않게).
    같은 세션의 요약이 이미 돌고 있으면(2시간 스윕과 쉼 요약이 겹친 경우) 호출하지 않고 False — `--resume` 두 개가 한 세션에 붙지 않게.
    switch_to=(앞 엔진, 새 엔진) 이면 엔진 전환 인계다(daemon/engine_handoff.py): 세션은 리셋되지 않고 남으므로 요약 지시의 첫 문장이 그렇게 바뀌고,
    메모 머리에 전환 사실을 적는다. 요약이 안 되면 「최근 대화 원본」 폴백을 쓰지 않고 False — 호출자가 발췌 메모(그 전 메모 층 보존)를 쓴다."""
    key = session_key(project)
    from daemon import owner_turn
    which = owner_turn.side(project)
    if which == owner_turn.ROOM:   # 초대받은 사람 쪽 세션 — 요약을 만들지 않고 비워도 된다(새 세션은 채팅 발췌로 열린다)
        if out is not None:
            out["kind"] = "summary"
        return True
    if which:
        retro = False   # 회고는 방의 문서(플레이북)에 적힌다 — 초대받은 사람도 본다
    with _summary_inflight_lock:
        if key in _summary_inflight:
            logger.info(f"Session summary already running for {project} — skipped")
            if out is not None:
                out["kind"] = "busy"
            return False
        _summary_inflight.add(key)
    try:
        res: dict = {}
        # 엔진 전환이 아닐 때는 호출 모양을 그대로 둔다(기존 길 · 기존 시험의 대역과 같은 인자)
        ok = (_save_session_context(project, retro, res, account_name, switch_to) if switch_to
              else _save_session_context(project, retro, res, account_name))
        if out is not None:
            out.update(res)
            out.setdefault("kind", "none")
        return ok
    finally:
        with _summary_inflight_lock:
            _summary_inflight.discard(key)


def switch_summary_head(prev: str, engine: str, now: str) -> str:
    """AI 요약이 붙은 엔진 전환 메모의 머리 — 순수 함수."""
    return (f"{ENGINE_SWITCH_SUMMARY_HEAD} (저장 {now})\n"
            f"이 담당의 엔진이 {prev} 에서 {engine} (으)로 바뀌었습니다. 아래 요약은 앞 엔진({prev})의 세션이 엔진을 넘기기 직전에 쓴 것이고, "
            "그 세션은 지워지지 않고 남아 있습니다. 최근 대화 발췌의 `[클로드]` 는 엔진과 상관없이 그때 이 담당이 한 답변입니다.")


def _save_session_context(project: str, retro_override: bool | None, out: dict, account_override: str | None = None,
                          switch_to: tuple | None = None) -> bool:
    key = session_key(project)
    with sessions_lock:
        sess = g.sessions.get(key)
    recent_turns = config.get("session_recent_turns", 20)
    # 인계용 발췌는 메시지당 500자(기본)로는 표·시나리오가 중간에서 끊긴다 (티켓 #29).
    recent_max_chars = config.get("session_recent_max_chars", 3000)
    if not sess or not sess.get("session_id"):
        if switch_to:
            return False   # 엔진 전환 인계는 폴백을 쓰지 않는다 — 호출자가 발췌 메모를 쓴다
        conv = _fetch_recent_conversation(project, limit=10, max_chars=recent_max_chars)
        if conv:
            fallback = f"[자동 요약 — 이전 세션 요약 불가, 최근 대화 원본]\n\n{conv}"
            if _save_session_summary(project, fallback):
                logger.info(f"Session context fallback saved for {project}")
                out["kind"] = "fallback"
                return True
        return False

    sid = sess["session_id"]
    project_dir = get_project_dir(project)

    # 브랜치 → 부모 → 루트 (카드 823). 전엔 "branch:N" 으로 프로젝트 설정을 조회해 브랜치 요약이 늘 기본 계정으로 돌았다
    account_name = account_override or resolve_account_name(project)
    account_config_dir = seat_config_dir(account_name)

    # 다음 세션이 요약을 원본과 대조할 수 있도록 이전 세션 대화 파일 경로를 함께 남긴다.
    transcript = _session_transcript_path(sid, account_config_dir)
    source_note = (f"\n\n## 원본 기록\n이전 세션 대화 파일: `{transcript}`" if transcript else "")

    # 슬라이딩 윈도우 단기기억(작업 A):
    # 최근 N건은 다음 세션에 발췌로 붙일 것이므로, 요약에서는 그 이전만 다룬다.
    # recent_raw를 요약 프롬프트에 '제외 대상'으로 명시해 경계를 내용 기준으로 고정 →
    # 저장 시점에 [요약(N건 이전) + 발췌(최근 N건)]이 확정되어 중복/누락 없음(경계 정합).
    # 발췌는 메시지별로 잘릴 수 있어 '원문 그대로'라고 쓰면 안 된다 — 모델이 잘린 뒤를
    # 지어내 '확정'으로 적은 사고가 있었다 (티켓 #29, 2026-10-08).
    recent_raw = _fetch_recent_conversation(project, limit=recent_turns, max_chars=recent_max_chars)
    retro = retro_settings()
    retro_on = bool(retro.get("enabled")) and not project.startswith("demo_") and retro_override is not False
    playbook_rel = str(retro.get("path") or "docs/playbook.md")
    playbook_abs = os.path.join(project_dir, playbook_rel) if project_dir else playbook_rel
    playbook_mtime_before = os.path.getmtime(playbook_abs) if os.path.exists(playbook_abs) else None
    retro_block = build_retro_block(playbook_rel, int(retro.get("max_lines") or 15),
                                    datetime.now().strftime("%Y-%m-%d")) if retro_on else ""
    opening = ("세션이 곧 리셋됩니다. 다음 세션에서 이어갈 수 있도록 지금까지의 핵심 맥락을 요약해주세요.\n" if not switch_to else
               f"이 담당의 엔진이 {switch_to[0]} 에서 {switch_to[1]} (으)로 바뀝니다. 이 세션은 지워지지 않고 남지만, 다음 턴부터는 다른 엔진의 "
               "새 세션이 일을 이어갑니다. 그 세션이 이어갈 수 있도록 지금까지의 핵심 맥락을 요약해주세요.\n")
    summary_prompt = retro_block + (
        f"{opening}"
        "아래 '최근 대화'는 다음 세션에도 이 발췌 그대로 함께 전달되므로 요약에서는 제외하고, "
        "그 이전 내용만 요약하세요 (최근 대화 내용을 다시 적지 마세요):\n"
        "1. 현재 진행 중인 작업과 상태\n"
        "2. 최근 내린 주요 결정사항\n"
        "3. 아직 완료되지 않은 과제\n"
        "4. 중요한 컨텍스트 (에러, 제약사항 등)\n"
        "간결하게 500자 이내로 작성해주세요.\n\n"
        "반드시 지킬 것 — 다음 세션은 이 요약을 근거로 바로 작업합니다:\n"
        "- 이 대화나 아래 발췌에 실제로 있는 내용만 적으세요. 원문에 없는 결정·수치·문구를 만들지 마세요.\n"
        "- 발췌는 메시지마다 잘렸을 수 있습니다. `[잘림: …]` 뒤에 있었을 내용을 추측해 채우지 마세요. "
        "잘린 메시지에 중요한 결정이 걸려 있으면, 이 대화에서 그 전문이 실제로 보일 때만 요약에 적고 "
        "아니면 '원문 확인 필요(잘림)'라고만 적으세요.\n"
        "- 기억이 불확실한 내용은 '원문 확인 필요'라고 적으세요.\n"
        "- '확정'은 유저가 명시적으로 확정한 것에만 쓰세요. 초안·제안·추정은 그렇게 구분해 적으세요.\n"
        # 아래 두 줄 = evolution 「인계 메모 지시문에 두 줄 — 값 뒤에 다시 볼 자리」(2026-12-26). 앞 메모의 값이 틀린 뒤에도
        # 확인 없이 다음 메모로 옮겨지던 것을 막는다 — 값 뒤에 자리가 있으면 다음 세션이 지금 값을 다시 본다(시험 48/48 · 없으면 0/84).
        # 문구는 잰 그대로다(바꾸면 evolution 이 다시 재야 한다). 되돌리기 = 두 줄 삭제.
        "- 지금 상태를 말하는 줄(설정 · 모델 · 버전 · 요금 · 한도 · 켜짐/꺼짐 · 누가 하는 중)에는 그 값을 다시 볼 수 있는 파일 경로나 확인 명령을 바로 뒤 괄호에 적으세요. 예: 「요금 39,000원 (원본: `docs/pricing.md`)」\n"
        "- 앞 인계 메모에서 본 것을 이 대화에서 다시 확인하지 않고 옮길 때는 「(앞 메모에서 옮김, 확인 안 함)」이라고 적으세요.\n"
        "- 결과물을 파일로 저장해 두었다면 그 경로를 적으세요.\n\n"
        "--- 최근 대화 (요약 제외 대상 · 다음 세션에 이 발췌 그대로 전달됨 · 메시지별로 잘렸을 수 있음) ---\n"
        f"{recent_raw or '(최근 대화 없음)'}"
    )

    # --verbose 필수: CLI가 "When using --print, --output-format=stream-json requires --verbose"로
    # exit 1 하며 즉시 죽는다(1초). 이 인자가 없어 AI 요약이 항상 실패하고 폴백(원문)만
    # 저장되고 있었다 — 2026-07-27 실측으로 확인·수정.
    cmd = [CLAUDE_CMD, "-p", "--output-format", "stream-json", "--verbose"]
    if retro_on:
        # 회고는 파일을 읽고 쓴다 — 본 턴과 같은 권한, 도구 루프 상한
        cmd.extend(["--dangerously-skip-permissions", "--max-turns", str(int(retro.get("max_turns") or 12))])
    cmd.extend(["--resume", sid, "--", summary_prompt])
    claude_env = summary_call_env(config, account_config_dir)

    # 19.5MB 세션 요약에 실측 25초. 더 큰 세션(30~70MB)도 있어 60초는 빡빡하므로
    # 기본 180초로 늘리고 config로 조정 가능하게 한다. 회고가 켜져 있으면 도구 호출이 더 있어 더 길게.
    wait_sec = config.get("session_summary_timeout_sec", 180)
    if retro_on:
        wait_sec = max(int(wait_sec), int(retro.get("timeout_sec") or 420))

    proc = None
    killer = None
    timed_out = threading.Event()
    try:
        # 회고가 켜져 있으면 파일을 읽고 쓴다 — 막이가 있는 방이면 같은 막이 안에서
        cmd = read_guard.wrap(cmd, project, project_dir or os.getcwd(), claude_env)
        proc = subprocess.Popen(
            # stderr 는 읽지 않으므로 버린다 — PIPE 로 두면 64KB 가 차는 순간 CLI 가 멈춘다
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            # stdin=DEVNULL: CLI가 stdin을 3초 기다리며 "no stdin data received" 경고를
            # 내고 그만큼 늦어진다. 요약은 인자로 프롬프트를 주므로 stdin이 필요 없다.
            stdin=subprocess.DEVNULL,
            cwd=project_dir, env=claude_env, shell=IS_WINDOWS,
        )

        # 아래 읽기 루프는 CLI 가 stdout 을 닫을 때까지 막힌다 — CLI 가 멈추면 호출자(쉼 요약은 프로젝트 잠금을 쥐고 있다)가
        # 영영 못 돌아온다. 시간이 지나면 죽여서 루프를 끝낸다(2026-12-05).
        def _kill():
            timed_out.set()
            try:
                proc.kill()
            except Exception:
                pass

        killer = threading.Timer(float(wait_sec), _kill)
        killer.daemon = True
        killer.start()

        summary_text = ""
        final_result = ""
        got_result = False
        result_error = False
        for line in proc.stdout:
            line = line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = event.get("type", "")
            if etype == "assistant" and "message" in event:
                for block in event["message"].get("content", []):
                    if block.get("type") == "text":
                        summary_text += block.get("text", "")
            elif etype == "content_block_delta":
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta":
                    summary_text += delta.get("text", "")
            elif etype == "result":
                got_result = True
                # 한도 · 인증 · 도구 루프 상한(error_max_turns) 같은 오류 결과는 요약이 아니다 — 그 문구가 인계 메모로 저장되면 안 된다
                result_error = bool(event.get("is_error")) or (event.get("subtype") or "success") != "success"
                if event.get("result"):
                    final_result = event["result"]
                out.update(usage=event.get("usage"), cost=event.get("total_cost_usd"), turns=event.get("num_turns"))
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        # 회고가 켜져 있으면 중간 텍스트(도구 사이의 말)가 섞이므로 마지막 응답(result)만 요약으로 쓴다
        if final_result.strip():
            summary_text = final_result
        summary_text = _strip_ansi(summary_text).strip()
        if retro_on:
            after = os.path.getmtime(playbook_abs) if os.path.exists(playbook_abs) else None
            if after and after != playbook_mtime_before:
                logger.info(f"[retro] {project} playbook updated: {playbook_abs}")
            else:
                logger.info(f"[retro] {project} no playbook change")

        bad = ("timed out" if timed_out.is_set() else "error result" if result_error
               else f"exit {proc.returncode} without a result" if (not got_result and proc.returncode not in (0, None)) else "")
        if bad:
            logger.warning(f"Session summary call for {project} not usable ({bad}) — using fallback")
        elif summary_text and len(summary_text) > 20:
            # 슬라이딩 윈도우: 요약(N턴 이전) + 최근 N턴 원문을 함께 저장.
            # 경계는 위 recent_raw로 이미 고정됨(요약에서 제외하도록 지시). 저장/주입 시점 재조회 없음.
            combined = summary_text
            if switch_to:
                combined = f"{switch_summary_head(switch_to[0], switch_to[1], datetime.now().strftime('%Y-%m-%d %H:%M'))}\n\n{summary_text}"
            if recent_raw:
                combined += f"\n\n{recent_excerpt_title(recent_raw, recent_turns, recent_max_chars)}{recent_raw}"
            combined += source_note
            if _save_session_summary(project, combined):
                out["kind"] = "summary"
                return True
            return False   # 서버 저장 실패 — 폴백도 같은 길이라 다시 쏘지 않는다. 호출자는 리셋하지 않는다
        else:
            logger.warning(f"Summary too short for {project}, using fallback")
    except Exception as e:
        logger.error(f"Failed to get session summary for {project}: {e}")
    finally:
        if killer is not None:
            killer.cancel()
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()   # 예외로 빠져나온 경우 — 남은 프로세스가 같은 세션에 붙어 있지 않게
            except Exception:
                pass

    if switch_to:
        return False   # 엔진 전환 인계는 폴백을 쓰지 않는다 — 호출자가 발췌 메모(그 전 메모 층 보존)를 쓴다
    conv = _fetch_recent_conversation(project, limit=10, max_chars=recent_max_chars)
    if conv:
        fallback = f"[자동 요약 — AI 요약 실패, 최근 대화 원본]\n\n{conv}{source_note}"
        if _save_session_summary(project, fallback):
            out["kind"] = "fallback"
            return True
    return False


# ─── Codex session management ──────────────────────────────────

_codex_sessions: dict = {}
_codex_sessions_lock = threading.Lock()


def load_codex_sessions():
    global _codex_sessions
    try:
        if CODEX_SESSIONS_PATH.exists():
            data = json.loads(CODEX_SESSIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _codex_sessions = data
                logger.info(f"Codex sessions loaded: {len(data)} active")
                return
    except Exception as e:
        logger.warning(f"Failed to load codex sessions: {e}")
    _codex_sessions = {}


def _save_codex_sessions():
    try:
        with _codex_sessions_lock:
            data = dict(_codex_sessions)
        CODEX_SESSIONS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning(f"Failed to save codex sessions: {e}")


def get_codex_session_id(project: str) -> str | None:
    with _codex_sessions_lock:
        return _codex_sessions.get(project, {}).get("session_id")


def get_codex_session(project: str) -> dict:
    """이 담당의 코덱스 세션 기록 사본(없으면 {}) — 엔진 전환 인계가 「마지막으로 돈 때」를 본다."""
    with _codex_sessions_lock:
        return dict(_codex_sessions.get(project) or {})


def put_codex_session(project: str, record: dict) -> None:
    """세션 기록을 통째로 되돌려 놓는다 — 엔진 전환 인계가 새 세션으로 열려고 비웠는데 그 턴이 돌지 못했을 때."""
    with _codex_sessions_lock:
        _codex_sessions[project] = dict(record)
    _save_codex_sessions()


def get_codex_session_ctx(project: str) -> dict:
    """이 세션에 마지막으로 넣어 준 시스템 지침의 표식: {"ctx_hash": str|None, "ctx_fed_at": float|None}.
    표식이 없으면 AGENTS.md 시절에 만들어진 세션이다(지침을 대화에 받은 적이 없다)."""
    with _codex_sessions_lock:
        sess = _codex_sessions.get(project, {})
        return {"ctx_hash": sess.get("ctx_hash"), "ctx_fed_at": sess.get("ctx_fed_at")}


def get_codex_session_seat(project: str) -> str | None:
    """이 세션이 만들어진 좌석 이름(~/.codex-seats/<이름>). 기본 폴더에서 만든 세션이면 None."""
    with _codex_sessions_lock:
        return _codex_sessions.get(project, {}).get("seat")


def update_codex_session(project: str, session_id: str, ctx_hash: str | None = None, seat: str | None = None):
    """ctx_hash 를 주면 「이 턴에 시스템 지침을 stdin 으로 넣었다」는 표식을 함께 남긴다.
    seat 은 이 턴이 돈 좌석 — 세션 기록이 그 좌석 폴더에 있으므로 재개도 같은 좌석으로 해야 한다."""
    now = datetime.now().isoformat()
    with _codex_sessions_lock:
        sess = _codex_sessions.setdefault(project, {"created_at": now, "message_count": 0})
        sess["session_id"] = session_id
        sess["last_used"] = now
        sess["message_count"] = sess.get("message_count", 0) + 1
        if seat:
            sess["seat"] = seat
        else:
            sess.pop("seat", None)
        if ctx_hash:
            sess["ctx_hash"] = ctx_hash
            sess["ctx_fed_at"] = time.time()
    _save_codex_sessions()


def reset_codex_session(project: str, reason: str = ""):
    with _codex_sessions_lock:
        removed = _codex_sessions.pop(project, None)
    if removed:
        _save_codex_sessions()
        logger.info(f"Codex session reset for {project}" + (f" ({reason})" if reason else ""))


# ─── Gemini session management (코덱스와 같은 구조, 파일만 다름) ───

_gemini_sessions: dict = {}
_gemini_sessions_lock = threading.Lock()


def load_gemini_sessions():
    global _gemini_sessions
    try:
        if GEMINI_SESSIONS_PATH.exists():
            data = json.loads(GEMINI_SESSIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _gemini_sessions = data
                logger.info(f"Gemini sessions loaded: {len(data)} active")
                return
    except Exception as e:
        logger.warning(f"Failed to load gemini sessions: {e}")
    _gemini_sessions = {}


def _save_gemini_sessions():
    try:
        with _gemini_sessions_lock:
            data = dict(_gemini_sessions)
        GEMINI_SESSIONS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning(f"Failed to save gemini sessions: {e}")


def get_gemini_session_id(project: str) -> str | None:
    with _gemini_sessions_lock:
        return _gemini_sessions.get(project, {}).get("session_id")


def get_gemini_session(project: str) -> dict:
    """이 담당의 제미나이 세션 기록 사본(없으면 {})."""
    with _gemini_sessions_lock:
        return dict(_gemini_sessions.get(project) or {})


def put_gemini_session(project: str, record: dict) -> None:
    with _gemini_sessions_lock:
        _gemini_sessions[project] = dict(record)
    _save_gemini_sessions()


def update_gemini_session(project: str, session_id: str):
    now = datetime.now().isoformat()
    with _gemini_sessions_lock:
        sess = _gemini_sessions.setdefault(project, {"created_at": now, "message_count": 0})
        sess["session_id"] = session_id
        sess["last_used"] = now
        sess["message_count"] = sess.get("message_count", 0) + 1
    _save_gemini_sessions()


def reset_gemini_session(project: str, reason: str = ""):
    with _gemini_sessions_lock:
        removed = _gemini_sessions.pop(project, None)
    if removed:
        _save_gemini_sessions()
        logger.info(f"Gemini session reset for {project}" + (f" ({reason})" if reason else ""))


# ── 인계 메모를 줄여서 붙이기 (2026-12-27 · coo #1621 측정 A안) ─────────────────────────────────────────
# 메모는 새 세션의 시스템 프롬프트에 붙어 그 세션의 모든 호출에 실린다(이 맥 12/19~26: 호출당 17,908자). 발췌 20건을 오래된 답변까지
# 3,000자씩 싣고 있었고, 요약 없이 리셋한 메모는 「새 발췌 + 그 전 메모」라 같은 메시지가 두 번 실리기도 했다(323개 중 72개).
# **서버에 저장된 메모에서는 아무것도 빼지 않고 붙일 때만 줄인다**(memo_view) — 저장할 때 줄이면 요약 없는 리셋이 거듭될 때 지운 메시지의
# 유일한 사본이 다음 번에 함께 사라진다(12-27 리뷰에서 재현). 붙일 때 줄이면 끄는 즉시 저장된 모양으로 돌아간다.
#  ① 겹침: 그 전 메모의 끝과 새 발췌의 앞이 **이어져 글자까지 같은 조각들**이면 옛 쪽에서 뺀다. 글자가 같은 것만 빼므로 메모가 어떤 모양이든 한다.
#  ② 길이: 최근 8건은 그대로, 그 앞은 유저 글 1,500 · 자동 메시지(릴레이 · 하트비트) 400 · 답변 400자. 그 전 메모의 옛 발췌는 전부 「그 앞」.
#     **조각이 곧 메시지라고 믿을 수 있는 발췌에만 한다** — 제목 줄에 「실린 메시지 N개 · 본문 속 줄머리는 │ 뒤에」가 있고 조각 수가 N 인 것
#     (recent_excerpt_title · supabase.quote_body_tags, 12-27 이후 저장분). 그 전에 저장된 발췌는 본문 속 `[유저] ` 줄이 조각으로 갈려,
#     줄이면 「아래는 예시」 같은 설명이 떨어져 나가고 인용만 유저의 말처럼 남는다(12-27 리뷰에서 재현) — 그런 발췌는 길이를 줄이지 않는다.
# 요약 글 · 「원본 기록」 줄 · 층 안내는 건드리지 않는다. 측정(메모 있는 세션 323 · 호출 20,434): 메모 −34% · 호출당 −4.1천 토큰,
# 잘린 것에만 있던 경로 · 번호를 뒤에 쓴 세션 7/323. 끄기: config `session_recent_taper: false`(①은 잃는 것이 없어 늘 한다).
RECENT_TAPER_DEFAULTS = {"full": 8, "user": 1500, "auto": 400, "reply": 400}
_RECENT_TAPER_KEYS = {"full": "session_recent_full_turns", "user": "session_recent_older_user_chars",
                      "auto": "session_recent_older_auto_chars", "reply": "session_recent_older_reply_chars"}
# 자동 메시지 판정은 글머리로만 한다(대화 조회 API 는 유저/봇만 구분한다)
_AUTO_MESSAGE_HEADS = ("[relay", "[외부 relay", "[heartbeat", "[stall-check", "[카톡", "[작업", "[사실", "[자료수신")
_EXCERPT_TITLE_RE = re.compile(r"(?m)^## 최근 대화 \d+건 \(발췌[^\n]*· 실린 메시지 (\d+)개 · [^\n]*「│ 」[^\n]*\n")
_ANY_TITLE_RE = re.compile(r"(?m)^## 최근 대화 \d+건 \(발췌")       # 옛 모양 · 새 모양 가리지 않고
_EXCERPT_CUT_RE = re.compile(r" …\[잘림: 원문 ([\d,]+)자 중 앞 ([\d,]+)자만 표시\]$")
_TITLE_SIZE_RE = re.compile(r"메시지당 앞 ([\d,]+)자까지")
_SOURCE_NOTE_HEAD = "\n\n## 원본 기록\n"
_OLDER_CUT_HEAD = "\n…[잘림: 그 전 메모 "
_OLDER_CUT_LINE_RE = re.compile(r"…\[잘림: 그 전 메모 [\d,]+자 중 앞 [\d,]+자만 표시\]")


def recent_taper(cfg: dict | None = None) -> dict | None:
    """붙일 때 발췌를 줄이는 설정 — 꺼져 있으면 None. 숫자가 아닌 값은 기본값으로 둔다."""
    cfg = config if cfg is None else cfg
    on = cfg.get("session_recent_taper", True)
    if on is False or on == 0 or (isinstance(on, str) and on.strip().lower() in ("false", "off", "no", "0")):
        return None
    out = {}
    for name, key in _RECENT_TAPER_KEYS.items():
        try:
            out[name] = max(0 if name == "full" else 1, int(cfg.get(key, RECENT_TAPER_DEFAULTS[name])))
        except (TypeError, ValueError, OverflowError):
            out[name] = RECENT_TAPER_DEFAULTS[name]
    return out


def _split_memo_layer(text: str) -> dict:
    """메모 한 층 → head(발췌 앞 글) · pieces(`[유저] ` · `[클로드] ` 로 시작하는 조각, 뒤따르는 줄바꿈까지) · foot(꼬리 줄) ·
    cut(4만 자 상한에서 잘린 층) · verified · max(저장할 때의 메시지당 상한). head + pieces + foot 을 이어 붙이면 원문과 같다.
    verified = 조각이 곧 메시지다: 새 모양 제목 줄 바로 다음 줄이 메시지이고 그 뒤 조각 수가 제목에 적힌 수와 맞는다(잘린 층은 그 이하).
    요약 글 안에 제목 줄을 인용한 것이 있어도 진짜 제목은 마지막 것이다 — 진짜 제목 뒤에는 줄머리 표시가 메시지에만 오고 제목 줄은 다시 없다.
    줄여서 붙인 글은 제목 줄이 바뀌어 있어(「…자까지」 없음 · 겹침을 뺀 층은 수가 안 맞음) 다시 넣어도 verified 가 아니다 — 두 번 줄지 않는다.
    verified 가 아니면 pieces 는 층 전체를 줄머리 표시로 가른 것 — 겹침 비교(글자가 통째로 같은지)에만 쓴다."""
    foot, cut = "", False
    at = text.rfind(_OLDER_CUT_HEAD)      # 꼬리는 층의 맨 끝에 있을 때만 꼬리다
    if at >= 0 and _OLDER_CUT_LINE_RE.fullmatch(text[at + 1:].rstrip()):
        foot, text, cut = text[at:], text[:at], True
    at = text.rfind(_SOURCE_NOTE_HEAD)
    if at >= 0 and "\n" not in text[at + len(_SOURCE_NOTE_HEAD):].rstrip():
        foot, text = text[at:] + foot, text[:at]
    title = None
    for m in _EXCERPT_TITLE_RE.finditer(text):
        if text.startswith(("[유저] ", "[클로드] "), m.end()):
            title = m
    if title is not None:
        pieces = _EXCERPT_MSG_RE.split(text[title.end():])[1:]
        size = _TITLE_SIZE_RE.search(title.group(0))
        declared = int(title.group(1))
        # 제목 뒤에 발췌 제목 줄이 또 있으면 이 후보는 요약 글 속 인용이다(진짜 발췌의 본문은 그런 줄을 「│ 」 뒤로 민다)
        if size and not _ANY_TITLE_RE.search(text, title.end()) and (len(pieces) == declared or (cut and 0 < len(pieces) <= declared)):
            return {"head": text[:title.end()], "pieces": pieces, "foot": foot, "cut": cut, "verified": True,
                    "max": int(size.group(1).replace(",", ""))}
    parts = _EXCERPT_MSG_RE.split(text)
    return {"head": parts[0], "pieces": parts[1:], "foot": foot, "cut": cut, "verified": False, "max": 0}


def _overlap_run(older: list[str], newer: list[str]) -> int:
    """옛 발췌의 끝과 새 발췌의 앞이 이어져 겹치는 조각 수(글자가 통째로 같을 때만). 두 발췌는 같은 대화의 창이라 겹침은 늘 이 모양이다.
    한 건만 겹치고 그것이 짧은 글(「응」 · 「진행해」)이면 우연히 같은 다른 메시지일 수 있어 겹침으로 보지 않는다.
    문구가 고정된 글(하트비트와 「할 일 없음」)은 다른 때의 것이어도 이어져 같으면 빠진다 — 글자가 같아 읽는 쪽이 잃는 것은 횟수뿐이다."""
    a = [x.rstrip() for x in older]
    b = [x.rstrip() for x in newer]
    for k in range(min(len(a), len(b)), 0, -1):
        if a[-k:] == b[:k]:
            return k if (k >= 2 or len(a[-1]) >= 40) else 0
    return 0


def _older_limit(piece: str, taper: dict) -> int:
    if piece.startswith("[클로드] "):
        return taper["reply"]
    return taper["auto"] if piece[len("[유저] "):].startswith(_AUTO_MESSAGE_HEADS) else taper["user"]


def _cap_excerpt_piece(piece: str, taper: dict, stored_max: int) -> str:
    """발췌 메시지 하나를 「그 앞」 상한으로 줄인다. 저장할 때 이미 잘린 메시지는 [잘림] 표시의 원문 길이를 물려받는다 —
    표시가 저장 상한과 맞을 때만(유저가 붙여 넣은 글 끝의 같은 모양 표시를 원문 길이로 읽지 않게)."""
    body = piece.rstrip("\n")
    tail = piece[len(body):]
    cut = body.index("] ") + 2
    tag, text = body[:cut], body[cut:]
    lim = _older_limit(piece, taper)
    total = len(text)
    m = _EXCERPT_CUT_RE.search(text)
    if m:
        orig, shown = (int(x.replace(",", "")) for x in m.groups())
        if shown == stored_max and orig > shown and m.start() >= shown:
            total, text = orig, text[:m.start()]
    if len(text) <= lim:
        return piece
    return f"{tag}{text[:lim].rstrip()} …[잘림: 원문 {total:,}자 중 앞 {lim:,}자만 표시]{tail}"


def _taper_title(head: str, taper: dict, full: int, stored_max: int) -> str:
    """발췌 제목 줄(head 의 마지막 줄)의 「메시지당 앞 N자까지」를 실제로 붙는 모양으로 고친다 — 조각마다의 [잘림] 표시와 어긋나지 않게.
    저장 상한보다 큰 설정값은 저장 상한으로 적는다(저장분이 이미 그만큼만 갖고 있다)."""
    lim = {k: min(taper[k], stored_max) for k in ("user", "auto", "reply")}
    older = f"유저 글 {lim['user']:,}자 · 릴레이·하트비트 {lim['auto']:,}자 · 답변 {lim['reply']:,}자까지"
    at = head.rfind("\n", 0, len(head) - 1) + 1
    new = _TITLE_SIZE_RE.sub((lambda m: f"최근 {full}건은 메시지당 앞 {m.group(1)}자, 그 앞은 {older}") if full > 0 else older, head[at:], count=1)
    return head[:at] + new


def memo_view(memo: str, taper: dict | None) -> str:
    """저장된 인계 메모 → 새 세션에 붙일 모양. 순수 함수 — 저장분은 바꾸지 않는다. 바꿀 것이 없으면 받은 그대로 돌려준다."""
    at = memo.find(LOST_SESSION_OLDER_MARK)
    a = _split_memo_layer(memo if at < 0 else memo[:at])
    b = _split_memo_layer(memo[at + len(LOST_SESSION_OLDER_MARK):]) if at >= 0 else None
    h1, p1 = a["head"], a["pieces"]
    h2, p2 = (b["head"], list(b["pieces"])) if b else ("", [])
    # 4만 자 상한에서 잘린 층의 마지막 조각은 끊긴 메시지다 — 겹침 비교에도 줄이기에도 넣지 않고 그대로 둔다
    tail2 = [p2.pop()] if (b and b["cut"] and p2) else []
    dup = _overlap_run(p2, p1) if p1 and p2 else 0
    if dup:
        p2 = p2[:-dup]
    changed = dup > 0
    if taper:
        full = taper["full"]
        if a["verified"]:
            c1 = [(_cap_excerpt_piece(x, taper, a["max"]) if i < len(p1) - full else x) for i, x in enumerate(p1)]
            if c1 != p1:
                h1, p1, changed = _taper_title(h1, taper, full, a["max"]), c1, True
        if b and b["verified"]:
            keep2 = max(0, full - len(a["pieces"]))     # 새 발췌가 「최근 그대로」 몫을 다 못 채우면 옛 발췌 끝에서 채운다
            c2 = [(_cap_excerpt_piece(x, taper, b["max"]) if i < len(p2) - keep2 else x) for i, x in enumerate(p2)]
            if c2 != p2:
                h2, p2, changed = _taper_title(h2, taper, keep2, b["max"]), c2, True
    if not changed:
        return memo
    out = h1 + "".join(p1) + a["foot"]
    if b is not None:
        note = f"(여기 있던 {dup}건은 위 최근 대화와 같아 뺐습니다)" + ("\n" if tail2 else "") if dup else ""   # 뺀 자리에 한 줄
        out += LOST_SESSION_OLDER_MARK + h2 + "".join(p2) + note + "".join(tail2) + b["foot"]
    return out


def _build_session_context_prompt(project: str) -> str:
    """Build a session context prompt from saved summary."""
    from daemon import owner_turn
    summary = owner_turn.memo_for(project)   # 초대받은 사람 쪽 턴에는 주인 쪽 세션이 쓴 메모를 주지 않는다
    if summary is None:
        summary = _fetch_session_summary(project)
    if not summary or len(summary.strip()) < 20:
        return ""
    try:
        view = memo_view(summary, recent_taper())      # 붙일 때만 줄인다 — 저장분은 그대로(위 「인계 메모를 줄여서 붙이기」)
        # 상한을 몇 자만 넘긴 글뿐이면 [잘림] 표시 · 제목 줄이 벌어들인 것보다 길다(12-27 실측 32건 중 3건, +11 · +40 · +95자) — 그때는 저장분을 붙인다
        if view != summary and len(view) < len(summary):
            logger.info(f"[memo] {project} view {len(summary):,} → {len(view):,} chars")
            summary = view
    except Exception as e:  # noqa: BLE001 — 줄이다 틀어지면 저장된 그대로 붙인다(메모 없이 여는 것보다 긴 편이 낫다)
        logger.warning(f"[memo] could not shorten the memo for {project}, injecting as stored: {e}")
    # 요약은 기계가 만든 것이라 틀릴 수 있다. 새 세션이 그대로 믿고 작업해 유저가 확정한
    # 내용과 다른 결과물을 만든 사고가 있었다 (티켓 #29) → 원본과 대조하는 방법을 함께 준다.
    playbook_note = ""
    try:
        rel = str(retro_settings().get("path") or "docs/playbook.md")
        pb = os.path.join(get_project_dir(project), rel)
        if os.path.exists(pb):
            n = sum(1 for ln in open(pb, encoding="utf-8", errors="replace") if ln.startswith("## 회고 "))
            playbook_note = (f"\n\n## 플레이북\n이 담당의 회고 {n}건이 `{rel}` 에 쌓여 있습니다(최신이 위). "
                             "같은 종류의 일을 시작하기 전에 해당 절을 읽고, 세션이 끝날 때 배운 것을 거기에 더하세요.")
    except Exception:
        playbook_note = ""
    return (
        "# 이전 세션 컨텍스트\n"
        "아래는 이전 세션이 리셋되기 직전에 자동으로 만든 인계 메모입니다. 기계 요약이라 틀리거나 빠진 것이 있을 수 있습니다.\n"
        "- '최근 대화'는 메시지마다 앞부분만 남긴 발췌입니다. `[잘림: …]` 표시가 있는 메시지는 뒷부분이 없으니 추측해서 채우지 마세요.\n"
        "- 이전 세션의 결정·확정 사항(시나리오, 스펙, 수치 등)을 근거로 작업하기 전에 `docs/` 의 해당 파일이나 원본 기록과 대조하세요. "
        "원본에서 확인되지 않는 내용은 유저에게 확인받은 뒤 진행하세요.\n"
        "- 원본 기록 찾는 법: ① 메모 끝 '원본 기록'의 이전 세션 대화 파일(있으면) — 크므로 Read 말고 Grep 으로 키워드 검색 "
        f"② 대화 조회 API `GET $API_URL/api/bot/conversation?project={project}&limit=200` (`Authorization: Bearer <config.json 의 api_key>` 헤더 — X-Api-Key 는 거절됨) — 더 이전 대화는 응답의 "
        "`next_before` 값을 `&before=` 로 넘겨 계속 거슬러 올라갑니다.\n\n"
        f"{summary.strip()}{playbook_note}"
    )


def _fetch_session_summary(project: str) -> str | None:
    """Fetch session_summary via API."""
    api_key = config.get("api_key", "")
    if not api_key:
        return None
    import urllib.parse
    result = api_request(api_key, "GET", f"/api/bot/session-summary?project={urllib.parse.quote(project)}", timeout=5)
    if result:
        return result.get("summary")
    return None
