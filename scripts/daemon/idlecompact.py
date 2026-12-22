"""쉬다 돌아온 큰 세션은 메모로 새로 시작하기 (데몬판 idle compaction) — 2026-12-05 evolution 이관(성장 적용 2단).

왜:
  1시간 넘게 쉬고 이어 간 턴은 프롬프트 캐시가 식어 대화 전체를 다시 쓴다(Sean 맥 7일 표본 905번 · 한 번에 중앙값 11.8만 토큰).
  Claude Code 는 2.1.299 부터 쉼 54분쯤 따뜻한 캐시로 요약해 두는데, 메시지마다 프로세스를 띄우는 `claude -p` 에는 그 자리가 없다.
  데몬의 리셋 요약(save_session_context = `--resume` 으로 회고 + 인계 요약)은 쉼 60분 안이면 캐시를 읽는다
  (2026-12-05 전사 98건: 쉼 50~60분 읽기 비중 0.95 · 60분을 넘으면 0.04 — peter-voice scripts/summary-call-cache-check.py).
  그래서 쉼이 idle_min~max_idle_min 분이고 문맥이 min_context_tokens 이상인 세션을 **따뜻할 때** 요약 → 리셋해 두고,
  다음 메시지는 새 세션 + 인계 메모로 받는다.

아무것도 하지 않는 경우(= 지금 동작 그대로):
  - 설정이 꺼져 있거나 projects 에 없는 담당
  - 턴이 돌고 있는 담당(프로젝트 잠금을 못 잡음) · 디스크 대기열에 메시지가 남은 담당(복구 대기) —
    2시간 스윕(autoreset)이 턴과 겹쳐 리셋이 무효가 되던 일을 되풀이하지 않는다
  - 마지막 턴이 돈 계정 자리(세션 기록 seat_dir)가 지금 자리와 다르거나 기록이 없는 세션 — 캐시는 계정별이라 자리가 바뀌면 따뜻하지 않다
    (12/05 실측: 쉼 5~50분인데도 29% 가 전부 다시 썼다 — 자리 전환 직후)
  - 쉼이 max_idle_min 을 넘긴 세션 — 이미 식었다. 식은 뒤 요약하면 전부 다시 쓰고 얻는 것이 없다
  - 계정이 한도 쿨다운 중인 담당 — 요약 호출이 한도 문구만 받고 끝난다
  - 요약이 두 번 연속 「식은 채」 돈 담당(모델 · 시스템 프롬프트가 본 턴과 달라 캐시 접두어가 안 맞는 경우로 추정) — 데몬이 다시 뜰 때까지 건너뛴다
  - 요약이 실패했거나 「최근 대화 원본」 폴백만 저장된 세션 — 리셋하지 않고, 같은 쉼 구간에서 다시 시도하지도 않는다

요약이 도는 동안 그 담당에 메시지가 오면 프로젝트 잠금에서 기다렸다가(요약 길이만큼) 새 세션으로 시작한다.

config.json `session_idle_compact` — 파일 mtime 을 보고 다시 읽는다(재시작 없이 다음 주기부터 적용):
  {"enabled": false, "projects": ["evolution", "coo"], "include_branches": false,
   "idle_min": 50, "max_idle_min": 58, "min_context_tokens": 150000, "tick_sec": 120, "max_per_tick": 3, "retro": true,
   "retro_branches": false}
  projects: 담당 키(루트 프로젝트 id 또는 "branch:N") · "*" 는 전부. include_branches 가 참이면 projects 에 든 루트의 브랜치도 포함.
  retro: 요약 앞에 회고(docs/playbook.md)를 붙일지 — 기본은 다른 리셋과 같게 켬(전역 session_retro 가 꺼져 있으면 여기서도 안 돈다).
  retro_branches: 브랜치의 쉼 요약에도 회고를 붙일지 — 기본 끔(2026-12-23 evolution 이관). 자기 폴더가 없는 브랜치의 회고는 부모 루트의
    docs/playbook.md 에 쌓이고 요약 1번 ≈ 회고 절 1개라, 하트비트 브랜치를 켜면 루트 담당의 기록을 밀어낸다. retro 가 꺼져 있으면 이 칸도 안 돈다.
    (2시간 스윕 · /reset 의 브랜치 회고는 그대로다 — 이 칸은 쉼 요약만 본다.)
기록: 데몬 로그 `[idle-compact]` 줄 + ~/.claude-daemon/idle-compact.jsonl (한 건 한 줄 — 쉼 · 문맥 · 걸린 시간 · 캐시 읽기/쓰기).
되돌리기: enabled=false.
"""

import json
import threading
import time
from datetime import datetime
from pathlib import Path

