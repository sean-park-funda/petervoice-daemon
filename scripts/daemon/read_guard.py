"""개인정보 폴더의 읽기 막이 (2026-12-28 Sean 결정 3 — 「기업용 전환」 2턴째).

회사 맥에서는 어느 방의 비서든 같은 맥 계정으로 돌아서 모든 파일을 읽는다. 씬리스트 방에 초대된 직원이 「정산서 폴더를
읽어 줘」 라고 하면 막는 것은 프롬프트뿐이었다. 직원이 들어오는 방의 비서를 macOS 의 sandbox-exec 로 감싸 정해 둔 폴더를
열지 못하게 한다(파일 도구 · 셸 · 파이썬 · 그 방이 띄운 브라우저까지).

설정 파일 하나로 켠다. 파일이 없으면 아무것도 하지 않는다(지금과 같은 실행).
    ~/.claude-daemon/read_guard.json
    { "private": ["/…/branches/정산서", …],   막을 폴더
      "open_rooms": ["branch:1712"],          다 봐야 하는 방(총괄) — 직원이 있어도 막지 않는다
      "rooms": ["branch:1717"],               직원이 없어도 막을 방(선택) — 초대 전에 시험할 때도 여기에 적는다
      "wide": true,                           넓게 막기(선택) — 막을 폴더를 적지 않아도 된다. 아래 설명
      "allow": { "*": ["/…/공통기준서.md"],   넓게 막을 때 모든 방이 여는 폴더 · 파일
                 "branch:1713": ["/…/workbench-data/BA-1"] } }   그 방과 아래 방 · 카드만 여는 폴더 · 파일
켜기 전에 `python3 scripts/read_guard_check.py` 로 방마다 무엇이 열리고 막히는지 실제로 열어 보고 확인한다.
직원이 한 번이라도 글을 쓴 방은 저절로 막이에 들어가 계속 남는다(read_guard_rooms.json) — 직원이 「매시간 읽어서 올려 줘」 를
걸어 두면 그 하트비트에는 직원 표시가 없기 때문이다. 그 방 아래의 방과 카드도 같이 들어간다(직원이 비서에게 만들게 할 수 있다).

막는 것: 폴더와 그 폴더에서 일한 비서의 대화 기록(~/.claude/projects/<폴더>). 자기 폴더가 막을 폴더 안이면 그 폴더는 연다.
방이 도는 폴더와 자료가 있는 폴더가 다르면(BA엔터 — 2026-12-28 #708 지적) `allow` 표로 연다. 표를 쓰는 회사의 방은 표에 적힌 것과
자기 폴더만 열린다. 자기 폴더가 없어 여러 방이 같이 쓰는 폴더(프로젝트 폴더)에서 도는 방은 그 폴더의 이름 목록만 보인다.
「넓게 막기」(wide): 개인정보가 어디에 몇 벌 있는지 다 알 수 없는 회사용. 홈의 보이는 폴더 전부(Library 제외) · 휴지통 · 데몬 폴더 ·
외장 디스크 · 공용 폴더 · 남의 대화 기록과 임시 폴더를 닫고, `allow` 표와 자기 폴더만 연다. 나중에 새로 생긴 폴더도 저절로 닫힌다.
폴더 이름을 바꾸거나 옮겨 규칙을 비켜 가는 것, 막이 밖에서 도는 다음 턴의 설정(CLI 훅 · 셸 시작 파일 · 데몬 코드)을 고치는 것도 막는다.
막지 못하는 것: 서버에 저장된 다른 방의 대화(주인 API 키로 읽힌다), 작정하고 막이 밖의 프로그램이나 막지 않은 방의 비서에게 시키는 것
(launchctl · 릴레이), 키체인. 그래서 이것은 「부탁하면 읽어 주는」 길을 닫는 장치지 기술로 뚫으려는 사람을 막는 장치가 아니다.
설정이 있는데 막이를 세울 수 없거나 막을 폴더가 사라졌으면 그 턴을 돌리지 않는다(열린 채로 돌지 않는다).
"""
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_lock = threading.Lock()
_verified: set[str] = set()   # 실제로 막히는 것을 확인한 규칙(글 그대로) — 규칙이 바뀌면 다시 확인한다
_uppers: dict[str, tuple[float, list[str]]] = {}   # 방 → (확인한 때, 윗방들)
UPPERS_TTL = 600


class ReadGuardError(RuntimeError):
    """막이를 세울 수 없어 턴을 돌리지 않는다."""


def _dir() -> Path:
    from daemon.globals import DAEMON_DIR
    return Path(DAEMON_DIR)


