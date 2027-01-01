"""키체인 창구 — 막이 안의 클로드가 자기 로그인만 꺼내 쓰는 길 (2027-01-01 Sean 「막아」).

맥 키체인 하나에 웹사이트 비밀번호와 클로드 로그인이 같이 들어 있다. 키체인 파일을 닫으면 비밀번호는 안 보이지만 클로드도 로그인을 잃는다.
그래서 막이(read_guard)는 키체인을 닫고, 클로드가 부르는 `security` 자리에 작은 프로그램을 놓는다. 그 프로그램은 데몬에게 부탁하고,
데몬은 그 방이 쓰는 계정 자리의 클로드 항목일 때만 진짜 키체인에 물어 준다(읽기 · 갱신 · 삭제).

로그인을 따로 복사해 주지 않는 까닭: 클로드는 로그인을 새로 받으면 옛것이 죽는다. 사본이 둘이면 한쪽이 갱신하는 순간 다른 비서들이 로그아웃된다.
막지 못하는 것: 그 방의 비서는 자기가 쓰는 클로드 로그인을 여전히 읽을 수 있다(클로드가 읽는 것을 막을 수 없다).
"""
import base64
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import unicodedata
from pathlib import Path

SECURITY = "/usr/bin/security"
LIMIT = 1 << 20
_lock = threading.Lock()
_open: dict[str, socket.socket] = {}   # 소켓 경로 → 듣고 있는 소켓

# 막이 안에서 도는 쪽. 클로드는 PATH 에서 `security` 를 찾는다
CLIENT = '''#!{python} -IS
import base64, json, socket, sys
words = sys.argv[1:]
typed = sys.stdin.buffer.read() if "-i" in words else b""
try:
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(30)
    s.connect({sock})
    s.sendall(json.dumps({{"args": words, "in": base64.b64encode(typed).decode()}}).encode() + b"\\n")
    got = b""
    while not got.endswith(b"\\n"):
        part = s.recv(65536)
        if not part:
            break
        got += part
    said = json.loads(got)
except (OSError, ValueError):
    sys.stderr.write("security: the keychain is closed in this room\\n")
    sys.exit(44)
sys.stdout.buffer.write(base64.b64decode(said["out"]))
sys.stderr.buffer.write(base64.b64decode(said["err"]))
sys.exit(said["rc"])
'''


def _seat(config_dir: str | None) -> str:
    """CLI 가 키체인 항목 이름 뒤에 붙이는 여덟 글자. 기본 자리(CLAUDE_CONFIG_DIR 없음)는 붙이지 않는다."""
    return hashlib.sha256(unicodedata.normalize("NFC", config_dir).encode()).hexdigest()[:8] if config_dir else ""


def sock_path(config_dir: str | None) -> str:
    """이 데몬 프로세스가 그 계정 자리를 위해 여는 소켓. 번호를 넣어 점검 도구 · 개인 공간의 프로세스가 회사 데몬의 것을 빼앗지 않게 한다."""
    from daemon.read_guard import SOCKETS
    return f"{SOCKETS}/kc-{os.getpid()}-{_seat(config_dir) or 'base'}.sock"


def shim_path(rules_dir: Path, config_dir: str | None) -> Path:
    """막이 안의 클로드가 `security` 로 부르는 프로그램의 자리. 계정 자리마다 다르다(여러 자리의 방이 같이 돈다)."""
    return rules_dir / "bin" / (_seat(config_dir) or "base") / "security"


def _place(shim: Path, text: str) -> None:
    try:
        if shim.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    shim.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=shim.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, 0o500)
    os.replace(tmp, shim)


def _own(service: str, seat: str) -> bool:
    """그 계정 자리의 클로드 항목인가."""
    if not re.fullmatch(r"Claude Code[A-Za-z0-9 _.-]{0,80}", service):
        return False
    seats = re.findall(r"(?<![0-9a-f])[0-9a-f]{8}(?![0-9a-f])", service)
    # 번호 없는 이름은 기본 자리의 로그인이거나 CLI 의 쓰기 시험이다
    return all(s == seat for s in seats) if seats else not seat or service in ("Claude Code-write-check", "Claude Code-doctor-probe")


# 명령 → (값을 받는 옵션, 값이 없는 옵션). 여기 없는 것(키체인 이름 · 접근 권한 바꾸기 · 목록 뽑기 …)은 거절한다
VERBS = {"find-generic-password": ("as", "w"), "add-generic-password": ("asXw", "U"), "delete-generic-password": ("as", "")}


