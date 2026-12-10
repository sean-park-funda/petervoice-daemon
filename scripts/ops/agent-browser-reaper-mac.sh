#!/bin/bash
# agent-browser 임시 프로필 크롬 + 고아 세션 리퍼
#
# ※ 맥 운영본. 설치 위치는 각 맥의 ~/.claude-daemon/maintenance/agent-browser-reaper.sh
#   (launchd com.petervoice.agent-browser-reaper, 10분 간격). 레포 정본은 scripts/ops/agent-browser-reaper-mac.sh —
#   고치면 레포에 커밋하고 설치본과 md5 를 맞춘다. 클라우드 컨테이너용은 scripts/ops/agent-browser-reaper.sh(⓪ 단계 없음).
#
# agent-browser 는 세션마다 /tmp 에 agent-browser-chrome-<uuid> 프로필로 크롬을 띄우고,
# 세션당 서버 프로세스 하나(~/.agent-browser/<세션>.pid)를 유지한다. 에이전트가 작업 후
# `agent-browser close` 를 부르지 않으면 둘 다 남는다 — 2026-08-20 실사고: 방치된 크롬
# 14개(121 프로세스)가 CPU 575%, 로드 애버리지 158(10코어). 가장 오래된 것은 13일째였다.
#
# 3단계로 정리한다:
#   ① 오래된 크롬 인스턴스
#   ② 크롬이 없는 채로 오래 떠 있는 고아 서버
#   ③ 죽은 세션의 런타임 파일
#
# **서버는 나이만으로 판단하지 않는다.** --session 은 재사용이 목적이라 서버가 며칠씩
# 사는 게 정상이다. 실제로 10일 된 v2 서버가 6분 전 띄운 크롬을 물고 활발히 쓰이고 있었다.
# 크롬 자식이 하나라도 있으면 사용 중으로 보고 건드리지 않는다.
#
# 건드리지 않는 것:
#   - 공유 브라우저(~/.pv-browser, CDP 9222) — 로그인 세션이 살아 있는 상용 자원
#   - 사용자 개인 크롬(기본 프로필)
#   - `~/.agent-browser/sessions/*.json` — --restore 용 쿠키. 세션을 지워도 이건 남긴다
#   앞의 둘은 임시 프로필 경로 패턴에 안 걸리므로 구조적으로 제외된다.
#
# DRY_RUN=1 로 실행하면 무엇을 지울지만 출력한다.