def _conf_path() -> Path:
    return _dir() / "read_guard.json"


def _rules_dir() -> Path:
    return _dir() / "read_guard"


def _rooms_path() -> Path:
    return _dir() / "read_guard_rooms.json"


def load() -> dict | None:
    """설정. 파일이 없으면 None(꺼짐). 있는데 못 읽으면 예외 — 조용히 열린 채로 돌지 않는다."""
    path = _conf_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        wide = data.get("wide") is True
        private = data.get("private", []) if wide else data["private"]
        if not isinstance(private, list) or not all(isinstance(p, str) and p.strip() for p in private):
            raise ValueError("private 는 폴더 목록이어야 합니다")
        allow = data.get("allow") or {}
        if not isinstance(allow, dict):
            raise ValueError("allow 는 방 → 폴더 목록이어야 합니다")
        if (allow or "private_logs" in data) and not wide:
            raise ValueError('allow 는 "wide": true 와 같이 씁니다. private_logs 는 없어졌습니다')
        for row in allow.values():
            if not isinstance(row, list) or not all(isinstance(p, str) and os.path.isabs(os.path.expanduser(p)) for p in row):
                raise ValueError("allow 에는 전체 경로만 적습니다")
    except Exception as e:
        raise ReadGuardError(f"읽기 막이 설정을 읽지 못했습니다 ({path.name}: {e})") from e
    return {
        "private": private,
        "open_rooms": {str(r) for r in data.get("open_rooms") or []},
        "rooms": {str(r) for r in data.get("rooms") or []},
        "allow": allow,
        "wide": wide,
    }


def _member_rooms() -> set[str]:
    path = _rooms_path()
    if not path.exists():
        return set()
    try:
        return {str(r) for r in json.loads(path.read_text(encoding="utf-8"))}
    except Exception as e:
        raise ReadGuardError(f"읽기 막이 방 목록을 읽지 못했습니다 ({path.name}: {e})") from e


def note_member(project: str) -> bool:
    """직원이 이 방에 글을 썼다 — 앞으로 이 방의 모든 턴에 막이를 세운다. 이번에 새로 들어갔으면 True."""
    conf = load()
    if conf is None or project in conf["open_rooms"]:
        return False
    with _lock:
        rooms = _member_rooms()
        if project in rooms:
            return False
        rooms.add(project)
        path = _rooms_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(rooms), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    return True


NOTE = """## 이 방에서 열리지 않는 자료
이 방은 개인정보 보호를 위해 다른 방의 자료 폴더가 닫혀 있다. 파일을 열 때 `Operation not permitted` · `EPERM` 이 나면 고장이 아니라 닫힌 자료다.
- 맥의 권한 설정을 켜 달라고 하지 말고, 다른 길(복사 · 다른 프로그램 · 다른 방의 비서에게 부탁)로 열려고 하지 않는다. 「이 방에서는 열 수 없는 자료입니다. 필요하면 회사 관리자에게 말해 주세요」 라고 답한다.
- 폴더 전체를 찾다가 이 오류가 섞이면 열린 자리의 결과만으로 답하고, 닫힌 자리는 보지 못했다고 말한다."""


def with_note(prompt: str, project: str) -> str:
    """막이가 있는 방의 지침 끝에 「열리지 않는 자료」 설명을 붙인다. 막이가 없는 방은 받은 그대로."""
    try:
        return f"{prompt}\n\n{NOTE}" if guarded(project) else prompt
    except ReadGuardError:
        return prompt   # 설정이 깨졌으면 wrap 이 턴을 세운다


def _files_path() -> Path:
    return _dir() / "read_guard_files.json"


def note_files(project: str, paths: list, cwd: str, by_member: bool = False) -> None:
    """이 방에 올라온 첨부 — 닫힌 폴더(프로젝트의 docs/uploaded 등)에 있어도 이 방에서는 열린다. 방마다 최근 300개."""
    if not paths or load() is None:
        return
    # 첨부의 경로는 메시지에 적혀 오는 글자라 아무 파일이나 가리킬 수 있다 — 데몬이 내려받은 것과, 관리자가 이 방이 도는 폴더에 올린 것만
    # 받는다(직원이 올린 것은 자기 방 폴더에 놓여 이미 열려 있거나 데몬이 내려받는다)
    spots = [_real(str(_dir() / "downloads")), *([] if by_member else [_real(cwd) + "/docs/uploaded"])]
    fresh = [r for r in (_real(str(p)) for p in paths) if any(_inside(r, s) for s in spots)]
    if not fresh:
        return
    with _lock:
        table = _room_files()
        row = [p for p in table.get(project, []) if p not in fresh] + fresh
        table[project] = row[-300:]
        tmp = _files_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(table, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _files_path())


