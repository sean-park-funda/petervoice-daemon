"""엔진 전환 인계 — 담당의 엔진(claude · codex · gemini)을 바꿔도, 되돌려도 직전 대화가 이어지게 한다 (2026-12-15 Sean 지시).

세션은 엔진마다 따로다(sessions.json · codex_sessions.json · gemini_sessions.json). 그래서 엔진을 바꾼 첫 턴은
 - 새 엔진에 세션이 없으면 서버에 남아 있던 낡은 인계 메모로(브랜치는 메모 없이) 열렸고,
 - 새 엔진에 옛 세션이 남아 있으면 그 세션을 그대로 이어받아, 다른 엔진이 일한 구간을 몰랐다(되돌린 클로드가 코덱스 기간을 모른다).

이 모듈은 「이 담당의 직전 턴을 어느 엔진이 돌렸나」를 engine_state.json 에 적어 두고, 엔진이 바뀐 첫 턴에 둘 중 하나를 한다.
 - resume : 새 엔진에 세션이 있고, 그 엔진이 떠나 있던 구간의 대화가 한도 안이면 — 세션을 이어받고 그 구간의 대화 발췌를 이번 메시지 앞에 붙인다.
 - fresh  : 세션이 없거나 구간이 한도를 넘으면 — 인계 메모를 새로 저장하고 새 세션으로 연다(주입은 각 러너의 새 세션 길이 한다).
            떠나는 엔진이 claude 이고 그 세션에 턴이 많으면 AI 요약(save_session_context · 회고 없음), 아니면 최근 대화 발췌(LLM 호출 0).
어느 쪽이든 떠나는 엔진의 세션은 지우지 않는다 — 되돌아오면 그 세션을 이어받고 떠나 있던 구간만 붙인다.

워커가 턴마다 prepare() → (엔진 실행) → commit() 순으로 부른다. commit 은 그 엔진이 이번 턴에 실제로 세션을 남기고 답까지 냈을 때만 적는다 —
좌석 없음 · 한도 쿨다운 · 키 없음 · 시간 초과 · 엔진 오류로 끝난 턴은 적지 않아 다음 턴이 인계를 다시 준비한다(붙이는 글이 두 번 들어가는 쪽이
한 번도 안 들어가는 쪽보다 낫다). fresh 길에서 비운 옛 세션도 그런 턴이면 되돌려 놓는다. 종료로 끊긴 턴은 abort() 로 되돌린다.

본 세션 키(`<루트>` · `branch:N`)만 다룬다. 팀 세션 · 칸반 카드 · 데모는 인계 메모의 주인이 아니다.
config `engine_handoff`: false 로 끄거나 {"enabled": true, "max_messages": 30, "summary_min_turns": 9, "fetch_limit": 150, "retry_reuse_sec": 1800}
"""

import json
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone

import daemon.globals as g
from daemon import sessions as _s
from daemon.api import api_request
from daemon.globals import DAEMON_DIR, config, logger, sessions_lock

ENGINES = ("claude", "codex", "gemini")
STATE_PATH = DAEMON_DIR / "engine_state.json"
QUIET_PREFIX = "할 일 없음"
BLOCK_OPEN = "[엔진 전환 안내 — 피터보이스 데몬이 넣은 글입니다(유저가 쓴 글이 아닙니다)]"
BLOCK_CLOSE = "[엔진 전환 안내 끝 — 아래가 이번 메시지입니다]"

_lock = threading.Lock()
_state: dict | None = None
# 담당 → {"prev", "engine", "at", "memo_kind", "memo_at"}: 전환을 준비했는데 그 턴이 적히지 못한 경우(좌석 없음 · 쿨다운 · 시간 초과)를
# 다음 시도가 잇는다 — 앞 엔진이 「떠난 때」는 첫 시도의 메시지 시각 그대로 두고(타임아웃 후속 메시지에는 시각이 없다),
# 조금 전에 저장한 인계 메모는 AI 요약을 또 부르지 않고 그대로 쓴다. 데몬 수명 동안만 기억한다.
_pending: dict = {}
# 턴이 끝나 세션 기록(last_used)이 적힌 뒤 그 턴의 답이 서버에 올라가기까지의 여유 — 이 안에 올라온 답은 그 세션이 낸 것으로 본다
_OWN_REPLY_SLACK_SEC = 180
# 새 엔진이 돌았지만 답 대신 이런 문구로 끝난 턴은 적지 않는다(코덱스 · 제미나이는 오류로 끝나도 세션 기록을 갱신한다)
_FAILED_PREFIXES = ("(Codex 오류", "(Codex 실행", "(Codex 응답 시간 초과", "(Codex 세션 오류",
                    "(Gemini 오류", "(Gemini 실행", "(Gemini 응답 시간 초과", "(Gemini 세션 오류")


