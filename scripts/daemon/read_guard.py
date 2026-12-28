"""개인정보 폴더의 읽기 막이 (2026-12-28 Sean 결정 3 — 「기업용 전환」 2턴째).

회사 맥에서는 어느 방의 비서든 같은 맥 계정으로 돌아서 모든 파일을 읽는다. 씬리스트 방에 초대된 직원이 「정산서 폴더를
읽어 줘」 라고 하면 막는 것은 프롬프트뿐이었다. 직원이 들어오는 방의 비서를 macOS 의 sandbox-exec 로 감싸 정해 둔 폴더를
열지 못하게 한다(파일 도구 · 셸 · 파이썬 · 그 방이 띄운 브라우저까지).

설정 파일 하나로 켠다. 파일이 없으면 아무것도 하지 않는다(지금과 같은 실행).
    ~/.claude-daemon/read_guard.json
    { "private": ["/…/branches/정산서", …],   막을 폴더
      "open_rooms": ["branch:1712"],          다 봐야 하는 방(총괄) — 직원이 있어도 막지 않는다
      "rooms": ["branch:1717"],               직원이 없어도 막을 방(선택) — 초대 전에 시험할 때도 여기에 적는다
      "allow": { "*": ["/…/공통기준서.md"],   막은 폴더 안에서 모든 방이 여는 폴더 · 파일(선택)
                 "branch:1713": ["/…/workbench-data/BA-1"] },   그 방과 아래 방 · 카드만 여는 폴더 · 파일(선택)
      "private_logs": ["/…/ba-work"] }        폴더는 열어 두고 거기서 돈 비서의 대화 기록만 막을 폴더(선택)
켜기 전에 `python3 scripts/read_guard_check.py` 로 방마다 무엇이 열리고 막히는지 실제로 열어 보고 확인한다.
직원이 한 번이라도 글을 쓴 방은 저절로 막이에 들어가 계속 남는다(read_guard_rooms.json) — 직원이 「매시간 읽어서 올려 줘」 를
걸어 두면 그 하트비트에는 직원 표시가 없기 때문이다. 그 방 아래의 방과 카드도 같이 들어간다(직원이 비서에게 만들게 할 수 있다).

막는 것: 폴더와 그 폴더에서 일한 비서의 대화 기록(~/.claude/projects/<폴더>). 자기 폴더가 막을 폴더 안이면 그 폴더는 연다.
방이 도는 폴더와 자료가 있는 폴더가 다르면(BA엔터 — 2026-12-28 #708 지적) `allow` 표로 연다. 표에 줄이 있는 방은 표에 적힌 것과
자기가 도는 폴더만 열린다.
폴더 이름을 바꾸거나 옮겨 규칙을 비켜 가는 것, 막이 밖에서 도는 다음 턴의 설정(CLI 훅 · 셸 시작 파일 · 데몬 코드)을 고치는 것도 막는다.
막지 못하는 것: 서버에 저장된 다른 방의 대화(주인 API 키로 읽힌다), 작정하고 막이 밖의 프로그램이나 막지 않은 방의 비서에게 시키는 것
(launchctl · 릴레이), 키체인. 그래서 이것은 「부탁하면 읽어 주는」 길을 닫는 장치지 기술로 뚫으려는 사람을 막는 장치가 아니다.
설정이 있는데 막이를 세울 수 없거나 막을 폴더가 사라졌으면 그 턴을 돌리지 않는다(열린 채로 돌지 않는다).
"""
import errno
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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


def _rooms_path() -> Path:
    return _dir() / "read_guard_rooms.json"