def _room_files() -> dict:
    try:
        data = json.loads(_files_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}   # 없거나 깨졌으면 첨부가 안 열릴 뿐이다(닫힌 쪽)


def _lookup_uppers(project: str) -> list[str] | None:
    """이 방의 윗방들. 카드는 놓인 브랜치와 그 윗방(브랜치 보드가 아니면 프로젝트), 브랜치는 부모 브랜치들. 조회 실패는 None."""
    kind, _, num = project.partition(":")
    if kind not in ("branch", "kanban") or not num.isdigit():
        return []
    from daemon.branches import fetch_branch, fetch_branch_ancestors
    found = []
    if kind == "kanban":
        from daemon.kanban import _fetch_kanban_card
        card = _fetch_kanban_card(int(num))
        if not card:
            return None
        num = card.get("scope_branch_id")
        if not num:
            return [str(card["project_id"])] if card.get("project_id") else []
        found.append(f"branch:{num}")
    branch = fetch_branch(int(num))
    if not branch:
        return found or None
    return found + [f"branch:{a['id']}" for a in fetch_branch_ancestors(branch) if a.get("id")]


def _upper_rooms(project: str) -> list[str]:
    now = time.time()
    at, known = _uppers.get(project, (0.0, []))
    if now - at < UPPERS_TTL:
        return known
    fresh = None
    for wait in ((0,) if project in _uppers else (0, 1, 3)):
        time.sleep(wait)
        try:
            fresh = _lookup_uppers(project)
        except Exception:  # noqa: BLE001 — 서버가 잠깐 안 되면 전에 알던 윗방으로 본다
            fresh = None
        if fresh is not None:
            break
    if fresh is None and project not in _uppers:
        raise ReadGuardError("서버가 답하지 않아 이 방이 막을 방의 아래인지 알 수 없습니다. 잠시 뒤 다시 보내 주세요")
    if fresh is None:
        _uppers[project] = (now - UPPERS_TTL + 30, known)   # 30초 뒤 다시 본다
        return known
    _uppers[project] = (now, fresh)
    return fresh


def guarded(project: str) -> bool:
    conf = load()
    if conf is None or project in conf["open_rooms"]:
        return False
    closed = conf["rooms"] | _member_rooms()
    return bool(closed) and (project in closed or any(u in closed for u in _upper_rooms(project)))


def _real(path: str) -> str:
    """디스크에 적힌 그대로의 경로. 바로가기 · 대소문자 · 한글 자모 분리(NFD)로 적힌 이름도 같은 폴더면 같은 글자가 된다."""
    real = os.path.realpath(os.path.expanduser(path)).rstrip("/") or "/"
    if sys.platform == "darwin":
        try:
            import fcntl
            fd = os.open(real, os.O_RDONLY)
            try:
                raw = fcntl.fcntl(fd, 50, b"\0" * 1024)   # F_GETPATH
            finally:
                os.close(fd)
            real = raw.split(b"\0", 1)[0].decode("utf-8") or real
        except OSError:
            pass   # 아직 없는 폴더 — 적힌 이름 그대로 막는다
    return real


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + "/")


def _q(s: str) -> str:
    if "\n" in s or "\x00" in s:
        raise ReadGuardError("막을 폴더 이름에 줄바꿈이 있습니다")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _transcript_roots(config_dir: str | None) -> list[str]:
    """비서의 대화 기록이 쌓이는 곳 — 기본 자리와 계정 자리들(대개 기본 자리로 가는 바로가기라 하나로 모인다)."""
    home = Path.home()
    found = [home / ".claude" / "projects", *home.glob(".claude-*/projects"), *home.glob(".claude-*/*/projects")]
    if config_dir:
        found.append(Path(config_dir).expanduser() / "projects")
    return sorted({_real(str(p)) for p in found if p.is_dir()} - {_real(str(_dir() / "projects"))})   # 데몬의 projects 는 작업 폴더다


def _slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def allowed(conf: dict, project: str) -> tuple[list[str], bool]:
    """(이 방이 열 수 있다고 적힌 폴더 · 파일, 표를 쓰는 회사인가). 윗방의 줄을 물려받는다. 표를 쓰면 줄이 없는 방은 공통(*)만 열린다."""
    table = conf["allow"]
    rows = [table[r] for r in [project, *_upper_rooms(project)] if r in table] if table else []
    return [p for row in [table.get("*", []), *rows] for p in row if not _linked(p)], conf["wide"]


