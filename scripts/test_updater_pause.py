"""업데이터가 3회 실패로 멈춘 뒤에도 한 시간마다 다시 해 보는지 (가짜 git · 가짜 시계, 결정 카드 1411). python3 scripts/test_updater_pause.py"""
import sys, types, subprocess
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.argv = sys.argv[:1]
from daemon.syncers import auto_updater as au
clock = [0.0]
au.time.monotonic = lambda: clock[0]
au.config["auto_update_enabled"] = True
u = au.AutoUpdater.__new__(au.AutoUpdater)
u._repo_dir = "/nonexistent"; u._consecutive_failures = 0; u._paused_at = None
u._update_cli_if_needed = lambda: None
net = {"up": False}; calls = []
def fake_git(*args, timeout=None):
    calls.append(args[0])
    if args[0] == "fetch":
        return subprocess.CompletedProcess(args, 0 if net["up"] else 128, "", "" if net["up"] else "Could not resolve host")
    if args[0] == "rev-parse":
        return subprocess.CompletedProcess(args, 0, "abc\n", "")
    return subprocess.CompletedProcess(args, 0, "", "")
u._git = fake_git
u._local_head = lambda: "abc"
log = []
for step in range(40):          # 5분 간격 40회 = 200분
    t = step * 300
    clock[0] = t
    if t >= 30 * 60: net["up"] = True   # 30분 뒤 망 복구
    n = len(calls)
    u.check_once()
    if len(calls) > n: log.append((t // 60, calls[n], u._consecutive_failures))
print("fetch 시도(분, 결과 뒤 실패카운터):", log)
assert any(m >= 60 and f == 0 for m, _, f in log), "망 복구 뒤 재시도로 회복해야 함"
# 망이 계속 죽어 있으면 시간당 1회만 시도하는지
u._consecutive_failures = 0; u._paused_at = None; net["up"] = False; calls.clear()
for step in range(48):           # 4시간
    clock[0] = 100000 + step * 300; u.check_once()
print("망 4시간 불통 동안 fetch 횟수:", calls.count("fetch"))
assert 3 <= calls.count("fetch") <= 7
print("ALL PASS")