import daemon.globals as g
from daemon.globals import (
    DAEMON_DIR, config, sessions_lock, shutdown_event, logger,
    project_locks, project_locks_lock,
)
from daemon.autoreset import session_context_tokens
from daemon.limits import resolve_account_name, seat_config_dir, account_cooldown_notice
from daemon.queue import load_queue
from daemon.sessions import save_session_context, reset_session, main_session_project

DEFAULTS = {"enabled": False, "projects": [], "include_branches": False, "idle_min": 50, "max_idle_min": 58,
            "min_context_tokens": 150000, "tick_sec": 120, "max_per_tick": 3, "retro": True, "retro_branches": False}
LOG_PATH = Path(DAEMON_DIR) / "idle-compact.jsonl"

_cfg_state: dict = {"mtime": None, "raw": None, "loaded": False}
# 세션 키 → (session_id, last_used): 이 쉼 구간에서 이미 한 번 다룬 세션(시도했거나 자리가 달라 건너뜀). 턴이 돌면 last_used 가 바뀌어 풀린다.
_handled: dict = {}
# 담당 → 요약이 연속으로 식은 채 돈 횟수. COLD_STRIKES 에 이르면 그 담당은 건너뛴다(식은 요약은 문맥 전체를 다시 쓰고 얻는 것이 없다).
_cold: dict = {}
COLD_STRIKES = 2


def _num(v, default, lo, hi):
    try:
        return min(max(type(default)(v), lo), hi)
    except (TypeError, ValueError, OverflowError):
        return default


def normalize(raw) -> dict:
    """설정 칸을 기본값 · 한계 안으로. 모양이 틀리면 꺼진 것으로 본다."""
    st = dict(DEFAULTS)
    if not isinstance(raw, dict):
        return st
    st["enabled"] = raw.get("enabled") is True
    pr = raw.get("projects")
    st["projects"] = [str(p).strip() for p in pr if str(p).strip()] if isinstance(pr, list) else []
    st["include_branches"] = raw.get("include_branches") is True
    st["retro"] = raw.get("retro") is not False
    st["retro_branches"] = raw.get("retro_branches") is True
    st["idle_min"] = _num(raw.get("idle_min", 50), 50, 5, 57)
    # 위 끝은 59분까지만 — 요약 호출이 60분(캐시 수명) 전에 시작돼야 한다
    st["max_idle_min"] = _num(raw.get("max_idle_min", 58), 58, st["idle_min"] + 1, 59)
    st["min_context_tokens"] = _num(raw.get("min_context_tokens", 150000), 150000, 0, 10**7)
    st["tick_sec"] = _num(raw.get("tick_sec", 120), 120, 30, 600)
    st["max_per_tick"] = _num(raw.get("max_per_tick", 3), 3, 1, 10)
    return st


def live_settings() -> dict:
    """config.json 의 session_idle_compact — 파일이 바뀌면 다시 읽는다. 못 읽으면(쓰는 도중의 반쪽 JSON) 직전 값을 쓴다."""
    path = Path(DAEMON_DIR) / "config.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return normalize(_cfg_state["raw"] if _cfg_state["loaded"] else config.get("session_idle_compact"))
    if mtime != _cfg_state["mtime"]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8")).get("session_idle_compact")
            before = normalize(_cfg_state["raw"]) if _cfg_state["loaded"] else None
            _cfg_state.update(mtime=mtime, raw=raw, loaded=True)
            after = normalize(raw)
            if before is not None and before != after:
                logger.info(f"[idle-compact] settings changed: enabled={after['enabled']} projects={after['projects']} "
                            f"idle {after['idle_min']}~{after['max_idle_min']}m min_ctx {after['min_context_tokens'] // 1000}k")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[idle-compact] config.json read failed — keeping previous settings: {e!r}")
    return normalize(_cfg_state["raw"] if _cfg_state["loaded"] else config.get("session_idle_compact"))


def project_of(key: str) -> str | None:
    """세션 키 → 담당 키. 본 세션(`<루트>:default` · `branch:N:default`)만 다룬다 — 팀원 · 칸반 · 데모 · 세션 매니저 키는 None."""
    return main_session_project(key)


def idle_minutes(sess: dict, now: float) -> float | None:
    try:
        return (now - datetime.fromisoformat(sess["last_used"]).timestamp()) / 60
    except Exception:
        return None


def in_window(idle: float | None, st: dict) -> bool:
    return idle is not None and st["idle_min"] <= idle < st["max_idle_min"]


def seat_matches(sess: dict, current_dir: str | None) -> bool:
    """마지막 턴이 돈 자리와 지금 자리가 같은가. 기록이 없으면(이 기능 전에 돈 턴) 모른다 → 같지 않다고 본다."""
    if "seat_dir" not in sess:
        return False
    return (sess.get("seat_dir") or "") == (current_dir or "")