def allowed(args: list[str], seat: str) -> bool:
    if not args or args[0] not in VERBS:
        return False
    valued, plain = VERBS[args[0]]
    rest, service = list(args[1:]), None
    while rest:
        flag = rest.pop(0)
        if len(flag) != 2 or flag[0] != "-":
            return False
        if flag[1] in valued:
            if not rest:
                return False
            value = rest.pop(0)
            if flag == "-s":
                if service is not None:
                    return False
                service = value
        elif flag[1] not in plain:
            return False
    return service is not None and _own(service, seat)


PLAIN_WORD = re.compile(r"[A-Za-z0-9 _.@+=/:,-]*")   # 따옴표 · 역빗금 · 줄바꿈이 없는 낱말


def _rebuilt(text: str, seat: str) -> str | None:
    """표준 입력으로 온 명령들을 확인하고 새로 적은 것. 받은 글을 그대로 넘기지 않는다 —
    `security` 가 따옴표를 읽는 법은 shlex 와 달라서, 우리 눈에는 클로드 항목인 줄이 다른 비밀번호를 꺼낸다(2027-01-01 검토에서 실측)."""
    lines = [shlex.split(line) for line in text.splitlines() if line.strip()]
    if not lines or not all(allowed(words, seat) and all(PLAIN_WORD.fullmatch(w) for w in words) for words in lines):
        return None
    return "".join(" ".join([words[0], *(w if re.fullmatch(r"-\w", w) else f'"{w}"' for w in words[1:])]) + "\n" for words in lines)


def _answer(asked: dict, seat: str) -> dict:
    args, typed = [str(a) for a in asked["args"]], base64.b64decode(asked.get("in") or "")
    if args == ["-i"]:   # 명령을 표준 입력으로 받는 꼴 — 값이 실행 인자에 안 보이게 CLI 가 이렇게 부른다
        text = _rebuilt(typed.decode("utf-8"), seat)
        fine, typed = text is not None, (text or "").encode()
    else:
        fine, typed = allowed(args, seat), b""
    if not fine:
        from daemon.globals import logger
        logger.info(f"[keychain-gate] refused: {args[0][:40] if args else '(empty)'}")
        return {"rc": 44, "out": "", "err": base64.b64encode(b"security: the keychain is closed in this room\n").decode()}
    done = subprocess.run([SECURITY, *args], input=typed, capture_output=True, timeout=25)
    return {"rc": done.returncode, "out": base64.b64encode(done.stdout).decode(), "err": base64.b64encode(done.stderr).decode()}


def _talk(conn: socket.socket, seat: str) -> None:
    with conn:
        try:
            conn.settimeout(10)
            got = b""
            while not got.endswith(b"\n") and len(got) < LIMIT:
                part = conn.recv(65536)
                if not part:
                    return
                got += part
            conn.sendall(json.dumps(_answer(json.loads(got), seat)).encode() + b"\n")
        except Exception as e:  # noqa: BLE001 — 한 번의 잘못된 부탁이 창구를 닫으면 안 된다
            from daemon.globals import logger
            logger.warning(f"[keychain-gate] request failed: {type(e).__name__}")


def _listen(server: socket.socket, seat: str) -> None:
    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        threading.Thread(target=_talk, args=(conn, seat), daemon=True, name="keychain-gate").start()


def _sweep(folder: str) -> None:
    """죽은 프로세스가 남긴 소켓을 치운다."""
    for name in os.listdir(folder):
        m = re.fullmatch(r"kc-(\d+)-\w+\.sock", name)
        if m and int(m[1]) != os.getpid():
            try:
                os.kill(int(m[1]), 0)
            except ProcessLookupError:
                Path(folder, name).unlink(missing_ok=True)
            except OSError:
                pass


def serve(config_dir: str | None, shim: Path) -> None:
    """그 계정 자리의 창구를 열고(이미 열려 있으면 그대로) 막이 안에서 부를 프로그램을 놓는다. 못 하면 OSError."""
    path = sock_path(config_dir)
    with _lock:
        if path not in _open or not os.path.exists(path):
            folder = os.path.dirname(path)
            os.makedirs(folder, mode=0o700, exist_ok=True)
            _sweep(folder)
            Path(path).unlink(missing_ok=True)
            server = socket.socket(socket.AF_UNIX)
            server.bind(path)
            os.chmod(path, 0o600)
            server.listen(16)
            threading.Thread(target=_listen, args=(server, _seat(config_dir)), daemon=True, name="keychain-gate").start()
            _open[path] = server
        _place(shim, CLIENT.format(python=sys.executable, sock=repr(path)))