def _linked(path: str) -> bool:
    """표에 적힌 경로의 어딘가가 바로가기인가(/tmp 같은 맥 자체의 것은 빼고). 그 방의 비서가 심어 둔 것일 수 있어 따라가지 않는다."""
    full = os.path.normpath(os.path.expanduser(path))
    return any(os.path.islink(p) for p in _self_and_uppers(full) if p not in ("/tmp", "/var", "/etc"))


def _wide(here: str, env_path: str) -> tuple[list[str], list[str]]:
    """넓게 막기: (닫는 규칙, 읽기만 다시 열 곳). 막을 자리를 하나씩 적지 않는다 — 빠뜨린 자리와 나중에 생긴 자리가 열리기 때문이다."""
    home, base = _real(str(Path.home())), _real(str(_dir()))
    # 홈의 보이는 것 전부. 뒤에 `[^/]*` 를 붙이면 점으로 시작하는 폴더까지 닫힌다(macOS 26 실측) — 앞글자만 본다
    shut = [f"  (regex #{_q('^' + _rx(home) + '/[^.]')})",
            *[f"  (subpath {_q(p)})" for p in (f"{home}/.Trash", base, "/Volumes", "/Users/Shared")]]
    code = _real(str(Path(__file__).resolve().parents[2]))
    keep = [f"{home}/Library", *[f"{base}/{n}" for n in ("config.json", "scripts", "skills", "tools", "workflows", "bin")]]
    # 도구 폴더 — 자료를 품고 있는 자리면(데몬을 데몬 폴더에 받았거나 PATH 에 작업 폴더가 있으면) 열지 않는다
    keep += [p for p in [code, *(_real(p) for p in env_path.split(":") if p.startswith("/"))]
             if _inside(p, home) and not any(_inside(x, p) for x in (base, here, home))]
    # 윗폴더의 지침 · 도구 설정은 CLI 가 어느 방에서나 읽는 것이다
    for up in _self_and_uppers(here):
        if up != home and _inside(up, home):
            keep += [f"{up}/{n}" for n in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".mcp.json", ".claude")]
    return shut, sorted(set(keep) - {home})


# Library 는 열어 두되(키체인 · 도구 캐시) 파일 사본이 쌓이는 곳은 닫는다 — 클라우드 드라이브 · 메일 · 메신저 · 앱별 보관함
LIBRARY_SHUT = ("Mobile Documents", "CloudStorage", "Containers", "Group Containers", "Mail", "Messages", "Photos", "Safari", "Calendars", "Contacts",
                "Autosave Information", "Application Support/AddressBook", "Application Support/MobileSync", "Caches/claude-cli-nodejs")


def _rx(path: str) -> str:
    return re.sub(r"([^A-Za-z0-9/_ -])", lambda m: m[1] if ord(m[1]) > 127 else "[" + m[1] + "]", path)


def _plan(private: list[str], cwd: str, allow: list[str], listed: bool) -> tuple[list[str], list[str], list[str], bool]:
    """(닫을 폴더, 다시 열 것, 대화 기록을 닫을 폴더, 여러 방이 같이 쓰는 폴더에서 도는가)."""
    here = _real(cwd)
    folders = sorted(set(map(_real, private)))
    if "/" in folders:
        raise ReadGuardError("막을 폴더에 / 가 들어 있습니다")
    if not listed:
        folders = [f for f in folders if not _inside(here, f)]   # 자기 폴더를 품은 막을 폴더는 그 방의 자기 자료다
        return folders, [], folders, False
    opened = {_real(a) for a in allow}
    # 방 폴더(…/branches/<번호>-…)가 아닌데 막을 폴더 · 표에 적힌 자료 · 다른 방들의 폴더를 품고 있으면 여러 방이 같이 쓰는 폴더다
    # — 통째로 열면 막이가 없는 것과 같다
    shared = not re.search(r"/branches/\d", here) and (
        _inside(_real(str(Path.home())), here) or _inside(_real(str(_dir())), here) or os.path.isdir(here + "/branches") or any(f != here and _inside(f, here) for f in [*folders, *opened]))
    closed = [f for f in folders if not any(_inside(f, a) for a in opened)]
    return closed, sorted(opened | (set() if shared else {here})), folders, shared


