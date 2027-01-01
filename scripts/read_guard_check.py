#!/usr/bin/env python3
"""읽기 막이 점검 — 방마다 막을 폴더의 무엇이 열리고 막히는지 실제로 열어 보고 표로 보여 준다. 아무것도 바꾸지 않는다.

    python3 scripts/read_guard_check.py [--conf 시험할_read_guard.json] [--config-dir ~/.claude-daemon] 방 [방 …]
    예) python3 scripts/read_guard_check.py --conf /tmp/new.json branch:1713 branch:1717 kanban:12
    예) python3 scripts/read_guard_check.py --conf /tmp/new.json --run branch:1713 -- python3 /전체/경로/검수.py 인자

--conf 를 주면 지금 켜진 설정은 그대로 두고 그 파일을 기준으로 본다(회사 맥에 두기 전에 확인). 방은 모두 「직원이 들어온 방」으로 친다.
표: 열림 = 읽을 수 있음 · 막힘 = 못 읽음 · 일부 = 폴더는 닫혔고 안의 일부만 열림. 파일 내용은 출력하지 않는다.
넓게 막기(wide)면 홈과 데몬 폴더에서 열려 있는 것도 보여 준다. 도구가 쓰는 폴더가 닫혔으면 `allow` 의 `*` 에 적는다.
끝값: 0 정상 · 1 표에 적은 폴더가 없거나 안 열림(그 방의 일이 멈춘다) · 2 막이가 서지 않음

--run 은 `--` 뒤의 명령을 그 방의 막이 안에서 진짜로 돌리고, 막힌 자리를 모두 적는다. 닫힌 폴더는 도구에게 오류가 아니라 「없음」 으로 보여서
위의 표가 정상이어도 도구가 틀린 답을 낼 수 있다. 명령이 바꾸는 것은 진짜로 바뀐다. 표에 적힌 것이 모두 문제는 아니다 — 그 도구가 읽어야 하는 것인지 보고
`read`(읽기만) 나 `allow` 에 적는다. macOS 의 시스템 기록에서 읽으므로 관리자 계정이어야 한다. 끝값: 0 막힌 자리 없음 · 1 있음 · 2 볼 수 없음
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("rooms", nargs="+")
ap.add_argument("--conf")
ap.add_argument("--config-dir", default="~/.claude-daemon")
ap.add_argument("--cwd", action="append", default=[], metavar="방=폴더", help="서버에 묻지 않고 그 방이 도는 폴더를 정한다")
ap.add_argument("--run", action="store_true", help="-- 뒤의 명령을 그 방의 막이 안에서 돌리고 막힌 자리를 적는다")
split = sys.argv.index("--") if "--" in sys.argv else len(sys.argv)
a, command = ap.parse_args(sys.argv[1:split]), sys.argv[split + 1:]
if a.run != bool(command) or (a.run and len(a.rooms) != 1):
    ap.error("--run 은 방 하나와 「-- 명령」 을 같이 적습니다")
sys.argv = [sys.argv[0], "--config-dir", os.path.expanduser(a.config_dir)]   # daemon.globals 가 읽는다
import queue  # noqa: E402,F401
import logging.handlers  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parent))
from daemon import read_guard as rg  # noqa: E402

live = rg._dir()
cwds = dict(c.split("=", 1) for c in a.cwd)
if len(cwds) < len(a.rooms):
    from daemon.config import load_config
    from daemon.supabase import get_project_dir
    load_config()


ask = rg._lookup_uppers
rg._lookup_uppers = lambda room: [] if room in cwds else ask(room)   # 폴더를 손으로 준 방은 서버에 묻지 않는다(윗방의 줄은 안 보인다)


def folder_of(room: str) -> str:
    if room in cwds:
        return cwds[room]
    kind, _, num = room.partition(":")
    if kind == "branch":
        from daemon.branches import fetch_branch
        found = fetch_branch(int(num))
        if not found:
            raise SystemExit(f"{room}: 서버에서 방을 찾지 못했습니다")
        if found.get("directory"):
            return found["directory"]
    return get_project_dir(room)


work = Path(tempfile.mkdtemp(prefix="read-guard-check-"))
conf = json.loads(Path(os.path.expanduser(a.conf) if a.conf else live / "read_guard.json").read_text(encoding="utf-8"))
conf["rooms"] = [*a.rooms, *[r for r in conf.get("rooms") or [] if str(r).startswith(rg.PROJECT)]]   # 프로젝트째 막은 줄은 남긴다 — 자기 폴더와 열쇠의 범위가 달라진다
(work / "read_guard.json").write_text(json.dumps(conf, ensure_ascii=False), encoding="utf-8")
rg._conf_path, rg._rooms_path, rg._rules_dir = lambda: work / "read_guard.json", lambda: work / "rooms.json", lambda: work / "rules"
bad = 0


def which_open(rules: str, paths: list) -> list:
    """그 가운데 열리는 것. 막이를 한 번만 세우고 안에서 차례로 연다 — 자리마다 새로 세우면 방 하나에 40초가 걸렸다."""
    if not paths:
        return []
    look = 'for f; do if [ "$k" ]; then p=$f; if [ "$k" = d ]; then /bin/ls "$p"; else /usr/bin/head -c 1 "$p"; fi >/dev/null 2>&1; echo $?; k=; else k=$f; fi; done'
    words = [w for p in paths for w in ("d" if os.path.isdir(p) else "f", str(p))]
    said = subprocess.run([rg.SANDBOX_EXEC, "-f", rules, "/bin/sh", "-c", look, "sh", *words], capture_output=True, text=True, timeout=120).stdout.split()
    if len(said) != len(paths):
        raise SystemExit("막이 안에서 열어 보지 못했습니다")
    return [p for p, rc in zip(paths, said) if rc == "0"]


def opens(rules: str, path: str) -> bool:
    return bool(which_open(rules, [path]))


def names_open(rules: str, folder: str, names: list) -> list:
    return [os.path.basename(p) for p in which_open(rules, [os.path.join(folder, n) for n in names])]


def run_inside(rules: str, cwd: str) -> int:
    """명령을 막이 안에서 돌리고 커널이 남긴 거절 기록을 모은다. 규칙에 꼬리표를 달아 다른 방의 기록과 섞이지 않는다."""
    tag, probe = f"pv-{uuid.uuid4().hex[:12]}", os.path.realpath(work) + "/probe"
    text = re.sub(r"\(deny (?:[a-z]+[a-z*-]*)(?: [a-z]+[a-z*-]*)*", lambda m: f'{m[0]} (with message "{tag}")', Path(rules).read_text(encoding="utf-8"))
    tagged = work / "tagged.sb"
    tagged.write_text(f'{text}(deny file-read* (with message "{tag}") (prefix {rg._q(probe)}))\n', encoding="utf-8")
    seen: dict[str, set] = {}
    log = subprocess.Popen(["/usr/bin/log", "stream", "--style", "ndjson", "--predicate", f'eventMessage CONTAINS "{tag}"'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

    def collect():
        for line in log.stdout:
            try:
                found = re.search(r"deny\(\d+\) (\S+) ?(.*)", json.loads(line)["eventMessage"].split("\n")[0])
            except (ValueError, KeyError, TypeError):
                continue
            if found:
                seen.setdefault(found[2] or found[1], set()).add(found[1])

    def reach(name: str) -> bool:
        """일부러 막힌 파일을 열어 그 기록이 보일 때까지 기다린다 — 앞에서는 기록이 켜졌는지, 뒤에서는 다 받았는지."""
        for n in range(20):
            path = f"{probe}-{name}-{n}"
            Path(path).write_text("x")
            subprocess.run([rg.SANDBOX_EXEC, "-f", str(tagged), "/bin/cat", path], capture_output=True, timeout=30)
            time.sleep(0.5)
            if any(p.startswith(f"{probe}-{name}-") for p in list(seen)):
                return True
        return False

    threading.Thread(target=collect, daemon=True).start()
    try:
        if not reach("start"):
            print("  시스템 기록을 볼 수 없어 막힌 자리를 셀 수 없습니다(관리자 계정에서 돌립니다). 명령은 돌리지 않았습니다")
            return 2
        done = subprocess.run([rg.SANDBOX_EXEC, "-f", str(tagged), *command], cwd=cwd)
        whole = reach("end")
    finally:
        log.kill()
    hits = {p: ops for p, ops in seen.items() if not p.startswith(probe)}
    print(f"  명령의 끝값 {done.returncode} · 막힌 자리 {len(hits)}곳" + ("" if whole else " — 기록이 늦어 더 있을 수 있습니다"))
    for p, ops in sorted(hits.items()):
        what = "고치려 함" if any("write" in o for o in ops) else "있는지만 봄 → 「없음」 으로 보였음" if ops == {"file-read-metadata"} else "읽으려 함" if any("read" in o for o in ops) else ", ".join(sorted(ops))
        print(f"    {p}  ({what})")
    return 1 if hits or not whole else 0


for room in a.rooms:
    cwd = folder_of(room)
    print(f"\n■ {room} — 도는 폴더 {cwd}")
    if room in (conf.get("open_rooms") or []):
        print("  막지 않는 방(open_rooms)")
        continue
    try:
        rules = rg.prepare(room, cwd)
        allow, listed = rg.allowed(rg.load(), room)
    except rg.ReadGuardError as e:
        print(f"  막이가 서지 않음: {e}")
        bad = 2
        continue
    if a.run:
        sys.exit(run_inside(rules, cwd))
    loaded = rg.load()
    if listed and not any(r in loaded[t] for t in ("allow", "read") for r in [room, *rg._upper_rooms(room)]):
        print("  allow · read 표에 이 방의 줄이 없음 — 공통(*)과 자기 폴더만 열린다")
    frozen = rg.read_only(loaded, room)
    if frozen:
        print(f"  읽기만 되는 것 {len(frozen)}개: {', '.join(frozen)}")
    if both := [p for p in rg._rows(loaded["read"], room) if p not in frozen]:
        print(f"  read 에 적었지만 allow 에도 있어 고칠 수 있는 것: {', '.join(both)}")
    if rg._plan(loaded["private"], rg._room(cwd), allow, listed)[3]:
        print("  자기 폴더가 없음 — 도는 폴더는 이름 목록만 보이고 파일을 만들 수 없다. scripts/room_folder.py 로 폴더를 준다")
    for p in loaded["private"]:
        full = os.path.expanduser(p)
        if not os.path.isdir(full):   # 파일을 적은 줄
            print(f"  {'열림' if opens(rules, full) else '막힘'}  {p}")
            continue
        inside = sorted(os.listdir(full))
        got = names_open(rules, full, inside)
        state = "열림" if len(got) == len(inside) and opens(rules, full) else "일부" if got else "막힘"
        print(f"  {state}  {p}" + (f"  → 열리는 것 {len(got)}/{len(inside)}: {', '.join(got)}" if state == "일부" else ""))
    if loaded["wide"]:
        home = str(Path.home())
        for label, folder in (("홈", home), ("데몬 폴더", str(live))):
            names = [n for n in sorted(os.listdir(folder)) if label != "홈" or n[0] != "."]
            got = names_open(rules, folder, names)
            print(f"  {label}: {len(names) - len(got)}개 막힘 · 열린 것 {', '.join(got) or '없음'}")
        names = subprocess.run([rg.SANDBOX_EXEC, "-f", rules, "/usr/bin/mdfind", "-count", "-onlyin", home, "kMDItemFSName == '*'"], capture_output=True, text=True, timeout=30).stdout.strip()
        if names not in ("", "0"):
            print(f"  ⚠️ 스팟라이트 검색으로 닫힌 파일 이름이 보입니다({names}개)")
            bad = max(bad, 1)
        hidden = names_open(rules, home, [n for n in sorted(os.listdir(home)) if n[0] == "." and os.path.isdir(os.path.join(home, n))])
        print(f"  홈의 숨은 폴더 중 열린 것(자료가 들었으면 private 에 적는다): {', '.join(hidden)}")
        files = [n for n in sorted(os.listdir(home)) if n[0] == "." and os.path.isfile(os.path.join(home, n))]
        got = names_open(rules, home, files)
        known = [n for n in got if rg.hidden_open(n, loaded["strict"])]
        print(f"  홈의 숨은 파일: {len(files) - len(got)}개 막힘 · 도구용으로 열린 것 {', '.join(known) or '없음'}")
        if odd := [n for n in got if n not in known]:   # allow 에 적었거나, 닫힌 곳 밖을 가리키는 바로가기
            print(f"  ⚠️ 그 밖에 열린 숨은 파일: {', '.join(odd)}")
    rows = [loaded[t].get(r, []) for t in ("allow", "read") for r in ["*", room, *rg._upper_rooms(room)]]
    for p in dict.fromkeys(p for row in rows for p in row):
        full = os.path.expanduser(p)
        why = "바로가기라 열지 않음(실제 경로를 적는다)" if rg._linked(p) else "없음" if not os.path.exists(full) else "안 열림" if not opens(rules, full) else ""
        if why:
            print(f"  ⚠️ 표에 적었는데 {why}: {p}")
            bad = max(bad, 1)
sys.exit(bad)
