#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""launchctl 보조 — 화면 로그인이 없는 계정에서만 끼어든다 (2026-12-01, 기기 `karlmac`).

화면 로그인이 없는 계정에는 상주 작업 영역 `gui/<uid>` 가 없고, 옛 방식 `launchctl load` · `unload` 는
그 세션에서 죽는다(rc 134). 그런데 프로젝트 스크립트와 에이전트는 습관대로 `launchctl load <파일>` 이나
`launchctl bootstrap gui/$(id -u) <파일>` 을 쓴다. 이 파일을 PATH 앞(`~/.local/bin/launchctl`)에 두면:

  load [-w] <파일…>      → 등록 파일에 세션 줄(Background · Aqua)을 넣고 bootstrap user/<uid>
  unload [-w] <파일…>    → bootout user/<uid>/<이름> 뒤 내려갈 때까지 기다린다
  remove <이름>          → bootout user/<uid>/<이름> 뒤 내려갈 때까지 기다린다
  … gui/<uid>[/이름] …   → user/<uid>[/이름] 으로 바꿔 넘긴다(bootstrap 이면 세션 줄도 넣는다).
                           단 `print gui/<uid>`(영역이 있는지 묻는 것)는 바꾸지 않는다
  그 밖의 명령            → /bin/launchctl 에 그대로 넘긴다

`gui/<uid>` 가 있는 맥(화면 로그인이 있는 맥)에서는 아무것도 바꾸지 않고 /bin/launchctl 을 그대로 부른다.
바꿔 넘길 때는 표준 오류에 `[pv-launchctl]` 한 줄을 남긴다(숨은 동작이 되지 않게). PV_LAUNCHCTL_RAW=1 이면 끼어들지 않는다.
"""
import os
import plistlib
import subprocess
import sys
import time

REAL = "/bin/launchctl"
UID = os.getuid()
USER = "user/%d" % UID
GUI = "gui/%d" % UID
SESSION = ["Background", "Aqua"]


def real(*args):
    return subprocess.run([REAL] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)


def passthrough(args):
    os.execv(REAL, [REAL] + list(args))


def note(msg):
    sys.stderr.write("[pv-launchctl] %s\n" % msg)


def gui_available():
    try:
        return subprocess.run([REAL, "print", GUI], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10).returncode == 0
    except Exception:
        return True          # 모르면 끼어들지 않는다


def loaded(label):
    return real("print", "%s/%s" % (USER, label)).returncode == 0


def wait_gone(label, sec=12.0):
    end = time.time() + sec
    while time.time() < end:
        if not loaded(label):
            return True
        time.sleep(0.2)
    return not loaded(label)


def plist_files(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            out += sorted(os.path.join(p, f) for f in os.listdir(p) if f.endswith(".plist"))
        else:
            out.append(p)
    return out


def strip_flags(args):
    """옛 방식 load/unload 의 옵션(-w -F -S <세션> -D <영역>)을 떼고 (파일들, -w 여부)를 돌려준다."""
    paths, write, i = [], False, 0
    while i < len(args):
        a = args[i]
        if a in ("-S", "-D"):
            i += 2
            continue
        if a.startswith("-"):
            write = write or "w" in a
            i += 1
            continue
        paths.append(a)
        i += 1
    return paths, write


def ensure_session(path):
    """등록 파일에 Background 세션 줄이 없으면 넣는다. 돌려주는 값은 읽은 내용(못 읽으면 None)."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        d = plistlib.loads(raw)
    except Exception:
        return None
    cur = d.get("LimitLoadToSessionType")
    cur = [cur] if isinstance(cur, str) else list(cur or [])
    if "Background" not in cur:
        d["LimitLoadToSessionType"] = (cur + ["Background"]) if cur else list(SESSION)
        fmt = plistlib.FMT_BINARY if raw.startswith(b"bplist") else plistlib.FMT_XML
        tmp = path + ".pvtmp"
        with open(tmp, "wb") as f:
            plistlib.dump(d, f, fmt=fmt)
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
        os.replace(tmp, path)
        note("세션 줄(Background)을 넣음: %s" % path)
    return d


def bootstrap(path, retries=4):
    r = None
    for _ in range(retries):
        r = real("bootstrap", USER, path)
        if r.returncode == 0:
            return r
        time.sleep(1.5)      # 방금 내린 작업이 아직 내려가는 중이면 5: Input/output error 가 난다
    return r


def do_load(args):
    paths, write = strip_flags(args)
    rc = 0
    for p in plist_files(paths):
        d = ensure_session(p)
        if d is None or not d.get("Label"):
            sys.stderr.write("%s: 등록 파일을 읽을 수 없습니다\n" % p)
            rc = 1
            continue
        label = d["Label"]
        if write:
            real("enable", "%s/%s" % (USER, label))
        if loaded(label):
            sys.stderr.write("%s: service already loaded\n" % p)
            continue
        r = bootstrap(p)
        note("load → bootstrap %s %s (rc %d)" % (USER, p, r.returncode))
        if r.returncode != 0:
            sys.stderr.write(r.stderr or r.stdout)
            rc = r.returncode
    return rc


def do_unload(args):
    paths, write = strip_flags(args)
    for p in plist_files(paths):
        try:
            with open(p, "rb") as f:
                label = plistlib.load(f).get("Label")
        except Exception:
            label = None
        label = label or os.path.basename(p)[:-len(".plist")]
        if loaded(label):
            real("bootout", "%s/%s" % (USER, label))
            wait_gone(label)
            note("unload → bootout %s/%s" % (USER, label))
        if write:
            real("disable", "%s/%s" % (USER, label))
    return 0


def do_remove(args):
    if not args:
        return passthrough(["remove"])
    label = args[0]
    if not loaded(label):
        return 3
    real("bootout", "%s/%s" % (USER, label))
    wait_gone(label)
    note("remove → bootout %s/%s" % (USER, label))
    return 0


def main():
    args = sys.argv[1:]
    if not args or os.environ.get("PV_LAUNCHCTL_RAW") == "1" or gui_available():
        passthrough(args)
    sub = args[0]
    if sub == "load":
        return do_load(args[1:])
    if sub == "unload":
        return do_unload(args[1:])
    if sub == "remove":
        return do_remove(args[1:])
    if sub == "print" and args[1:] == [GUI]:
        passthrough(args)    # 「gui 영역이 있나」를 묻는 것(데몬 launchd_domain 도 이렇게 묻는다)에는 사실대로 답한다
    out = [USER + a[len(GUI):] if (a == GUI or a.startswith(GUI + "/")) else a for a in args]
    if out != args:
        note("%s → %s" % (GUI, USER))
        if sub == "bootstrap":
            for p in plist_files(out[2:]):
                ensure_session(p)
    passthrough(out)


if __name__ == "__main__":
    sys.exit(main())