def profile(private: list[str], cwd: str, config_dir: str | None = None, allow: list[str] = (), listed: bool = False,
            wide: bool = False, env_path: str = "", needs: list[str] = (), engine: str = "claude",
            sid: str = "", table: list[str] = ()) -> str:
    """막이 규칙. 뒤에 온 규칙이 이긴다 — 닫고, 표에 적힌 것을 다시 열고, 고치면 안 되는 것을 잠근다."""
    here = _real(cwd)
    closed, opened, log_folders, shared = _plan(private, cwd, list(allow), listed)
    out = ["(version 1)", "(allow default)"]
    shut, keep = _wide(here, env_path) if wide else ([], [])
    if shut:
        out += ["(deny file-read* file-write*", *shut, ")"]
    # 더 깊은 경로의 규칙이 이긴다 — 연 폴더 안의 막을 폴더는 막히고, 막은 폴더 안의 연 폴더는 열린다
    layers = [(p, "(allow file-read*") for p in keep] + [(f"{_real(str(Path.home()))}/Library/{n}", "(deny file-read* file-write*") for n in LIBRARY_SHUT if wide] + \
             [(p, "(deny file-read* file-write*") for p in closed] + \
             [(p, "(allow file-read* file-write*") for p in opened]
    for p, verb in sorted(layers, key=lambda x: (x[0].count("/"), x[1].startswith("(allow file-read* file"), x[0])):
        out.append(f"{verb} (subpath {_q(p)}))")
    shut_at = [*closed, *([_real(str(Path.home())), _real(str(_dir())), "/Volumes", "/Users/Shared"] if wide else [])]
    needs = sorted({_real(p) for p in needs})   # 이번 실행이 읽어야 하는 파일(프롬프트 파일 · 이 방에 올라온 첨부)
    if needs:
        out += ["(allow file-read*", *[f"  (literal {_q(p)})" for p in needs], ")"]
    reopened = [a for a in [*opened, *keep, *needs, *([here] if shared else [])] if any(_inside(a, f) for f in shut_at)]
    if reopened:
        # SQLite 는 DB 옆에 임시 파일을 만든다
        beside = [f"  (literal {_q(a + end)})" for a in opened if not os.path.isdir(a) for end in ("-wal", "-shm", "-journal")]
        if beside:
            out += ["(allow file-read* file-write*", *beside, ")"]
        # 거기까지 가는 길의 폴더는 「있다」만 보인다(목록은 닫힌 채) — 도구들이 실제 경로를 확인할 때 필요하다
        steps = {up for a in reopened for up in _self_and_uppers(a)[1:] if any(_inside(up, f) for f in shut_at)}
        if steps:
            out += ["(allow file-read-metadata", *[f"  (literal {_q(p)})" for p in sorted(steps)], ")"]
        if shared:
            out += [f"(allow file-read* (literal {_q(here)}))"]   # 같이 쓰는 폴더는 이름 목록만
    # 비서의 대화 기록 — 폴더 이름은 CLI 가 영숫자 밖 글자를 - 로 바꾼 것이다
    roots = _transcript_roots(config_dir)
    logs = []
    for root in roots:
        if wide:
            logs.append(f"  (subpath {_q(root)})")
            continue
        for f in log_folders:
            log = f"{root}/{_slug(f)}"
            logs += [f"  (subpath {_q(log)})", f"  (prefix {_q(log + '-')})"]
    if logs:
        # 자기 대화 기록이 위 앞글자 규칙에 걸리면(막을 폴더와 이름이 이어지는 폴더) 다시 연다
        own = [root + "/" + _slug(here) for root in roots]
        out += ["(deny file-read* file-write*", *logs, ")", *_own_only(own, shared and listed, sid)]
    if wide:
        out += _wide_traces(here, config_dir, engine, shared, sid)
    # 막이의 설정과, 막이 밖에서 도는 다음 턴이 읽어 실행하는 파일은 그 방의 비서가 고칠 수 없다
    files, dirs = _locked(here, config_dir, shared)
    out += ["(deny file-write*", *[f"  (literal {_q(p)})" for p in files], *[f"  (subpath {_q(p)})" for p in dirs], ")"]
    # 규칙은 경로로 적혀 있어서, 막은 폴더나 그 윗폴더의 이름을 바꾸면 새 이름으로 열린다 — 그 폴더들은 옮기거나 지울 수 없다
    # (안에 파일을 만들고 고치는 것은 그대로 된다)
    # 표에 적힌 자리(다른 방의 줄까지)도 같다 — 지우고 바로가기를 놓으면 다음 턴이 그 바로가기가 가리키는 곳을 연다
    marks = sorted({_real(p) for p in table} | set(opened) - {here})
    fixed = sorted({up for p in [here, *map(_real, private), *marks, *roots, *files, *dirs] for up in _self_and_uppers(p)})
    out += ["(deny file-write-unlink", *[f"  (literal {_q(p)})" for p in fixed], ")"]
    if marks:
        out += ["(deny file-write-create (require-all (vnode-type SYMLINK) (require-any", *[f"  (literal {_q(p)})" for p in marks], ")))"]
    return "\n".join(out) + "\n"


