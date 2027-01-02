"""API proxy queries: user resolution, project settings, status checks.

All DB access goes through PeterVoice web API (/api/bot/*) — no direct Supabase.
"""

import os
import re
import json
import time

import daemon.globals as g
from daemon.globals import config, logger
from daemon.api import api_request


def resolve_user_id() -> int | None:
    """api_key로 user_id를 조회한다. 시작 시 1회 호출."""
    if g._cached_user_id is not None:
        return g._cached_user_id
    api_key = config.get("api_key", "")
    if not api_key:
        return None
    if g.DEVICE_NAME is None and config.get("device_name"):
        g.DEVICE_NAME = str(config["device_name"])
    result = api_request(api_key, "GET", "/api/bot/me", timeout=5)
    if result and "userId" in result:
        g._cached_user_id = result["userId"]
        # 기기 열쇠로 붙은 데몬이면 서버가 기기 이름을 돌려준다 (유저 열쇠에는 이 칸이 없다)
        if result.get("device"):
            g.DEVICE_NAME = str(result["device"])
        # 기존 고객 config에 username이 없으면 서버에서 받아 저장
        if result.get("username") and not config.get("username"):
            config["username"] = result["username"]
            try:
                g.CONFIG_PATH.write_text(
                    json.dumps(config, indent=2, ensure_ascii=False)
                )
                logger.info(f"Synced username to config: {result['username']}")
            except Exception as e:
                logger.warning(f"Failed to save username to config: {e}")
        return g._cached_user_id
    logger.warning("Failed to resolve user_id from api_key")
    return None


def _fetch_project_settings(project: str) -> dict:
    """projects 테이블에서 directory, chrome 등 설정 조회. 10초 캐시."""
    cached = g._project_settings_cache.get(project)
    if cached and time.time() - cached[0] < 10:
        return cached[1]
    api_key = config.get("api_key", "")
    if not api_key:
        return {}
    import urllib.parse
    result = api_request(api_key, "GET", f"/api/bot/project-settings?project={urllib.parse.quote(project)}", timeout=5)
    if result and isinstance(result, dict) and "error" not in result:
        g._project_settings_cache[project] = (time.time(), result)
        return result
    return {}


def _fetch_project_directory(project: str) -> str | None:
    """projects 테이블에서 directory 컬럼 조회."""
    settings = _fetch_project_settings(project)
    return settings.get("directory") or None


def _update_project_directory(project: str, directory: str):
    """DB에 프로젝트 디렉토리 경로 기록."""
    api_key = config.get("api_key", "")
    if not api_key:
        return
    try:
        api_request(api_key, "PATCH", "/api/bot/project-settings",
                    body={"project": project, "directory": directory}, timeout=5)
        logger.info(f"[project] Registered directory for {project}: {directory}")
    except Exception as e:
        logger.warning(f"[project] Failed to register directory for {project}: {e}")


def sync_null_directories():
    """directory가 null인 프로젝트를 찾아 자동 설정. heartbeat 주기로 호출."""
    from daemon.globals import DAEMON_DIR
    api_key = config.get("api_key", "")
    if not api_key:
        return
    if g.DEVICE_NAME:
        return  # 기기 데몬: 계정의 프로젝트 목록을 다루지 않는다 (폴더 경로는 프로젝트를 옮길 때 정해진다)
    try:
        result = api_request(api_key, "GET", "/api/projects", timeout=5)
        if not result or "projects" not in result:
            return
        for p in result["projects"]:
            if not p.get("directory"):
                auto_dir = str(DAEMON_DIR / "projects" / p["id"])
                os.makedirs(auto_dir, exist_ok=True)
                _update_project_directory(p["id"], auto_dir)
    except Exception as e:
        logger.warning(f"[project] sync_null_directories error: {e}")


def own_space_dir(directory: str | None, project: str) -> str:
    """직원 개인 공간: 서버에 적힌 폴더가 그 사람 폴더 밖이면 쓰지 않는다 — 폴더 주소는 본인이 화면에서 바꿀 수 있고, 이 프로세스는 막이 밖에서 폴더를 만든다."""
    from daemon.globals import DAEMON_DIR
    root = os.path.realpath(DAEMON_DIR / "projects")
    if directory and os.path.realpath(directory).startswith(root + "/"):
        return directory
    safe = os.path.join(root, re.sub(r"[^\w-]", "_", project))
    if directory:
        logger.warning(f"[member-space] {project}: folder outside this space ignored")
    return safe