def branch_root(project: str) -> str | None:
    try:
        from daemon.branches import fetch_branch
        return (fetch_branch(int(project.split(":")[1])) or {}).get("project_id") or None
    except Exception:
        return None


def allowed(project: str, st: dict) -> bool:
    pr = st["projects"]
    if "*" in pr or project in pr:
        return True
    if st["include_branches"] and project.startswith("branch:"):
        root = branch_root(project)
        return bool(root) and root in pr
    return False


def retro_for(project: str, st: dict) -> bool:
    """이 담당의 쉼 요약에 회고를 붙일지. 브랜치는 retro_branches 를 켠 경우에만 — 기본은 요약만 한다(위 설정 설명)."""
    if project.startswith("branch:"):
        return bool(st.get("retro") and st.get("retro_branches"))
    return bool(st.get("retro"))


def pick(items: list, now: float, st: dict) -> list:
    """쉼 구간에 든 본 세션 — 캐시 수명에 가까운(오래 쉰) 것부터. items: [(세션 키, 세션 기록)]"""
    out = []
    for key, sess in items:
        project = project_of(key)
        if not project or not sess.get("session_id"):
            continue
        idle = idle_minutes(sess, now)
        if not in_window(idle, st):
            continue
        if _handled.get(key) == (sess.get("session_id"), sess.get("last_used")):
            continue
        out.append({"key": key, "project": project, "sid": sess["session_id"], "last_used": sess.get("last_used"), "idle": idle, "sess": sess})
    out.sort(key=lambda c: c["idle"], reverse=True)
    return out


def _project_lock(project: str) -> threading.Lock:
    with project_locks_lock:   # 워커의 _get_project_lock 과 같은 사전 · 같은 잠금
        if project not in project_locks:
            project_locks[project] = threading.Lock()
        return project_locks[project]


def _has_pending(project: str) -> bool:
    try:
        return any((m.get("project") or "general") == project for m in load_queue())
    except Exception:
        return True   # 모르면 건드리지 않는다


def _record(row: dict):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def compact_one(c: dict, st: dict) -> str:
    """한 세션을 요약 → 리셋. 돌려주는 값: reset · kept(요약 실패/폴백/저장 실패) ·
    건너뛴 사유(not-allowed · cold · seat · cooldown · small · busy · moved · late · pending)."""
    project, key, sid = c["project"], c["key"], c["sid"]
    if not allowed(project, st):
        return "not-allowed"
    if _cold.get(project, 0) >= COLD_STRIKES:
        return "cold"
    # 느린 판정(API · 파일 읽기)은 잠금 밖에서 — 건너뛸 담당의 메시지를 그동안 막지 않는다
    account = resolve_account_name(project)
    cur_dir = seat_config_dir(account)
    if not seat_matches(c["sess"], cur_dir):
        _handled[key] = (sid, c["last_used"])
        logger.info(f"[idle-compact] skip {project}: account seat changed since the last turn (or unknown) — cache is not warm")
        return "seat"
    try:
        if account_cooldown_notice(account, cur_dir) is not None:
            return "cooldown"
    except Exception:  # noqa: BLE001
        return "cooldown"   # 모르면 건드리지 않는다
    ctx = session_context_tokens(sid)
    if ctx < st["min_context_tokens"]:
        return "small"

    lock = _project_lock(project)
    if not lock.acquire(blocking=False):
        return "busy"   # 턴이 돌고 있다 — 끝나면 last_used 가 바뀌어 쉼을 처음부터 다시 센다
    try:
        with sessions_lock:
            cur = dict(g.sessions.get(key) or {})
        if cur.get("session_id") != sid or cur.get("last_used") != c["last_used"]:
            return "moved"
        idle = idle_minutes(cur, time.time())
        if not in_window(idle, st):
            return "late"
        if _has_pending(project):
            return "pending"

        _handled[key] = (sid, c["last_used"])   # 실패해도 같은 쉼 구간에서는 다시 하지 않는다
        logger.info(f"[idle-compact] start: {project} idle {idle:.0f}m context {ctx // 1000}k — summarizing on the warm cache")
        t0 = time.time()
        out: dict = {}
        with g.turns_inflight_lock:   # CLI 교체(업데이터)가 요약 도중에 끼어들지 않게 턴으로 센다
            g.turns_inflight += 1
        try:
            # 위에서 자리를 판정한 그 계정 라벨로 돌린다 — 안쪽에서 다시 해석하다 어긋나면 다른 계정으로 식은 요약을 하게 된다
            saved = save_session_context(project, retro=retro_for(project, st), out=out, account_name=account)
        except Exception as e:  # noqa: BLE001
            saved = False
            logger.error(f"[idle-compact] save_session_context failed for {project}: {e!r}")
        finally:
            with g.turns_inflight_lock:
                g.turns_inflight = max(0, g.turns_inflight - 1)
        secs = int(time.time() - t0)
        u = out.get("usage") or {}
        read, write = int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0)
        measured = bool(u)
        warm = write < ctx * 0.5   # 식어 있었으면 첫 호출이 문맥 전체를 다시 쓴다
        if measured:
            _cold[project] = 0 if warm else _cold.get(project, 0) + 1
            if _cold[project] >= COLD_STRIKES:
                logger.warning(f"[idle-compact] {project}: summary ran cold {COLD_STRIKES}x in a row (cache prefix does not match the main turn?) "
                               f"— skipping this project until the daemon restarts")
        row = {"ts": datetime.now().isoformat(timespec="seconds"), "project": project, "idle_min": round(idle, 1), "context": ctx,
               "secs": secs, "kind": out.get("kind"), "cache_read": read, "cache_write": write, "warm": warm if measured else None,
               # CLI result 의 total_cost_usd 는 `--resume` 으로 이어받은 **세션의 누적값**이다(요약 호출 한 번의 값이 아니다 —
               # 12/05 실측: 30초 요약인데 peter-voice 6.5 · coo 29.0, 전사 전체 토큰 합과 비례). 요약 호출의 크기는 cache_read/write 로 본다.
               "turns": out.get("turns"), "session_cost_usd": out.get("cost")}
        if saved and out.get("kind") == "summary":
            with sessions_lock:
                same = (g.sessions.get(key) or {}).get("session_id") == sid
            if not same:   # 잠금을 쥐고 있어 일어나지 않아야 하지만, 바뀐 세션을 지우는 일만은 없게
                logger.warning(f"[idle-compact] {project}: session changed during the summary — not resetting")
                _record({**row, "result": "kept"})
                return "kept"
            reset_session(project, reason=f"idle-compact (idle {idle:.0f}m, context {ctx // 1000}k)", key_override=key)
            _handled.pop(key, None)
            logger.info(f"[idle-compact] done: {project} — reset; summary {secs}s cache read {read // 1000}k write {write // 1000}k"
                        + ("" if warm else " (COLD — cache was not warm)"))
            _record({**row, "result": "reset"})
            return "reset"
        logger.warning(f"[idle-compact] kept: {project} — no summary ({out.get('kind') or 'failed'}, {secs}s); session left as is")
        _record({**row, "result": "kept"})
        return "kept"
    finally:
        lock.release()