def _own_only(folders: list[str], shared: bool, sid: str) -> list[str]:
    """폴더마다 하나씩인 기록 자리를 다시 연다. 여러 방이 한 폴더에서 돌면 기록도 섞여 있어서 이 방의 세션 것만 연다."""
    if not folders:
        return []
    if not shared:
        return ["(allow file-read* file-write*", *[f"  (subpath {_q(f)})" for f in folders], ")"]
    out = ["(allow file-read-metadata file-write-create", *[f"  (literal {_q(f)})" for f in folders], ")"]
    if sid:
        out += ["(allow file-read* file-write*", *[f"  (subpath {_q(f'{f}/{n}')})" for f in folders for n in (sid, sid + ".jsonl")], ")"]
    return out


BY_SESSION = ("file-history", "image-cache", "session-env", "tasks", "todos", "debug", "uploads", "paste-cache", "plans", "backups")


def _wide_traces(here: str, config_dir: str | None, engine: str, shared: bool, sid: str) -> list[str]:
    """넓게 막기: 대화 기록 폴더 밖에 남는 다른 방의 흔적 — 파일 사본 · 붙여 넣은 글 · 임시 폴더 · 다른 엔진의 대화."""
    home = Path.home()
    seats = {_real(str(s)) for s in _seats(config_dir)}
    # 세션 번호가 붙는 자리는 이 방의 세션 것만. 번호를 감추는 것으로는 부족하다 — 도는 턴의 번호는 프로세스 인자로 보인다
    out = ["(deny file-read* file-write*", *[f"  (subpath {_q(f'{s}/{n}')})" for s in sorted(seats) for n in BY_SESSION], ")",
           "(allow file-read-metadata file-write-create", *[f"  (literal {_q(f'{s}/{n}')})" for s in sorted(seats) for n in BY_SESSION], ")",
           "(deny file-read-data", *[f"  (subpath {_q(f'{s}/{n}')})" for s in sorted(seats) for n in ("sessions", "history.jsonl")],
           # 임시 폴더는 여러 방이 같이 쓴다 — 이름 목록만 닫는다(자기가 만든 파일은 이름을 알아 그대로 쓴다)
           *[f"  (literal {_q(p)})" for p in sorted({"/private/tmp", _real(tempfile.gettempdir())})], ")"]
    if sid:
        out += ["(allow file-read* file-write*", *[f"  (prefix {_q(f'{s}/{n}/{sid}')})" for s in sorted(seats) for n in BY_SESSION], ")"]
    tmp = f"/private/tmp/claude-{os.getuid()}"
    out += [f"(deny file-read* file-write* (subpath {_q(tmp)}))",
            f"(allow file-read* file-write-create (literal {_q(tmp)}))",   # CLI 가 켜질 때 이 폴더를 직접 연다 — 이름 목록만
            *_own_only([f"{tmp}/{_slug(here)}"], shared, sid),
            '(deny mach-lookup (global-name "com.apple.metadata.mds"))']   # 스팟라이트 — 닫힌 파일의 이름과 글을 검색으로 알아낼 수 있다
    # 다른 엔진의 대화(기록 · DB 가 그 폴더 여기저기에 있다)와 대화 색인 플러그인
    others = [p for name in ("codex", "gemini") if name != engine for p in home.glob(f".{name}*")]
    others += [home / ".context-mode", *[s / "context-mode" for s in map(Path, sorted(seats))]]
    others = sorted({_real(str(p)) for p in others if p.exists()})
    if others:
        out += ["(deny file-read* file-write*", *[f"  (subpath {_q(p)})" for p in others], ")"]
    return out


def _self_and_uppers(path: str) -> list[str]:
    return [path, *[str(p) for p in Path(path).parents if str(p) != "/"]]