def _ensure_pretooluse_hook(directory: str):
    """프로젝트 디렉토리에 graphify PreToolUse 훅이 없으면 설치."""
    if g.MEMBER_SPACE:
        return   # 회사의 지식 그래프를 가리키는 훅이다
    import json as _json
    claude_dir = os.path.join(directory, ".claude")
    settings_file = os.path.join(claude_dir, "settings.json")
    if os.path.islink(claude_dir) or os.path.islink(settings_file):
        return   # 그 폴더의 비서가 놓아둔 바로가기일 수 있다 — 다른 폴더의 파일을 고치지 않는다
    try:
        existing = {}
        if os.path.exists(settings_file):
            with open(settings_file, "r") as f:
                existing = _json.load(f)
        if existing.get("hooks", {}).get("PreToolUse"):
            return  # already has hook
        existing.setdefault("hooks", {})["PreToolUse"] = [{
            "matcher": "Glob|Grep",
            "hooks": [{
                "type": "command",
                "command": 'echo \'{"hookSpecificOutput":{"hookEventName":"PreToolUse","additionalContext":"graphify: 과거 작업/레퍼런스 검색이라면 Grep/Glob 전에 graphify query를 먼저 실행하세요. 글로벌 그래프: ~/.claude-daemon/global-graph/graph.json"}}\''
            }]
        }]
        os.makedirs(claude_dir, exist_ok=True)
        with open(settings_file, "w") as f:
            _json.dump(existing, f, indent=2, ensure_ascii=False)
    except Exception:
        pass  # non-critical


def resolve_real_project(project: str) -> str:
    """branch:{id} / kanban:{id} → 부모 프로젝트 ID. 그 외는 그대로.

    브랜치·칸반 세션은 부모 프로젝트의 작업 디렉토리를 공유한다. 해석에 실패하면
    (API 오류 등) 원래 문자열을 돌려줘 기존 동작으로 폴백한다.
    """
    try:
        if project.startswith("branch:"):
            from daemon.branches import fetch_branch
            data = fetch_branch(int(project.split(":")[1]))
            return data.get("project_id") or project if data else project
        if project.startswith("kanban:"):
            from daemon.kanban import _fetch_kanban_card
            card = _fetch_kanban_card(int(project.split(":")[1]))
            return card.get("project_id") or project if card else project
    except Exception as e:
        logger.warning(f"[project] resolve failed for {project}: {e}")
    return project


def use_branch_directory(project: str, branch_dir: str) -> str:
    """브랜치 전용 작업 폴더를 준비해 돌려준다 (호출부가 이미 브랜치를 조회했을 때 — 재조회 없이)."""
    if g.MEMBER_SPACE:
        branch_dir = own_space_dir(branch_dir, project)
    if not os.path.isdir(branch_dir):
        logger.warning(f"[project] {project} directory missing, creating: {branch_dir}")
    os.makedirs(branch_dir, exist_ok=True)
    _ensure_pretooluse_hook(branch_dir)
    return branch_dir


def get_project_dir(project: str) -> str:
    from daemon.globals import DAEMON_DIR
    # 0) branch:/kanban: 세션은 부모 프로젝트 디렉토리를 쓴다 (해석 실패 시 원래 값 유지 → 기존 동작 폴백)
    #    단, 자기 작업 폴더(branches.directory)가 있는 브랜치는 그 폴더를 쓴다 — 프로젝트를 브랜치로 넣으면
    #    (demote, 지원#84) `<부모 폴더>/branches/<옛 프로젝트 ID>` 에 자기 파일과 클로드 대화 기록이 있다.
    if project.startswith("branch:"):
        try:
            from daemon.branches import fetch_branch
            data = fetch_branch(int(project.split(":")[1])) or {}
        except Exception as e:
            logger.warning(f"[project] resolve failed for {project}: {e}")
            data = {}
        if data.get("directory"):
            return use_branch_directory(project, data["directory"])
        project = data.get("project_id") or project
    else:
        project = resolve_real_project(project)
    # 1) API에서 directory 조회
    directory = _fetch_project_directory(project)
    if g.MEMBER_SPACE:
        directory = own_space_dir(directory, project)
    if directory:
        os.makedirs(directory, exist_ok=True)
        _ensure_pretooluse_hook(directory)
        return directory
    # 2) config.json 폴백
    dirs = config.get("project_dirs", {})
    if project in dirs:
        return dirs[project]
    # 3) 자동 디렉토리 생성 + DB에 기록
    auto_dir = str(DAEMON_DIR / "projects" / project)
    os.makedirs(auto_dir, exist_ok=True)
    _update_project_directory(project, auto_dir)
    _ensure_pretooluse_hook(auto_dir)
    return auto_dir