set -uo pipefail
# 자기 계정의 프로세스만 본다 — 한 맥을 여러 계정이 쓰면(받는 맥 karlmac · 공유 맥) 남의 agent-browser 도 `ps -ax` 에 보인다.
# 12/02 karlmac 에서 주인 계정의 서버 19개를 「밀려난 옛 서버」로 겨냥했다(권한이 없어 닫히지는 않았다).
ME="$(id -u)"
MAX_AGE_HOURS="${AGENT_BROWSER_MAX_AGE_HOURS:-24}"
TAB_WARN="${AGENT_BROWSER_TAB_WARN:-15}"        # 이 이상 쌓이면 경고
DRY_RUN="${DRY_RUN:-0}"
# 상주 세션 — 나이(①)로 닫지 않는다. 감시기가 쉬지 않고 쓰는 세션이라 닫으면 진행 중 처리만 날아간다
# (2026-11-30 Sean 승인 「안 쓰는 브라우저 자동 닫기 — 감시·상주 세션은 예외」, coo 이관)
KEEP="${AGENT_BROWSER_KEEP:-desk-soomgo-watch chatfast-soomgo desk-kmong-watch desk-smartstore desk-cafe24 dramacps audit-soomgo}"
STALE_MIN="${AGENT_BROWSER_STALE_MIN:-30}"     # ⓪ 주인 없는 크롬·밀려난 옛 서버는 이 분 이상이면 닫는다
PATTERN="agent-browser-chrome-"
# 세션 서버 판별 — **실행 파일 경로(ps comm)** 의 끝 이름으로 본다. 판마다 이름이 다르다:
#   npm 전역 0.33  …/agent-browser/bin/agent-browser-darwin-arm64
#   판 폴더 0.33   …/agent-browser-versions/0.33.0/agent-browser
#   판 폴더 0.45   …/@agent-browser/cli-darwin-arm64/bin/agent-browser
# 12/04 0.45.0 으로 올린 뒤에도 옛 이름("agent-browser-darwin")만 찾아, ⓪ 이 쓰고 있는 크롬을 「부모 서버 없음」으로
# 7일간 221개 닫았다(12/11 shortdrama 신고). 그래서 ⓪ 의 정상 판정은 이름보다 **pid 파일 등록**을 먼저 본다.
# agent-browser 판을 바꾸면 `DRY_RUN=1 AGENT_BROWSER_STALE_MIN=0` 으로 돌려 겨냥 0 을 먼저 확인할 것.
SERVER_RE="${AGENT_BROWSER_SERVER_RE:-(^|[ /])agent-browser(-darwin[^/]*)?\$}"
# 서버와 명령(클라이언트)은 같은 실행 파일이다. 서버만 환경에 AGENT_BROWSER_DAEMON=1 을 갖는다(0.33 · 0.45 실측) — 이름이 아니라 이것으로 가른다.
is_server() { case "$(ps -E -o command= -p "$1" 2>/dev/null)" in *" AGENT_BROWSER_DAEMON=1"*) return 0;; esac; return 1; }
AB_DIR="$HOME/.agent-browser"
CLAUDE_PROJECTS="$HOME/.claude/projects"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }
act() {  # DRY_RUN 이면 실행하지 않고 표시만
  if [ "$DRY_RUN" = "1" ]; then echo "         [dry-run] $*"; else "$@" >/dev/null 2>&1; fi
}