def _locked(here: str, config_dir: str | None, shared: bool = False) -> tuple[list[str], list[str]]:
    """그 방의 비서가 쓸 수 없는 (파일들, 폴더들)."""
    home, base = Path.home(), _dir()
    files = [_conf_path(), _rooms_path(), _files_path(), *[base / n for n in ("config.json", "sessions.json", "codex_sessions.json", "gemini_sessions.json")],
             *[home / n for n in (".zshenv", ".zprofile", ".zshrc", ".zlogin", ".bash_profile", ".bashrc", ".profile")]]
    dirs = [base / "read_guard"]
    for seat in _seats(config_dir):
        files += [seat / "settings.json", seat / "settings.local.json"]
        dirs.append(seat / "hooks")
    # 윗폴더의 훅 · 도구 설정은 다른 방의 턴이 막이 밖에서 실행한다
    for up in [*([Path(here)] if shared else []), *Path(here).parents]:
        if str(up) != _real(str(home)) and _inside(str(up), _real(str(home))):
            files += [up / ".claude" / "settings.json", up / ".claude" / "settings.local.json", up / ".mcp.json"]
            dirs.append(up / ".claude" / "hooks")
    code = _real(str(Path(__file__).resolve().parents[1]))
    if not (_inside(here, code) or (_inside(code, here) and here != _real(str(home)))):   # 데몬을 고치는 방은 제 일을 한다
        dirs.append(code)
    return sorted({_real(str(f)) for f in files}), sorted({_real(str(d)) for d in dirs})


def _seats(config_dir: str | None) -> list[Path]:
    """클로드 설정 자리들 — 기본 자리와 계정 자리."""
    home = Path.home()
    found = [*home.glob(".claude-*/"), *home.glob(".claude-*/*/"), *([Path(config_dir).expanduser()] if config_dir else [])]
    return [home / ".claude", *[s for s in found if (s / "projects").is_dir() and _real(str(s)) != _real(str(_dir()))]]


def _shut_samples(conf: dict, cwd: str, allow: list[str], listed: bool, env_path: str = "") -> list[str]:
    """실제로 열어 볼 것 — 닫혀 있어야 하는 폴더들. 자기 것 · 표에 적힌 것이 들어 있는 폴더도 목록은 닫혀 있어야 한다."""
    closed, opened, _, shared = _plan(conf["private"], cwd, allow, listed)
    here = _real(cwd)
    found = [f for f in closed if f != here]
    if conf["wide"]:
        opened = [*opened, *_wide(here, env_path)[1]]
        home = _real(str(Path.home()))
        try:
            found += [f"{home}/{n}" for n in sorted(os.listdir(home)) if n[0] != "." and n != "Library" and os.path.isdir(f"{home}/{n}")]
        except OSError:
            pass
        found += [_real(str(_dir())), *_transcript_roots(None)]
    if shared:   # 같이 쓰는 폴더는 목록이 보이므로 안의 폴더로 본다
        found += [e.path for e in os.scandir(here) if e.is_dir(follow_symlinks=False) and e.name != ".claude"
                  and any(_inside(e.path, f) for f in found + closed)]
    return sorted({f for f in found if f != here and not any(_inside(f, a) for a in opened)})


def _verify(path: Path, text: str, folders: list[str]) -> None:
    """규칙을 믿지 않고 실제로 열어 본다 — 막을 폴더가 열리면 턴을 돌리지 않는다. 같은 규칙은 한 번만 확인한다."""
    if text in _verified:
        return
    ok = subprocess.run([SANDBOX_EXEC, "-f", str(path), "/usr/bin/true"], capture_output=True, text=True, timeout=30)
    if ok.returncode != 0:
        raise ReadGuardError(f"읽기 막이가 서지 않습니다 ({ok.stderr.strip()[:120]})")
    for f in folders:
        r = subprocess.run([SANDBOX_EXEC, "-f", str(path), "/bin/ls", f], capture_output=True, timeout=30)
        if r.returncode == 0:
            raise ReadGuardError(f"막은 폴더가 아직 열립니다 ({os.path.basename(f)})")
    _verified.add(text)