def settings() -> dict:
    d = {"enabled": True, "max_messages": 30, "summary_min_turns": 9, "fetch_limit": 150, "retry_reuse_sec": 1800}
    raw = config.get("engine_handoff")
    if isinstance(raw, dict):
        d.update({k: v for k, v in raw.items() if v is not None})
    elif isinstance(raw, bool):
        d["enabled"] = raw
    return d


# ─── 시각 ─────────────────────────────────────────────────────

_FRAC_RE = re.compile(r"\.(\d+)")
_TZ_SHORT_RE = re.compile(r"([+-]\d{2})$")


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    if "T" not in s and " " in s:
        s = s.replace(" ", "T", 1)
    # 소수 자릿수가 3 · 6 이 아니면 파이썬 3.10 의 fromisoformat 이 못 읽는다(서버는 끝자리 0 을 떼고 준다). 시간대 `+00` 꼴도 같다.
    s = _FRAC_RE.sub(lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
    s = _TZ_SHORT_RE.sub(r"\1:00", s)
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def server_epoch(value) -> float | None:
    """서버 created_at → epoch. 시간대가 없으면 UTC 로 본다(박스 DB 시각은 UTC)."""
    dt = _parse_iso(value)
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def local_epoch(value) -> float | None:
    """세션 기록의 last_used(datetime.now().isoformat() — 시간대 없는 이 기기 시각) → epoch."""
    dt = _parse_iso(value)
    return dt.timestamp() if dt else None


def msg_epoch(msg: dict) -> float | None:
    """이 턴을 연 메시지가 서버에 만들어진 시각(묶음 턴이면 첫 메시지)."""
    return server_epoch((msg or {}).get("created_at"))


# ─── 엔진별 세션 ───────────────────────────────────────────────

def session_info(project: str, engine: str) -> dict:
    if engine == "claude":
        with sessions_lock:
            s = dict(g.sessions.get(_s.session_key(project)) or {})
    elif engine == "codex":
        s = _s.get_codex_session(project)
    elif engine == "gemini":
        s = _s.get_gemini_session(project)
    else:
        s = {}
    return {"session_id": s.get("session_id"), "last_used": local_epoch(s.get("last_used")),
            "message_count": int(s.get("message_count") or 0), "seat_dir": s.get("seat_dir")}


def infer_engine(project: str, engine: str | None = None, msg_at: float | None = None) -> str | None:
    """기록이 아직 없는 담당의 「직전 엔진」 — 세션이 남아 있는 엔진 중 가장 나중에 쓴 것. 세션이 하나도 없으면 None.
    engine(지금 돌릴 엔진)을 주면 한 가지를 더 가린다: 지금 엔진에는 세션이 없고 다른 엔진의 세션만 남은 경우 — 방금 엔진을 바꾼 것일 수도,
    지금 엔진의 세션이 막 리셋됐고 남은 것은 옛 시험의 흔적일 수도 있다(이 맥에 그런 옛 코덱스 세션이 22개). 그 세션이 이 담당의
    마지막 답을 낸 것이 맞을 때만 직전 엔진으로 본다 — 마지막 답이 그 세션이 마지막으로 돈 때보다 한참 뒤면 다른 엔진이 낸 답이다."""
    have = {}
    for e in ENGINES:
        info = session_info(project, e)
        if info["session_id"] and info["last_used"] is not None:
            have[e] = info["last_used"]
    if not have:
        return None
    latest = max(have, key=lambda e: have[e])
    if engine is None or engine in have:
        return latest
    rows = _fetch_rows(project, 8)
    if rows is None:
        return None   # 가릴 수 없으면 전환으로 보지 않는다(전과 같은 동작)
    last_bot = None
    for r in rows:
        t = server_epoch(r.get("created_at"))
        text = (r.get("text") or "").strip()
        if t is None or r.get("type") == "user" or not text or text.startswith("🔧") or (msg_at is not None and t >= msg_at):
            continue
        last_bot = t if last_bot is None else max(last_bot, t)
    if last_bot is None or last_bot > have[latest] + _OWN_REPLY_SLACK_SEC:
        return None
    return latest


def _take_engine_session(project: str, engine: str, reason: str) -> dict:
    """이 엔진의 세션 기록을 비우고, 비우기 전 기록을 돌려준다(그 턴이 못 돌면 _restore_engine_session 으로 되돌린다)."""
    if engine == "claude":
        with sessions_lock:
            record = dict(g.sessions.get(_s.session_key(project)) or {})
        _s.reset_session(project, reason=reason)
    elif engine == "codex":
        record = _s.get_codex_session(project)
        _s.reset_codex_session(project, reason=reason)
    elif engine == "gemini":
        record = _s.get_gemini_session(project)
        _s.reset_gemini_session(project, reason=reason)
    else:
        record = {}
    return record


def _restore_engine_session(project: str, engine: str, record: dict) -> bool:
    """비워 둔 세션 기록을 되돌린다 — 그 사이 이 엔진이 새 세션을 남겼으면 건드리지 않는다."""
    if not record or not record.get("session_id") or session_info(project, engine)["session_id"]:
        return False
    if engine == "claude":
        with sessions_lock:
            g.sessions[_s.session_key(project)] = dict(record)
        _s.save_sessions()
    elif engine == "codex":
        _s.put_codex_session(project, record)
    elif engine == "gemini":
        _s.put_gemini_session(project, record)
    else:
        return False
    logger.info(f"[engine-handoff] {project}: {engine} session {str(record.get('session_id'))[:8]} put back (the turn did not run)")
    return True


# ─── 기록 파일 ────────────────────────────────────────────────

def _load() -> dict:
    """_lock 을 쥐고 부른다."""
    global _state
    if _state is None:
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
            _state = data if isinstance(data, dict) else {}
        except Exception as e:
            logger.warning(f"[engine-handoff] could not read {STATE_PATH}: {e} — starting empty")
            _state = {}
    return _state


def _save() -> None:
    """_lock 을 쥐고 부른다."""
    try:
        tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
        tmp.write_text(json.dumps(_state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, STATE_PATH)
    except Exception as e:
        logger.warning(f"[engine-handoff] could not write {STATE_PATH}: {e}")


# ─── 떠나 있던 구간의 대화 ─────────────────────────────────────

def _fetch_rows(project: str, limit: int) -> list | None:
    """최근 대화 limit 건을 오래된 것부터. 못 읽으면 None."""
    api_key = config.get("api_key", "")
    if not api_key:
        return None
    result = api_request(api_key, "GET",
                         f"/api/bot/conversation?project={urllib.parse.quote(project)}&limit={int(limit)}", timeout=10)
    if not isinstance(result, dict) or "messages" not in result:
        return None
    from daemon.encryption import decrypt_message
    rows = [decrypt_message(dict(r)) for r in (result.get("messages") or [])]
    rows.reverse()
    return rows


def select_gap(rows: list, since: float, until: float | None, fetch_limit: int, drop_leading_bot: bool = False) -> dict:
    """since ≤ 만든 시각 < until 인 대화를 고른다 — 순수 함수. rows 는 오래된 것부터.
    돌려주는 값: rows(고른 것) · complete(구간의 처음까지 다 받아 왔나) · quiet(뺀 「할 일 없음」 하트비트 수).
    drop_leading_bot: since 가 「이 엔진이 마지막으로 돈 때」(세션 last_used)일 때 — 그 턴의 답은 그 뒤에 서버에 올라가므로 맨 앞의 답은 자기 것이다."""
    complete = len(rows) < fetch_limit
    picked = []
    for r in rows:
        t = server_epoch(r.get("created_at"))
        if t is None:
            continue
        if t < since:
            complete = True
            continue
        if until is not None and t >= until:
            continue
        text = (r.get("text") or "").strip()
        if not text or text.startswith("🔧"):
            continue
        picked.append({"type": "user" if r.get("type") == "user" else "bot", "text": text})
    if drop_leading_bot:
        while picked and picked[0]["type"] == "bot":
            picked.pop(0)
    kept, quiet = [], 0
    for r in picked:
        # 「할 일 없음」으로 끝난 하트비트 회차만 질문째 뺀다 — 사람 · 릴레이에게 한 답은 같은 말로 시작해도 남긴다
        if (r["type"] == "bot" and r["text"].split("\n", 1)[0].strip().startswith(QUIET_PREFIX)
                and kept and kept[-1]["type"] == "user" and kept[-1]["text"].startswith("[heartbeat]")):
            kept.pop()
            quiet += 1
            continue
        kept.append(r)
    return {"rows": kept, "complete": complete, "quiet": quiet}


def _lookup_note(project: str) -> str:
    return (f"`GET $API_URL/api/bot/conversation?project={project}&limit=200` "
            "(`Authorization: Bearer <config.json 의 api_key>` 헤더 — 더 이전은 응답의 `next_before` 를 `&before=` 로)")


def format_gap_block(prev: str, engine: str, project: str, rows: list, quiet: int, max_chars: int,
                     since: float, partial: bool = False) -> str:
    """돌아온 엔진의 세션에 붙이는 「떠나 있던 구간」 안내 — 순수 함수. 이번 유저 메시지 앞에 그대로 붙는다."""
    lines = []
    for r in rows:
        text = r["text"].replace(BLOCK_CLOSE, "(안내 끝 표시)")   # 대화 속 글이 안내를 닫고 이번 메시지인 척하지 못하게
        if len(text) > max_chars:
            text = text[:max_chars] + f" …[잘림: 원문 {len(text):,}자 중 앞 {max_chars:,}자만 표시]"
        lines.append(f"[{'유저' if r['type'] == 'user' else '다른 엔진의 답변'}] {text}")
    when = datetime.fromtimestamp(since).strftime("%m/%d %H:%M")
    head = (
        f"{BLOCK_OPEN}\n"
        f"이 담당은 {when} 무렵부터 다른 엔진({prev})으로 일하다가 방금 이 엔진({engine})으로 돌아왔습니다. "
        "그 사이의 대화는 이 세션에 없어서, 같은 담당의 대화 기록에서 옮겨 붙입니다.\n"
        f"아래 {len(rows)}건은 그 사이에 이 담당이 유저와 실제로 나눈 대화입니다(메시지당 앞 {max_chars:,}자까지 · 잘린 메시지는 [잘림] 표시"
        + (f" · 「할 일 없음」으로 끝난 하트비트 {quiet}건은 뺐습니다" if quiet else "") + "). "
        "이 세션이 직접 나눈 대화처럼 이어받으세요 — 유저가 그 사이의 일을 물으면 이 기록을 근거로 답합니다.\n"
        + ("- 그 사이 대화가 더 있지만 가장 최근 것만 실었습니다. 그 앞은 아래 대화 조회 API 로 거슬러 올라가 확인하세요.\n" if partial else "")
        + "- `[다른 엔진의 답변]` 은 그때 이 담당 자리에서 다른 엔진이 한 답입니다. 그 엔진이 한 도구 작업(파일 수정 · 명령 실행)의 세부는 여기에 없습니다.\n"
        "- 잘린 메시지의 뒷부분을 추측해 채우지 마세요. 그 사이에 바뀐 파일 · 결정에 기대어 일하기 전에 `docs/` 의 해당 문서나 "
        f"대화 조회 API 로 확인하세요: {_lookup_note(project)}"
    )
    return f"{head}\n\n" + "\n".join(lines) + f"\n\n{BLOCK_CLOSE}\n\n"


def format_gap_unreadable(prev: str, engine: str, project: str) -> str:
    return (
        f"{BLOCK_OPEN}\n"
        f"이 담당은 다른 엔진({prev})으로 일하다가 방금 이 엔진({engine})으로 돌아왔습니다. 이 세션에는 그 사이의 대화가 없고, "
        "지금은 그 대화를 불러오지 못했습니다. 답하기 전에 대화 조회 API 로 최근 대화를 확인하세요: "
        f"{_lookup_note(project)}\n\n{BLOCK_CLOSE}\n\n"
    )


# ─── 새 세션으로 여는 쪽의 인계 메모 ───────────────────────────

def _save_fresh_memo(project: str, prev: str, engine: str, cfg: dict, notify=None) -> str:
    """돌려주는 값: summary(AI 요약) · saved(발췌) · reused(…)(조금 전에 저장한 것을 그대로) · empty · failed · skip."""
    now = time.time()
    pend = _pending.get(project) or {}
    if pend.get("memo_kind") and now - pend.get("memo_at", 0) < float(cfg["retry_reuse_sec"]):
        return f"reused({pend['memo_kind']})"
    kind = ""
    info = session_info(project, "claude") if prev == "claude" else {}
    if info.get("session_id") and info.get("message_count", 0) >= int(cfg["summary_min_turns"]):
        # 턴이 많은 클로드 세션은 최근 대화 발췌 밖에 결정 · 진행 상태가 있다 — 그 세션에게 요약을 시킨다(리셋 요약과 같은 길 · 회고 없음).
        if notify:
            try:
                notify(f"(엔진을 {prev} 에서 {engine} (으)로 바꾼 첫 턴입니다 — 앞 대화를 요약해 넘기는 중입니다)")
            except Exception:
                pass
        out: dict = {}
        try:
            if _s.save_session_context(project, retro=False, out=out, switch_to=(prev, engine)) and out.get("kind") == "summary":
                kind = "summary"
        except Exception as e:
            logger.error(f"[engine-handoff] summary call failed for {project}: {e!r}")
    if not kind:
        transcript = ""
        if info.get("session_id"):
            try:
                transcript = _s._session_transcript_path(info["session_id"], info.get("seat_dir") or None)
            except Exception:
                transcript = ""
        try:
            kind = _s.save_engine_switch_memo(project, prev, engine, transcript)
        except Exception as e:
            logger.error(f"[engine-handoff] excerpt memo failed for {project}: {e!r}")
            kind = "failed"
    if kind in ("summary", "saved") and project in _pending:
        _pending[project].update(memo_kind=kind, memo_at=now)
    return kind


# ─── 워커가 부르는 두 함수 ─────────────────────────────────────

def prepare(project: str, engine: str, msg_at: float | None = None, notify=None) -> dict:
    """엔진을 돌리기 직전에 부른다. 돌려주는 plan 의 block 이 있으면 이번 프롬프트 앞에 붙이고, 턴이 끝나면 commit(plan, 시작 시각).
    mode: none(전환 아님 · 대상 아님) · resume(세션 이어받기 + 구간 안내) · fresh(새 세션 + 인계 메모)."""
    plan = {"project": project, "engine": engine, "mode": "none", "block": "", "state": None, "prev": None}
    cfg = settings()
    if not cfg["enabled"] or engine not in ENGINES or not _s.main_session_project(_s.session_key(project)):
        return plan
    with _lock:
        st = dict(_load().get(project) or {})
    prev = st.get("engine") if st.get("engine") in ENGINES else infer_engine(project, engine, msg_at)
    away = {k: float(v) for k, v in (st.get("away") or {}).items() if k in ENGINES and isinstance(v, (int, float))}
    if not prev or prev == engine:
        _pending.pop(project, None)   # 적히지 못한 전환 시도가 남아 있었다면(엔진을 도로 돌려놓음) 버린다 — 다음 전환이 옛 시각을 잇지 않게
        away.pop(engine, None)
        plan["state"] = {"engine": engine, "away": away}
        return plan

    # 엔진이 바뀐 첫 턴. 떠나는 엔진은 이 메시지부터 모른다.
    at = msg_at or time.time()
    pend = _pending.get(project)
    if not (pend and pend.get("prev") == prev and pend.get("engine") == engine):
        pend = _pending[project] = {"prev": prev, "engine": engine, "at": at}
    # 같은 전환의 다시 시도(앞 시도가 좌석 없음 · 시간 초과로 적히지 못했다)면 떠난 때는 첫 시도의 메시지 시각이다
    pend["at"] = min(pend["at"], at)
    away.setdefault(prev, pend["at"])
    since = away.get(engine)   # 이 엔진이 떠나 있기 시작한 때 — 기록이 없으면(이 장치 전의 세션) 세션의 last_used 로 대신한다
    plan["prev"] = prev
    plan["state"] = {"engine": engine, "away": {k: v for k, v in away.items() if k != engine}}
    info = session_info(project, engine)
    sid = info["session_id"]
    max_chars = int(config.get("session_recent_max_chars", 3000))
    mode, block, why, gap, marker = "fresh", "", "no session", None, None
    if sid:
        marker = since if since is not None else info["last_used"]
        if marker is None:
            why = "session without last_used"
        else:
            rows = _fetch_rows(project, int(cfg["fetch_limit"]))
            if rows is None:
                mode, why, block = "resume", "conversation unreadable", format_gap_unreadable(prev, engine, project)
            else:
                gap = select_gap(rows, marker, at, int(cfg["fetch_limit"]), drop_leading_bot=since is None)
                if gap["complete"] and len(gap["rows"]) <= int(cfg["max_messages"]):
                    mode, why = "resume", f"gap {len(gap['rows'])} msgs"
                    if gap["rows"]:
                        block = format_gap_block(prev, engine, project, gap["rows"], gap["quiet"], max_chars, marker)
                else:
                    why = f"gap over limit ({len(gap['rows'])}{'' if gap['complete'] else '+'} msgs)"

    if mode == "fresh":
        memo = _save_fresh_memo(project, prev, engine, cfg, notify)
        if sid and memo == "failed" and gap is not None:
            # 메모를 못 남겼는데 세션까지 지우면 빈손으로 열린다 — 세션은 이어받고 구간의 최근 것만 붙인다
            mode, why = "resume", f"{why}, memo failed"
            tail = gap["rows"][-int(cfg["max_messages"]):]
            block = format_gap_block(prev, engine, project, tail, gap["quiet"], max_chars, marker, partial=True)
        else:
            if sid:
                # 옛 세션을 비우고 새 세션으로 연다. 비우기 전 기록은 들고 있다가 이 턴이 못 돌면 되돌린다(commit · abort).
                plan["stash"] = _take_engine_session(project, engine, f"engine switch {prev} → {engine}, {why}")
            plan["mode"] = "fresh"
            logger.info(f"[engine-handoff] {project}: {prev} → {engine}, new session ({why}), memo {memo}")
            return plan

    plan["mode"], plan["block"] = mode, block
    logger.info(f"[engine-handoff] {project}: {prev} → {engine}, resuming session {str(sid)[:8]} "
                f"({why}, gap memo {len(block)} chars)")
    return plan


def turn_failed(response, timed_out: bool = False) -> bool:
    """이 턴이 답 없이 끝났나 — 시간 초과이거나 엔진 오류 문구로 끝났으면 True (워커가 commit 에 넘긴다)."""
    return bool(timed_out) or (isinstance(response, str) and response.startswith(_FAILED_PREFIXES))


def abort(plan: dict | None) -> None:
    """이 턴이 끝까지 돌지 못했다(종료로 끊김 등) — fresh 길에서 비워 둔 옛 세션이 있으면 되돌린다."""
    stash = (plan or {}).get("stash")
    if stash:
        _restore_engine_session(plan["project"], plan["engine"], stash)
        plan["stash"] = None


def commit(plan: dict | None, turn_started: float, ok: bool = True) -> bool:
    """턴이 끝난 뒤 부른다 — 이 엔진이 이번 턴에 세션을 남기고 답까지 냈을 때만(ok) 「지금 엔진」으로 적는다.
    적지 못한 턴이면 비워 둔 옛 세션을 되돌리고 False — 다음 턴이 인계를 다시 준비한다."""
    st = (plan or {}).get("state")
    if not st:
        return False
    project, engine = plan["project"], plan["engine"]
    info = session_info(project, engine)
    if not ok or not info["session_id"] or info["last_used"] is None or info["last_used"] < turn_started - 2:
        if plan.get("mode") != "none":
            logger.info(f"[engine-handoff] {project}: {engine} turn did not complete — handoff stays pending")
        abort(plan)
        return False
    _pending.pop(project, None)
    with _lock:
        state = _load()
        cur = state.get(project) or {}
        if cur.get("engine") == engine and (cur.get("away") or {}) == st["away"]:
            return True   # 바뀐 것이 없다 — 파일을 다시 쓰지 않는다
        state[project] = {"engine": engine, "away": st["away"], "at": datetime.now().isoformat(timespec="seconds")}
        _save()
    return True