# "13-08:18:05" / "1-01:25:55" / "05:40:17" / "12:34" → 시간(정수)
# (macOS ps 에는 etimes 가 없어 etime 문자열을 직접 해석한다. lstart 는 공백이 섞여 있어
#  read 로 안전하게 못 읽는다 — 실제로 그렇게 짰다가 파싱이 조용히 실패했다.)
etime_hours() {
  local e="$1" days=0 rest="$1" h=0
  case "$e" in *-*) days="${e%%-*}"; rest="${e#*-}";; esac
  if [ "$(echo "$rest" | awk -F: '{print NF}')" -eq 3 ]; then h=$(echo "$rest" | cut -d: -f1); fi
  echo $(( 10#$days * 24 + 10#${h#0} ))
}

# 세션을 만든 프로젝트를 찾는다 — 정리 로그에 남겨야 반복되는 누수의 주인을 추적할 수 있다.
# (1.2GB / 3600여 개 jsonl 을 훑으므로 실제로 뭔가 지울 때만 부른다)
owner_of() {
  local name="$1" hit
  # 여러 프로젝트가 같은 세션명을 언급할 수 있다(트러블슈팅 중인 대화도 포함된다 —
  # 실제로 이 리퍼를 만들며 세션명을 조회한 대화가 매칭됐다). **가장 먼저 언급한 파일**
  # = 만든 쪽으로 본다. 그래서 mtime 오름차순 첫 번째를 고른다.
  hit=$(grep -rl --include='*.jsonl' -m1 -- "--session $name" "$CLAUDE_PROJECTS" 2>/dev/null \
        | xargs -I{} stat -f '%m {}' {} 2>/dev/null | sort -n | head -1 | cut -d' ' -f2-)
  if [ -n "$hit" ]; then
    basename "$(dirname "$hit")" | sed -E 's/^-Users-sean-(-claude-daemon-)?[Pp]rojects-+//'
  else
    echo "unknown"
  fi
}

killed_chrome=0; killed_srv=0; cleaned=0
killed_stale=0

etime_min() {  # etime → 분
  local e="$1" d=0 rest="$1" h=0 m=0 a b c
  case "$e" in *-*) d="${e%%-*}"; rest="${e#*-}";; esac
  IFS=: read -r a b c <<< "$rest"
  if [ -n "${c:-}" ]; then h=$a; m=$b; else m=$a; fi
  echo $(( 10#$d * 1440 + 10#$h * 60 + 10#$m ))
}
in_keep() { case " $KEEP " in *" $1 "*) return 0;; esac; return 1; }
session_of_pid() { grep -l -x -- "$1" "$AB_DIR"/*.pid 2>/dev/null | head -1 | xargs -I{} basename {} .pid; }

# ── ⓪ 밀려난 옛 서버 · 주인 없는 크롬 (11/30 추가) ──────────────
# 같은 이름으로 새 서버가 뜨면 pid 파일은 새 것으로 덮이고 옛 서버는 크롬을 문 채 남는다
# (11/30 audit-soomgo 옛 서버 32550). 서버가 죽거나 밀려나면 크롬은 부모 없이(ppid 1) 남는다(11/30 12시간짜리 1개).
# 정상 크롬은 자기 서버의 자식이고 그 서버가 CDP 로 붙어 있다 — 그 밖의 것만 닫는다.
live_pids=" "
for pf in "$AB_DIR"/*.pid; do
  [ -e "$pf" ] || continue; p=$(cat "$pf" 2>/dev/null)
  [ -n "${p:-}" ] && ps -p "$p" >/dev/null 2>&1 && live_pids="$live_pids$p "
done
# 이름 판정이 낡았는지 스스로 본다 — 등록된 서버가 SERVER_RE 에 안 맞으면 판이 바뀐 것이다(조용히 눈이 머는 것을 막는다)
for p in $live_pids; do
  { ps -o comm= -p "$p" 2>/dev/null | grep -Eq "$SERVER_RE" && is_server "$p"; } \
    || log "WARN 등록된 서버 pid=$p 가 서버 판정(SERVER_RE · AGENT_BROWSER_DAEMON=1)에 안 맞는다 — agent-browser 판이 바뀌었으면 판정을 고칠 것(밀려난 옛 서버 정리가 쉬는 중)"
done
# comm(실행 파일)만 본다 — command 전체를 보면 인자에 그 글자가 든 남의 셸·grep 까지 걸린다.
ps -x -U "$ME" -o pid=,etime=,comm= | grep -E "$SERVER_RE" | while read -r sp et cmd; do
  case "$live_pids" in *" $sp "*) continue;; esac
  is_server "$sp" || continue           # 같은 실행 파일로 도는 명령(클라이언트)은 서버가 아니다 — kill -9 대상에서 뺀다
  # 다른 소켓 폴더(AGENT_BROWSER_SOCKET_DIR — 판 비교 시험 등)에 등록된 서버는 이 폴더의 pid 파일로 판단할 수 없다
  case "$(ps -E -o command= -p "$sp" 2>/dev/null)" in *" AGENT_BROWSER_SOCKET_DIR="*) continue;; esac
  age=$(etime_min "$et"); [ "$age" -ge "$STALE_MIN" ] || continue
  for cp in $(pgrep -P "$sp" 2>/dev/null); do
    prof=$(ps -o command= -p "$cp" 2>/dev/null | grep -o "${PATTERN}[a-f0-9-]\{36\}" | head -1)
    [ -n "$prof" ] && act pkill -U "$ME" -f "$prof"
  done
  log "reap stale server pid=$sp (age=${age}m, pid 파일에 없음 — 같은 이름 새 서버에 밀려남)"
  act kill -9 "$sp"            # TERM 으로는 안 죽는다(11/13 실측)
done
ps -x -U "$ME" -o pid=,ppid=,etime=,command= | grep "Google Chrome" | grep -- "$PATTERN" | grep -v -- "--type=" | grep -v grep \
  | while read -r cp pp et cmd; do
  case "$live_pids" in *" $pp "*) continue;; esac   # pid 파일에 등록된 살아 있는 서버의 자식 — 서버 이름이 무엇이든 정상(상주 세션 포함)
  if [ "$pp" != "1" ] && ps -o comm= -p "$pp" 2>/dev/null | grep -Eq "$SERVER_RE"; then continue; fi   # 등록 안 된 서버의 자식 — 위 「밀려난 옛 서버」 몫
  age=$(etime_min "$et"); [ "$age" -ge "$STALE_MIN" ] || continue
  prof=$(echo "$cmd" | grep -o "${PATTERN}[a-f0-9-]\{36\}" | head -1)
  [ -n "$prof" ] || continue
  log "reap orphan chrome pid=$cp (age=${age}m, 부모 서버 없음)"
  act pkill -U "$ME" -f "$prof"
done

# ── ① 오래된 크롬 인스턴스 ────────────────────────────────────
for prof in $(ps -x -U "$ME" -o command | grep "Google Chrome" | grep -o "${PATTERN}[a-f0-9-]\{36\}" | sort -u); do
  oldest=0
  for e in $(ps -x -U "$ME" -o etime,command | grep "$prof" | grep "Google Chrome" | grep -v grep | awk '{print $1}'); do
    h=$(etime_hours "$e"); [ "$h" -gt "$oldest" ] && oldest=$h
  done
  if [ "$oldest" -ge "$MAX_AGE_HOURS" ]; then
    # 상주 세션의 크롬은 나이로 닫지 않는다
    owner_pid=$(ps -x -U "$ME" -o pid,ppid,command | grep "$prof" | grep "Google Chrome" | grep -v -- "--type=" | grep -v grep | awk '{print $2}' | head -1)
    owner_name=$(session_of_pid "${owner_pid:-x}")
    if [ -n "$owner_name" ] && in_keep "$owner_name"; then continue; fi
    n=$(pgrep -U "$ME" -f "$prof" | wc -l | tr -d ' ')
    log "reap chrome ${prof#$PATTERN} (age=${oldest}h, procs=${n})"
    act pkill -U "$ME" -f "$prof"
    killed_chrome=$((killed_chrome + 1))
  fi
done

# ── ② 크롬 없는 고아 서버 ─────────────────────────────────────
for pidfile in "$AB_DIR"/*.pid; do
  [ -e "$pidfile" ] || continue
  name=$(basename "$pidfile" .pid)
  pid=$(cat "$pidfile" 2>/dev/null)
  [ -n "${pid:-}" ] || continue
  et=$(ps -p "$pid" -o etime= 2>/dev/null | tr -d ' ')
  [ -n "$et" ] || continue                       # 이미 죽음 → ③에서 파일 정리
  # 크롬 자식이 있으면 사용 중 — 나이와 무관하게 살려둔다
  if pgrep -P "$pid" 2>/dev/null | xargs -I{} ps -o command= -p {} 2>/dev/null | grep -q "Google Chrome"; then
    continue
  fi
  # 최근에 restore 쿠키가 저장된 세션은 사용 중으로 본다. agent-browser 는 세션이 살아 있는
  # 동안 쿠키를 주기적으로 파일에 쓰므로, 이 파일의 mtime 이 곧 마지막 활동 시각이다.
  # 크롬이 잠깐 닫힌 순간에 서버가 정리되는 것을 막는다 — 로그인 세션을 든 채로
  # 다단계 폼을 작성하는 작업(pv4-inicis 등)이 여기 걸린다.
  if [ -n "$(find "$AB_DIR/sessions" -name "$name-*.json" -newermt "-${MAX_AGE_HOURS} hours" 2>/dev/null)" ]; then
    continue
  fi

  age=$(etime_hours "$et")
  if [ "$age" -ge "$MAX_AGE_HOURS" ]; then
    log "reap server '$name' (age=${age}h, no chrome, owner=$(owner_of "$name"))"
    act kill "$pid"
    killed_srv=$((killed_srv + 1))
  fi
done

# ── ③ 죽은 세션의 런타임 파일 ─────────────────────────────────
# sessions/*.json(--restore 쿠키)은 건드리지 않는다.
for cfg in "$AB_DIR"/*.config; do
  [ -e "$cfg" ] || continue
  name=$(basename "$cfg" .config)
  pid=$(cat "$AB_DIR/$name.pid" 2>/dev/null)
  if [ -n "${pid:-}" ] && ps -p "$pid" >/dev/null 2>&1; then continue; fi   # 살아 있음
  for ext in config engine pid sock stream version; do
    [ -e "$AB_DIR/$name.$ext" ] && act rm -f "$AB_DIR/$name.$ext"
  done
  cleaned=$((cleaned + 1))
done
[ "$cleaned" -gt 0 ] && log "cleaned runtime files for $cleaned dead session(s)"

# ── ④ 탭 누적 조기 경보 ───────────────────────────────────────
# 살아 있는 세션 안에서 탭이 쌓이는 건 위 어느 단계에도 안 걸린다(활동 중인 세션은 오히려
# 보호 대상이다). 탭 하나가 렌더러 프로세스 하나라 방치하면 결국 같은 사고가 난다 —
# 2026-08-20 에 100개 넘게 쌓인 인스턴스가 CPU 100%를 25시간 먹었다.
# **닫지는 않는다.** 작업 중인 탭을 뺏으면 진행 중인 일이 깨지므로 로그로만 알린다.
count_tabs() {  # 세션 서버 pid → 탭 수 (실패하면 빈 값)
  # 세션 서버에 명령(tab list)을 보내면 그 서버의 유휴 시계가 0 으로 돌아간다 → 매시간 모든 세션을 두드려
  # idleTimeout(3시간)이 한 번도 걸리지 않았다(11/30 실측: 1분 설정 세션이 40초마다 tab list 에 160초 생존,
  # 명령을 멈추자 95초 안에 종료). 그래서 크롬 자신의 CDP HTTP(/json/list)를 직접 읽는다 — 서버를 거치지 않는다.
  local cp ud port
  for cp in $(pgrep -P "$1" 2>/dev/null); do
    ud=$(ps -o command= -p "$cp" 2>/dev/null | grep "Google Chrome" | grep -o -E "user-data-dir=[^ ]+" | cut -d= -f2)
    [ -n "$ud" ] && break
  done
  port=$(head -1 "${ud:-/nonexistent}/DevToolsActivePort" 2>/dev/null)
  [ -n "$port" ] && curl -sf -m 3 "http://127.0.0.1:$port/json/list" 2>/dev/null | grep -c '"type": *"page"'
}

for pidfile in "$AB_DIR"/*.pid; do
  [ -e "$pidfile" ] || continue
  name=$(basename "$pidfile" .pid)
  pid=$(cat "$pidfile" 2>/dev/null)
  [ -n "${pid:-}" ] && ps -p "$pid" >/dev/null 2>&1 || continue
  # 크롬을 물고 있는 세션만 센다 — 크롬이 없으면 쌓일 탭도 없고, 괜히 세션 소켓을
  # 두드릴 이유도 없다. (tab list 자체가 브라우저를 띄우지는 않는 것은 실측 확인)
  pgrep -P "$pid" 2>/dev/null | xargs -I{} ps -o command= -p {} 2>/dev/null \
    | grep -q "Google Chrome" || continue
  tabs=$(count_tabs "$pid")
  if [ -n "$tabs" ] && [ "$tabs" -ge "$TAB_WARN" ]; then
    log "WARN session '$name' has $tabs tabs — 닫지 않은 탭이 쌓이는 중 (owner=$(owner_of "$name"))"
  fi
done

# 공유 브라우저(CDP 9222)도 같은 이유로 본다. 여러 에이전트가 tab new 로 탭을 만들도록
# 안내받는 곳이라 아무도 안 치우면 여기부터 쌓인다.
shared_tabs=$(curl -sf -m 3 http://127.0.0.1:9222/json/list 2>/dev/null \
  | grep -c '"type": *"page"')
if [ -n "$shared_tabs" ] && [ "$shared_tabs" -ge "$TAB_WARN" ]; then
  log "WARN shared browser (CDP 9222) has $shared_tabs tabs — 에이전트들이 tab close 를 안 하고 있다"
fi

if [ $((killed_chrome + killed_srv + cleaned)) -gt 0 ]; then
  log "summary: chrome=$killed_chrome server=$killed_srv files=$cleaned"
fi
exit 0