def check_bot_response_exists(msg_id: int) -> bool:
    """특정 user 메시지에 대한 bot 응답이 존재하는지 확인."""
    api_key = config.get("api_key", "")
    if not api_key:
        return False
    result = api_request(api_key, "GET", f"/api/bot/check-response?msg_id={msg_id}", timeout=5)
    if result:
        return result.get("exists", False)
    return False


def fetch_prompt_from_supabase(project: str, user_id_override: int | None = None) -> str | None:
    """프로젝트 프롬프트 내용을 가져온다."""
    api_key = config.get("api_key", "")
    if not api_key:
        return None
    import urllib.parse
    params = f"project={urllib.parse.quote(project)}"
    if user_id_override == 0:
        params += "&system=1"
    result = api_request(api_key, "GET", f"/api/bot/prompt?{params}", timeout=5)
    if result:
        return result.get("content")
    return None


def check_force_restart(user_id: int) -> bool:
    """user_status에서 force_restart 플래그 확인."""
    api_key = config.get("api_key", "")
    if not api_key:
        return False
    result = api_request(api_key, "GET", "/api/bot/status", timeout=5)
    if result:
        g.hosts_members = result.get("member_spaces") is True
        return result.get("force_restart", False)
    return False


def clear_force_restart(user_id: int):
    """user_status.force_restart = false 로 초기화."""
    api_key = config.get("api_key", "")
    if not api_key:
        return
    api_request(api_key, "PATCH", "/api/bot/status", body={"force_restart": False}, timeout=5)


def get_relogin_status(user_id: int) -> dict:
    """user_status 의 relogin_state/relogin_url/relogin_code 조회 (설정 UI 폴링용)."""
    api_key = config.get("api_key", "")
    if not api_key:
        return {}
    result = api_request(api_key, "GET", "/api/bot/status", timeout=5)
    # 조회 실패(통신·서버 DB 오류)는 {} — 서버는 DB 를 못 읽으면 relogin 칸 없이 답한다. 호출자가 「모름」과 「취소됨(null)」을 가른다
    if not result or "relogin_state" not in result:
        return {}
    return {
        "relogin_state": result.get("relogin_state"),
        "relogin_url": result.get("relogin_url"),
        "relogin_code": result.get("relogin_code"),
    }


def patch_relogin(fields: dict) -> bool:
    """user_status 의 relogin 필드 갱신. relogin_code=None 이면 즉시 소거. 서버가 받았으면 True."""
    api_key = config.get("api_key", "")
    if not api_key:
        return False
    return api_request(api_key, "PATCH", "/api/bot/status", body=fields, timeout=5) is not None


def check_usage_refresh(user_id: int) -> bool:
    """user_status.usage_refresh 플래그 확인 (사용량 즉시 새로고침 요청)."""
    api_key = config.get("api_key", "")
    if not api_key:
        return False
    result = api_request(api_key, "GET", "/api/bot/status", timeout=5)
    if result:
        return result.get("usage_refresh", False)
    return False


def clear_usage_refresh():
    """user_status.usage_refresh = false 로 초기화."""
    api_key = config.get("api_key", "")
    if not api_key:
        return
    api_request(api_key, "PATCH", "/api/bot/status", body={"usage_refresh": False}, timeout=5)


def check_stop_requested(user_id: int) -> bool:
    """user_status에서 stop_requested 플래그 확인."""
    api_key = config.get("api_key", "")
    if not api_key:
        return False
    result = api_request(api_key, "GET", "/api/bot/status", timeout=5)
    if result:
        return result.get("stop_requested", False)
    return False


def get_stop_request(user_id: int, midturn_ids: list | None = None) -> dict:
    """stop 요청 상태 조회 — {"requested": bool, "project": str|None, "cancel_ids": list}.
    project 는 신형 웹이 보내는 대상 프로젝트. 구형 웹(불리언만)이면 None → 모든 턴이 매칭.
    midturn_ids = 실행 중인 턴에 넣었고 아직 안 읽힌 사람 메시지의 id — 그 가운데 유저가 삭제를 누른 것이 cancel_ids 로
    온다(2026-12-21 · daemon/live_turns.py). 같은 조회에 얹어 요청 수가 늘지 않는다. 옛 웹은 이 값을 주지 않는다(빈 목록)."""
    api_key = config.get("api_key", "")
    if not api_key:
        return {"requested": False, "project": None, "cancel_ids": []}
    ids = [i for i in (midturn_ids or []) if isinstance(i, int)][:50]
    path = "/api/bot/status" + ("?midturn=" + ",".join(str(i) for i in ids) if ids else "")
    result = api_request(api_key, "GET", path, timeout=5)
    if not result:
        return {"requested": False, "project": None, "cancel_ids": []}
    got = result.get("cancel_ids")
    return {
        "requested": bool(result.get("stop_requested", False)),
        "project": result.get("stop_project") or None,
        "cancel_ids": [i for i in got if i in ids] if isinstance(got, list) else [],
    }