def _runnable(exe: str) -> bool:
    try:
        with open(exe, "rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    return head[:2] == b"#!" or head in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa\xcf")


NEEDS = ("--append-system-prompt-file", "--system-prompt-file", "--mcp-config", "--settings")   # 값이 파일인 CLI 옵션


def _option(cmd: list, *names: str) -> str:
    return next((str(v) for flag, v in zip(cmd, cmd[1:]) if flag in names), "")


def prepare(project: str, cwd: str, config_dir: str | None = None, cmd: list = (), env_path: str | None = None) -> str | None:
    """이 방에 막이가 필요하면 규칙 파일을 쓰고 확인한 뒤 그 경로를, 필요 없으면 None. 못 세우면 ReadGuardError."""
    if not guarded(project):
        return None
    if sys.platform != "darwin" or not os.access(SANDBOX_EXEC, os.X_OK):
        raise ReadGuardError("이 컴퓨터에서는 읽기 막이를 쓸 수 없습니다")
    conf = load()
    private = conf["private"]
    allow, listed = allowed(conf, project)
    # 모든 방에 여는 것이 막을 폴더나 어느 방만 여는 것을 품고 있으면 표가 뜻하는 것과 다르게 열린다
    only = [p for room, row in conf["allow"].items() if room != "*" for p in row]
    whole = [f for f in map(_real, [*private, *only]) if any(_inside(f, _real(a)) and (f != _real(a) or f in map(_real, private))
                                                           for a in conf["allow"].get("*", []))]
    if whole:
        raise ReadGuardError(f"모든 방에 여는 목록이 막을 폴더를 통째로 엽니다 ({os.path.basename(whole[0])})")
    # 규칙은 경로로 적힌다 — 폴더가 옮겨졌으면 새 자리는 열려 있다는 뜻이므로 돌리지 않고 알린다
    gone = [os.path.basename(p.rstrip("/")) for p in private if not os.path.isdir(os.path.expanduser(p))]
    if gone:
        raise ReadGuardError(f"막기로 한 폴더가 그 자리에 없습니다 ({', '.join(gone)[:120]})")
    env_path = os.environ.get("PATH", "") if env_path is None else env_path
    needs = [str(v) for flag, v in zip(cmd, cmd[1:]) if flag in NEEDS and str(v).startswith("/")]
    # 적어 둔 자리가 바로가기로 바뀌었으면 버린다 — 따라가면 그 방이 고른 아무 파일이나 열린다
    needs += [p for p in _room_files().get(project, []) if os.path.isfile(p) and os.path.realpath(p) == p]
    engine = os.path.basename(str(cmd[0])).split(".")[0] if cmd else "claude"
    text = profile(private, cwd, config_dir, allow, listed, conf["wide"], env_path, needs, engine,
                   _option(cmd, "--resume", "--session-id"), [p for row in conf["allow"].values() for p in row])
    try:
        folder = _rules_dir()
        folder.mkdir(mode=0o700, exist_ok=True)
        # 같은 방에서 본 턴 · 정찰 · 전문가가 겹쳐 돌 수 있다 — 규칙이 다르면 파일도 다르게 둔다
        name = re.sub(r"[^A-Za-z0-9_-]", "_", project)
        path = folder / f"{name}.{hashlib.sha256(text.encode()).hexdigest()[:12]}.sb"
        for old in folder.glob(f"{name}.*"):
            if old != path and time.time() - old.stat().st_mtime > 86400:
                old.unlink(missing_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
        _verify(path, text, _shut_samples(conf, cwd, allow, listed, env_path))
    except (OSError, subprocess.SubprocessError) as e:
        raise ReadGuardError(f"읽기 막이를 세우지 못했습니다 ({e})") from e
    return str(path)


def wrap(cmd: list, project: str, cwd: str, env: dict | None = None) -> list:
    """이 방에 막이가 필요하면 sandbox-exec 로 감싼 명령, 아니면 받은 그대로. 막이가 필요한데 못 세우면 예외."""
    if guarded(project) and os.path.basename(str(cmd[0])).split(".")[0] == "claude" and not _option(cmd, "--resume", "--session-id"):
        cmd = [cmd[0], "--session-id", str(uuid.uuid4()), *cmd[1:]]   # 새 대화의 번호를 미리 정해야 그 기록만 열어 줄 수 있다
    rules = prepare(project, cwd, (env or {}).get("CLAUDE_CONFIG_DIR"), cmd, (env or os.environ).get("PATH", ""))
    if rules is None:
        return cmd
    # 실행 파일이 없거나 덜 깔렸으면 Popen 과 같은 오류를 낸다 — 업데이터가 CLI 를 바꾸는 동안의 재시도
    # (popen_retry_missing_binary)가 막이 없이 돌 때와 똑같이 돈다
    exe = shutil.which(cmd[0], path=(env or os.environ).get("PATH"))
    code = errno.ENOENT if not exe else 0 if _runnable(exe) else errno.ENOEXEC
    if code:
        raise OSError(code, os.strerror(code), cmd[0])
    if env is not None:
        # 크롬은 막이 안에서 자기 샌드박스를 또 세우지 못해 화면이 뜨지 않는다 — 그 방에서 띄우는 브라우저만 자기 것을 끈다
        args = env.get("AGENT_BROWSER_ARGS", "")
        if "--no-sandbox" not in args:
            env["AGENT_BROWSER_ARGS"] = f"{args},--no-sandbox" if args else "--no-sandbox"
    return [SANDBOX_EXEC, "-f", rules, exe, *cmd[1:]]