def load() -> dict | None:
    """설정. 파일이 없으면 None(꺼짐). 있는데 못 읽으면 예외 — 조용히 열린 채로 돌지 않는다."""
    path = _conf_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        private = data["private"]
        if not isinstance(private, list) or not all(isinstance(p, str) and p.strip() for p in private):
            raise ValueError("private 는 폴더 목록이어야 합니다")
        allow, logs = data.get("allow") or {}, data.get("private_logs") or []
        if not isinstance(allow, dict):
            raise ValueError("allow 는 방 → 폴더 목록이어야 합니다")
        for row in [logs, *allow.values()]:
            if not isinstance(row, list) or not all(isinstance(p, str) and os.path.isabs(os.path.expanduser(p)) for p in row):
                raise ValueError("allow · private_logs 에는 전체 경로만 적습니다")
    except Exception as e:
        raise ReadGuardError(f"읽기 막이 설정을 읽지 못했습니다 ({path.name}: {e})") from e
    return {
        "private": private,
        "open_rooms": {str(r) for r in data.get("open_rooms") or []},
        "rooms": {str(r) for r in data.get("rooms") or []},
        "allow": allow,
        "private_logs": logs,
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
    try:
        fresh = _lookup_uppers(project)
    except Exception:  # noqa: BLE001 — 서버가 잠깐 안 되면 전에 알던 윗방으로 본다
        fresh = None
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
    return sorted({_real(str(p)) for p in found if p.is_dir()})


def _slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def allowed(conf: dict, project: str) -> tuple[list[str], bool]:
    """(이 방이 열 수 있다고 적힌 폴더 · 파일, 표에 이 방의 줄이 있는가). 윗방의 줄을 물려받는다."""
    table = conf["allow"]
    rows = [table[r] for r in [project, *_upper_rooms(project)] if r in table] if table else []
    return [*table.get("*", []), *(p for row in rows for p in row)], bool(rows)


def _plan(private: list[str], cwd: str, allow: list[str], listed: bool) -> tuple[list[str], list[str], list[str]]:
    """(닫을 폴더, 그 안에서 다시 열 것, 대화 기록을 닫을 폴더)."""
    here = _real(cwd)
    folders = sorted(set(map(_real, private)))
    if "/" in folders:
        raise ReadGuardError("막을 폴더에 / 가 들어 있습니다")
    if not listed:
        folders = [f for f in folders if not _inside(here, f)]   # 자기 폴더를 품은 막을 폴더는 그 방의 자기 자료다
    opened = sorted({_real(a) for a in allow} | ({here} if listed else set()))
    closed = [f for f in folders if not any(_inside(f, a) for a in opened)]
    return closed, [a for a in opened if any(_inside(a, f) for f in closed)], folders


def profile(private: list[str], cwd: str, config_dir: str | None = None, allow: list[str] = (), listed: bool = False,
            private_logs: list[str] = ()) -> str:
    """막이 규칙. 뒤에 온 규칙이 이긴다 — 닫고, 표에 적힌 것을 다시 열고, 고치면 안 되는 것을 잠근다."""
    here = _real(cwd)
    closed, opened, log_folders = _plan(private, cwd, list(allow), listed)
    rules = [f"  (subpath {_q(f)})" for f in closed]
    # 그 폴더에서 일한 비서의 대화 기록 — 폴더 이름은 CLI 가 영숫자 밖 글자를 - 로 바꾼 것이다
    roots = _transcript_roots(config_dir)
    for root in roots:
        for f in log_folders:
            log = f"{root}/{_slug(f)}"
            rules += [f"  (subpath {_q(log)})", f"  (prefix {_q(log + '-')})"]
        rules += [f"  (subpath {_q(root + '/' + _slug(_real(f)))})" for f in private_logs]
    out = ["(version 1)", "(allow default)"]
    if rules:
        out += ["(deny file-read* file-write*", *rules, ")"]
    if opened:
        out += ["(allow file-read* file-write*", *[f"  (subpath {_q(a)})" for a in opened],
                # SQLite 는 DB 옆에 임시 파일을 만든다
                *[f"  (literal {_q(a + end)})" for a in opened if not os.path.isdir(a) for end in ("-wal", "-shm", "-journal")], ")"]
        # 거기까지 가는 길의 폴더는 「있다」만 보인다(목록은 닫힌 채) — 도구들이 실제 경로를 확인할 때 필요하다
        steps = {up for a in opened for up in _self_and_uppers(a)[1:] if any(_inside(up, f) for f in closed)}
        if steps:
            out += ["(allow file-read-metadata", *[f"  (literal {_q(p)})" for p in sorted(steps)], ")"]
    if rules and roots:
        # 자기 대화 기록이 위 앞글자 규칙에 걸리면(막을 폴더와 이름이 이어지는 폴더) 다시 연다
        out += ["(allow file-read* file-write*", *[f"  (subpath {_q(root + '/' + _slug(here))})" for root in roots], ")"]
    # 막이의 설정과, 막이 밖에서 도는 다음 턴이 읽어 실행하는 파일은 그 방의 비서가 고칠 수 없다
    files, dirs = _locked(here, config_dir)
    out += ["(deny file-write*", *[f"  (literal {_q(p)})" for p in files], *[f"  (subpath {_q(p)})" for p in dirs], ")"]
    # 규칙은 경로로 적혀 있어서, 막은 폴더나 그 윗폴더의 이름을 바꾸면 새 이름으로 열린다 — 그 폴더들은 옮기거나 지울 수 없다
    # (안에 파일을 만들고 고치는 것은 그대로 된다)
    fixed = sorted({up for p in [*map(_real, private), *filter(os.path.isdir, opened), *roots, *files, *dirs] for up in _self_and_uppers(p)})
    out += ["(deny file-write-unlink", *[f"  (literal {_q(p)})" for p in fixed], ")"]
    return "\n".join(out) + "\n"


def _self_and_uppers(path: str) -> list[str]:
    return [path, *[str(p) for p in Path(path).parents if str(p) != "/"]]


def _locked(here: str, config_dir: str | None) -> tuple[list[str], list[str]]:
    """그 방의 비서가 쓸 수 없는 (파일들, 폴더들)."""
    home, base = Path.home(), _dir()
    files = [_conf_path(), _rooms_path(), base / "config.json",
             *[home / n for n in (".zshenv", ".zprofile", ".zshrc", ".zlogin", ".bash_profile", ".bashrc", ".profile")]]
    dirs = [base / "read_guard"]
    seats = [home / ".claude", *home.glob(".claude-*/"), *home.glob(".claude-*/*/")]
    if config_dir:
        seats.append(Path(config_dir).expanduser())
    for seat in seats:
        if seat == home / ".claude" or (seat / "projects").is_dir():
            files += [seat / "settings.json", seat / "settings.local.json"]
            dirs.append(seat / "hooks")
    code = _real(str(Path(__file__).resolve().parents[1]))
    if not (_inside(here, code) or (_inside(code, here) and here != _real(str(home)))):   # 데몬을 고치는 방은 제 일을 한다
        dirs.append(code)
    return sorted({_real(str(f)) for f in files}), sorted({_real(str(d)) for d in dirs})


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


def prepare(project: str, cwd: str, config_dir: str | None = None) -> str | None:
    """이 방에 막이가 필요하면 규칙 파일을 쓰고 확인한 뒤 그 경로를, 필요 없으면 None. 못 세우면 ReadGuardError."""
    if not guarded(project):
        return None
    if sys.platform != "darwin" or not os.access(SANDBOX_EXEC, os.X_OK):
        raise ReadGuardError("이 컴퓨터에서는 읽기 막이를 쓸 수 없습니다")
    conf = load()
    private = conf["private"]
    allow, listed = allowed(conf, project)
    whole = [f for f in map(_real, private) if any(_inside(f, _real(a)) for a in conf["allow"].get("*", []))]
    if whole:
        raise ReadGuardError(f"모든 방에 여는 목록이 막을 폴더를 통째로 엽니다 ({os.path.basename(whole[0])})")
    # 규칙은 경로로 적힌다 — 폴더가 옮겨졌으면 새 자리는 열려 있다는 뜻이므로 돌리지 않고 알린다
    gone = [os.path.basename(p.rstrip("/")) for p in private if not os.path.isdir(os.path.expanduser(p))]
    if gone:
        raise ReadGuardError(f"막기로 한 폴더가 그 자리에 없습니다 ({', '.join(gone)[:120]})")
    text = profile(private, cwd, config_dir, allow, listed, conf["private_logs"])
    try:
        folder = _dir() / "read_guard"
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / (re.sub(r"[^A-Za-z0-9_-]", "_", project) + ".sb")
        fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
        _verify(path, text, _plan(private, cwd, allow, listed)[0])
    except (OSError, subprocess.SubprocessError) as e:
        raise ReadGuardError(f"읽기 막이를 세우지 못했습니다 ({e})") from e
    return str(path)


def wrap(cmd: list, project: str, cwd: str, env: dict | None = None) -> list:
    """이 방에 막이가 필요하면 sandbox-exec 로 감싼 명령, 아니면 받은 그대로. 막이가 필요한데 못 세우면 예외."""
    rules = prepare(project, cwd, (env or {}).get("CLAUDE_CONFIG_DIR"))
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