def clear_stop_requested(user_id: int):
    """user_status.stop_requested = false 로 초기화."""
    api_key = config.get("api_key", "")
    if not api_key:
        return
    api_request(api_key, "PATCH", "/api/bot/status", body={"stop_requested": False, "stop_requested_at": None, "stop_project": None}, timeout=5)


_BODY_TAG_RE = re.compile(r"(?m)^(?=\[(?:유저|클로드)\] |## 그 전에 저장돼 있던 인계 메모|## 최근 대화 \d+건 \(발췌)")


def quote_body_tags(text: str) -> str:
    """메시지 본문 안에서 `[유저] ` · `[클로드] ` 로 시작하는 줄에 「│ 」 를 붙인다(첫 줄은 호출자가 표시를 붙이므로 그대로).
    발췌는 줄머리의 이 표시로 메시지를 가른다 — 본문에 같은 모양의 줄이 있으면(대화를 인용한 답 · 릴레이) 읽는 쪽이 별개의 메시지로 알고,
    앞뒤를 줄일 때 「이것은 예시」라는 설명이 떨어져 나가 인용이 유저의 지시처럼 읽힌다(2026-12-27 리뷰).
    인계 메모의 층 표지 줄 · 발췌 제목 줄과 같은 모양의 본문 줄도 민다 — 메모를 다루는 대화의 발췌가 엉뚱한 데서 층 · 발췌로 갈리지 않게."""
    head, sep, rest = text.partition("\n")
    return text if not sep else head + sep + _BODY_TAG_RE.sub("│ ", rest)


def _fetch_recent_conversation(project: str, limit: int = 10, max_chars: int = 500, none_on_error: bool = False) -> str | None:
    """Fetch recent messages for a project to provide context.

    메시지당 max_chars 자만 남긴다. 잘린 메시지는 몇 자 중 몇 자가 남았는지 표시해서,
    이 텍스트를 읽는 모델이 '...' 뒤를 추측으로 채우지 않게 한다 (티켓 #29, 2026-10-08:
    리셋 인계 요약이 500자에서 잘린 시나리오 표의 뒷부분을 지어내 '확정'으로 넘김).
    본문 속에서 `[유저] ` · `[클로드] ` 로 시작하는 줄은 「│ 」 뒤로 민다(quote_body_tags) — 줄머리의 이 표시는 메시지의 시작에만 온다.
    none_on_error=True 면 조회 실패(서버 무응답 · 응답에 messages 없음)는 None, 대화가 정말 없으면 "" —
    「못 읽었다」를 「남길 대화가 없다」로 보고 메모 없이 리셋하지 않게(2026-12-05). 기본은 둘 다 "".
    """
    api_key = config.get("api_key", "")
    if not api_key:
        return None if none_on_error else ""
    import urllib.parse
    result = api_request(api_key, "GET",
                         f"/api/bot/conversation?project={urllib.parse.quote(project)}&limit={limit}",
                         timeout=10)
    if not isinstance(result, dict) or "messages" not in result:
        return None if none_on_error else ""
    if not result.get("messages"):
        return ""
    from daemon.encryption import decrypt_message
    rows = result["messages"]
    rows.reverse()
    lines = []
    for r in rows:
        r = decrypt_message(r)
        role = "유저" if r.get("type") == "user" else "클로드"
        text = r.get("text", "").strip()
        if r.get("type") == "user" and r.get("from_username") and text and not text.startswith("["):
            text = f"({r['from_username']} 님) {text}"   # 계정 주인이 아닌 사람이 쓴 글
        if text and not text.startswith("🔧"):
            if len(text) > max_chars:
                text = text[:max_chars] + f" …[잘림: 원문 {len(text):,}자 중 앞 {max_chars:,}자만 표시]"
            lines.append(f"[{role}] {quote_body_tags(text)}")
    return "\n".join(lines)