def tick(now: float | None = None) -> dict:
    st = live_settings()
    stats = {"enabled": st["enabled"], "seen": 0, "reset": 0, "kept": 0, "skipped": {}}
    if not st["enabled"] or not st["projects"]:
        _handled.clear()
        return stats
    with sessions_lock:
        items = [(k, dict(v)) for k, v in g.sessions.items() if isinstance(v, dict)]
    # 끝난 쉼 구간의 표시는 지운다(세션이 사라졌거나 턴이 돌았다)
    live = {k: (v.get("session_id"), v.get("last_used")) for k, v in items}
    for k in [k for k, v in _handled.items() if live.get(k) != v]:
        _handled.pop(k, None)
    calls = 0
    for c in pick(items, now if now is not None else time.time(), st):
        if shutdown_event.is_set() or calls >= st["max_per_tick"]:
            break
        stats["seen"] += 1
        res = compact_one(c, st)
        if res in ("reset", "kept"):
            calls += 1
            stats[res] += 1
        else:
            stats["skipped"][res] = stats["skipped"].get(res, 0) + 1
    return stats


class SessionIdleCompactThread(threading.Thread):
    """쉼 구간에 든 큰 세션을 따뜻한 캐시로 요약해 두는 경량 스레드. 설정이 꺼져 있으면 주기마다 config.json 의 mtime 만 본다."""

    def __init__(self, initial_delay_sec: int = 120):
        super().__init__(daemon=True, name="session-idle-compact")
        self.initial_delay = max(int(initial_delay_sec), 0)

    def run(self):
        try:
            st = live_settings()
        except Exception:  # noqa: BLE001
            st = dict(DEFAULTS)
        logger.info(f"[idle-compact] Thread started (enabled={st['enabled']}, projects={st['projects']}, "
                    f"idle {st['idle_min']}~{st['max_idle_min']}m, min context {st['min_context_tokens'] // 1000}k)")
        if shutdown_event.wait(self.initial_delay):
            return
        while not shutdown_event.is_set():
            try:
                tick()
            except Exception as e:  # noqa: BLE001
                logger.error(f"[idle-compact] tick error: {e!r}")
            try:
                wait = live_settings()["tick_sec"]
            except Exception:  # noqa: BLE001
                wait = DEFAULTS["tick_sec"]
            if shutdown_event.wait(wait):
                break
        logger.info("[idle-compact] Thread stopped")
