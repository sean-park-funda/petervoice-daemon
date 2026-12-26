#!/bin/bash
# provision-macuser.sh — 공유 맥미니에 피터보이스 테넌트 유저 프로비저닝
#
# 사용: sudo ./provision-macuser.sh <username> <api_key|@keyfile> [disk_quota_gb]
#       sudo ./provision-macuser.sh --perms-only <username>
#   username     : 피터보이스 유저명 (DB users.username, 포탈 서브도메인과 동일)
#   api_key      : 그 유저의 pv_ api key. `@/path/file` 로 주면 파일에서 읽는다(인자는 ps 에 보인다)
#   quota        : APFS 볼륨 쿼터 GB (기본 30)
#   --perms-only : 이미 있는 테넌트의 권한(홈 700 · 주인 계정 ACL)만 다시 맞춘다.
#                  계정·볼륨·config·LaunchDaemon 은 건드리지 않고 데몬도 재시작하지 않는다.
#
# 하는 일:
#   1. macOS 계정 pv-<username> 생성 (로그인 불필요, 랜덤 비밀번호)
#   2. 쿼터 걸린 APFS 볼륨 생성 → /Users/pv-<username> 홈으로 마운트 (디스크 하드 격리)
#   3. 데몬 config.json 생성 (portal_shared 모드 — 포탈/터널은 소유자 것 공유)
#   4. LaunchDaemon 등록 (로그인 없이 부팅 시 기동)
#   5. 포탈 레지스트리(/Users/Shared/petervoice/portal-users.json)에 등록
#   6. 권한: 테넌트 홈 700 · 주인 홈도 닫음 · 주인 계정에는 포털이 읽는 것만 ACL
#      (config.json 과 projects/ 아래 — 아래 「권한」 절)
#
# 남는 수동 1단계: 유저 본인 클로드 구독 로그인
#   sudo -u pv-<username> -H claude  →  /login (또는 웹 재로그인 플로우)

set -euo pipefail
# sudo 는 호출자 PATH 를 물려받는다(macOS 기본 sudoers에 secure_path 없음) —
# 데몬/launchd 환경엔 /usr/sbin 이 빠져 있어 sysadminctl/diskutil 이 127 나므로 고정
export PATH=/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin
SELF_DIR="$(cd "$(dirname "$0")" && pwd)"

PERMS_ONLY=0
if [ "${1:-}" = "--perms-only" ]; then PERMS_ONLY=1; shift; fi
USERNAME="${1:?usage: sudo ./provision-macuser.sh <username> <api_key|@keyfile> [quota_gb]  |  --perms-only <username>}"
# 이름은 계정·경로·plist·서브도메인에 그대로 들어간다 — root 로 도는 스크립트라 글자를 제한한다
case "$USERNAME" in *[!A-Za-z0-9_-]*|-*) echo "username 은 영문·숫자·_·- 만: $USERNAME"; exit 1 ;; esac
if [ "$PERMS_ONLY" = "1" ]; then
  API_KEY=""; QUOTA_GB=""
else
  API_KEY="${2:?api_key required}"
  QUOTA_GB="${3:-30}"
fi

# api_key 를 "@/path/to/file" 로 주면 파일에서 읽는다 — argv 는 ps 로 같은 머신의
# 다른 OS 계정(= 다른 테넌트)에게 그대로 보이므로, 키를 인자로 넘기지 않는 경로를 둔다.
if [ "${API_KEY#@}" != "$API_KEY" ]; then
  KEYFILE="${API_KEY#@}"
  [ -f "$KEYFILE" ] || { echo "keyfile 없음: $KEYFILE"; exit 1; }
  API_KEY="$(tr -d '\r\n' < "$KEYFILE")"
  [ -n "$API_KEY" ] || { echo "keyfile 이 비었습니다: $KEYFILE"; exit 1; }
fi

OSUSER="pv-${USERNAME}"
HOME_DIR="/Users/${OSUSER}"
DAEMON_DIR="${HOME_DIR}/.claude-daemon"
SHARED_DIR="/Users/Shared/petervoice"
REGISTRY="${SHARED_DIR}/portal-users.json"
REPO_DIR="${SHARED_DIR}/peter-voice-daemon"
API_URL="${PV_API_URL:-https://www.peter-voice.site}"
OWNER="${SUDO_USER:?run with sudo (need SUDO_USER)}"
LABEL="com.petervoice.daemon-${USERNAME}"
case "$OWNER" in root|pv-*) echo "주인 계정으로 sudo 하세요 (지금: ${OWNER})"; exit 1 ;; esac
OWNER_HOME="$(dscl . -read "/Users/${OWNER}" NFSHomeDirectory 2>/dev/null | sed -n 's/^NFSHomeDirectory: *//p')" || true
if [ -z "$OWNER_HOME" ] || [ ! -d "$OWNER_HOME" ]; then OWNER_HOME="/Users/${OWNER}"; fi
[ -d "$OWNER_HOME" ] || { echo "주인 홈을 찾지 못했습니다: ${OWNER_HOME}"; exit 1; }

[ "$(uname)" = "Darwin" ] || { echo "macOS only"; exit 1; }
[ "$(id -u)" = "0" ] || { echo "run with sudo"; exit 1; }
# 여기부터는 / 에서 돈다 — 테넌트 권한으로 띄우는 자식(sudo -u)이 부르는 쪽의 현재 폴더(닫힌 주인 홈)를
# 물려받으면 getcwd 오류가 난다. 상대 경로 인자(@keyfile · $0)는 위에서 이미 다 읽었다.
cd /

# ── 권한 (2026-12-09 · 헬프데스크 KI-158 · 결정 카드 1191) ─────────────────────────
# macOS 는 홈을 750 <user>:staff 로 만들고 테넌트(pv-*)도 staff 다. 그래서 홈이 750 이면 같은 맥의
# 다른 계정이 그 홈을 통과한다 (실사고: Sean 맥 9/4~12/7 — 테넌트가 주인 홈의 .env·로그·문서를 읽을 수 있었다).
#   · 테넌트 홈은 700, 주인 홈도 그룹·그 외 권한을 뺀다.
#   · 주인 계정에는 **포털이 읽는 것만** ACL 로 준다: 홈·.claude-daemon 통과, config.json(api_key),
#     프로젝트 폴더(.claude-daemon/projects · ~/Projects · ~/workspace) 아래.
#     예전처럼 홈 전체에 상속 ACL 을 걸면 안 된다 — ACL allow 는 모드를 이겨서 600 파일
#     (.env.secrets · ~/.claude.json · 브라우저 프로필)까지 주인 계정에 읽혔다.
#   · 테넌트 umask 는 022 그대로 둔다. 홈이 700 이면 안쪽 모드는 다른 테넌트에게 닿지 않고, 077 로 바꾸면
#     위 세 자리 밖에 둔 프로젝트 폴더와 다른 데서 만들어 옮겨 온 문서를 포털이 못 읽는다(ACL 상속은 「만든 자리」 기준).
#   · 남는 한계: 주인 계정은 644 파일(로그 등)과 테넌트 api_key 를 여전히 읽는다 — 포털이 주인 계정으로 돌며
#     테넌트 api_key 로 인증하는 구조라서다. 주인 → 테넌트 완전 격리는 포털 구조를 바꿔야 한다.

# 홈 안쪽은 테넌트 권한으로 고친다. root 로 고치지 않는 이유: chmod -R 의 ACL 처리는 심볼릭 링크가
# 가리키는 대상의 ACL 을 바꾼다(2026-12-09 실측) — root 로 돌리면 테넌트가 심어 둔 링크를 타고
# 홈 밖 파일·폴더에 주인 계정 ACL 이 붙거나 떨어진다. 테넌트 권한이면 자기 파일에서 끝난다.
tchmod() { sudo -u "$OSUSER" /bin/chmod "$@"; }
tsh()    { sudo -u "$OSUSER" /bin/sh -c "$1" sh "${@:2}"; }

# 주인 계정 ACL 을 「포털이 읽는 것」으로 맞춘다 (멱등). 인자: <테넌트 홈> <.claude-daemon> <주인 계정>
converge_owner_acl() {
  local home="$1" ddir="$2" owner="$3" root rc
  # 걷어 낼 옛 항목. 권한이 이 목록 안에 다 들어가는 항목은 항목째 지워지고 상속(inherited) 항목도 지워진다(실측).
  # 새로 주는 좁은 항목도 여기에 걸리므로 「걷은 자리에서 바로 다시 준다」.
  local old="user:${owner} allow read,execute,readattr,readextattr,file_inherit,directory_inherit,only_inherit"
  local rd="user:${owner} allow list,search,read,readattr,readextattr,file_inherit,directory_inherit"

  # 1) 포털이 요청마다 지나는 세 곳(홈 · .claude-daemon · config.json)을 한 셸에서 걷고 바로 다시 준다.
  #    이 셋을 아래 재귀 정리와 한데 묶으면, 정리가 도는 동안(파일이 많으면 분 단위) 살아 있는 테넌트의
  #    포털이 401 을 낸다. 여기서는 끊기는 시간이 chmod 두 번 사이뿐이다.
  # .claude-daemon 바로 아래 「새 파일」에는 읽기를 물려준다(하위 폴더로는 안 내려간다): config.json 은
  # 계정 자리 교체·편집기가 임시 파일로 바꿔치기해 새 파일이 되는데, 그때 ACL 이 없으면 포털이 전부 401 이다
  # (2026-09-04 사고 · 2026-12-09 전략팀 맥에서 재생성 실측). 알고 두는 대가: 그 자리에 새로 생기는 다른
  # 파일(다시 만들어진 .env.secrets 포함)도 주인 계정에 읽힌다 — 주인 계정은 어차피 api_key 를 읽는다.
  rc=0
  tsh '
    old=$1; home=$2; ddir=$3; owner=$4
    /bin/chmod -a "$old" "$home" 2>/dev/null
    /bin/chmod +a "user:$owner allow search" "$home" || exit 11
    /bin/chmod -a "$old" "$ddir" 2>/dev/null
    /bin/chmod +a "user:$owner allow search" "$ddir" || exit 12
    /bin/chmod +a "user:$owner allow read,file_inherit,only_inherit" "$ddir" || exit 12
    if [ -f "$ddir/config.json" ]; then
      /bin/chmod -a "$old" "$ddir/config.json" 2>/dev/null
      /bin/chmod +a "user:$owner allow read" "$ddir/config.json" || exit 13
    fi
    exit 0
  ' "$old" "$home" "$ddir" "$owner" || rc=$?
  if [ "$rc" != "0" ]; then
    echo "   ✗ 주인 계정 ACL 을 붙이지 못했습니다 (11=홈 12=.claude-daemon 13=config.json · rc=${rc}) — 이 상태면 포털이 이 테넌트를 401 로 거절합니다"
    return 1
  fi

  # 2) 문서탭이 읽는 프로젝트 폴더: 기본 자리(.claude-daemon/projects) + 포털이 훑는 ~/Projects +
  #    클라우드에서 이사 온 테넌트의 ~/workspace (projects.directory 가 그리로 잡혀 있다 — 전략팀 맥 실측).
  #    +a 상속은 「이후 생성」 파일에만 붙으므로 이미 있는 문서는 -R 로 직접 붙인다. 같은 항목은 겹쳐 쌓이지 않는다(실측).
  for root in "$ddir/projects" "$home/Projects" "$home/workspace"; do
    [ -d "$root" ] || continue
    # 종료 코드는 보지 않는다 — 테넌트 것이 아닌 파일을 가리키는 링크가 하나만 있어도 1 이 나온다(전략팀 맥 실측).
    # 실제로 읽히는지는 verify_isolation 이 주인 계정으로 직접 열어 보고 센다.
    tchmod -R +a "$rd" "$root" >/dev/null 2>&1 || true
  done

  # 3) 나머지에 퍼져 있는 옛 넓은 ACL 을 걷는다 (홈 전체 상속분 + .claude-daemon 에 -R 로 붙였던 것).
  #    위 1)·2) 자리는 건너뛴다. 오래 걸려도 포털은 이미 읽을 것을 다 읽는다.
  tsh '
    old=$1; home=$2; ddir=$3
    # -iname: 볼륨이 대소문자를 가리지 않아 ~/projects 도 위 2) 의 ~/Projects 와 같은 폴더다
    /usr/bin/find "$home" -mindepth 1 -maxdepth 1 ! -iname .claude-daemon ! -iname Projects ! -iname workspace \
      -exec /bin/chmod -R -a "$old" {} + >/dev/null 2>&1
    /usr/bin/find "$ddir" -mindepth 1 -maxdepth 1 ! -iname config.json ! -iname projects \
      -exec /bin/chmod -R -a "$old" {} + >/dev/null 2>&1
    if [ -f "$ddir/.env.secrets" ]; then /bin/chmod go-rwx "$ddir/.env.secrets"; fi
    exit 0
  ' "$old" "$home" "$ddir" || true
  return 0
}

# 테넌트 LaunchDaemon(UserName 이 pv-*)이 주인 홈 아래의 실행 파일·코드를 쓰는지 본다. 쓰면 0.
# 주인 홈을 닫으면 그 테넌트는 다음 기동 때 못 뜬다.
tenant_runtime_under_owner_home() {
  local f u prog real hit=1
  for f in /Library/LaunchDaemons/com.petervoice.*.plist; do
    [ -f "$f" ] || continue
    u="$(/usr/bin/plutil -extract UserName raw "$f" 2>/dev/null || true)"
    case "$u" in pv-*) ;; *) continue ;; esac
    if /usr/bin/plutil -p "$f" 2>/dev/null | grep -F "\"${OWNER_HOME}/" >/dev/null; then
      echo "   ✗ ${f} (${u}) 가 주인 홈 아래 경로를 씁니다"; hit=0; continue
    fi
    # venv 의 python 은 링크다 — 실제 위치와 표준 라이브러리 위치까지 본다
    prog="$(/usr/bin/plutil -extract ProgramArguments.0 raw "$f" 2>/dev/null || true)"
    case "$prog" in *python*) ;; *) continue ;; esac
    [ -x "$prog" ] || continue
    real="$("$prog" -c 'import os,sys;print(os.path.realpath(sys.executable));print(os.path.realpath(sys.base_prefix))' 2>/dev/null || true)"
    case "
$real" in *"
${OWNER_HOME}/"*) echo "   ✗ ${f} (${u}) 의 파이썬이 주인 홈 아래에 있습니다: ${prog}"; hit=0 ;; esac
  done
  return "$hit"
}

# 주인 홈에서 그룹·그 외 권한을 뺀다 (750 → 700). 이번 노출의 본체가 이것이었다. 닫지 못하면 1.
close_owner_home() {
  local mode
  mode=$(stat -f '%Lp' "$OWNER_HOME")
  if [ $(( 0$mode & 077 )) -eq 0 ]; then
    echo "   주인 홈 ${OWNER_HOME}: ${mode} (이미 닫혀 있음)"
    return 0
  fi
  if tenant_runtime_under_owner_home; then
    echo "   ✗ 주인 홈 ${OWNER_HOME} (${mode}) 을 닫지 않았습니다 — 닫으면 위 테넌트 데몬이 다음 기동 때 못 뜹니다."
    echo "     그 테넌트를 주인 홈 밖의 파이썬·코드(공유 venv · /Users/Shared/petervoice)로 옮긴 뒤 다시 실행하세요."
    echo "     그때까지 테넌트는 주인 홈을 읽을 수 있습니다."
    return 1
  fi
  chmod go-rwx "$OWNER_HOME"
  echo "   주인 홈 ${OWNER_HOME}: ${mode} → $(stat -f '%Lp' "$OWNER_HOME")  (되돌리기: chmod ${mode} ${OWNER_HOME})"
}

apply_tenant_perms() {
  # 홈 자체(볼륨 루트)는 root 가 고친다 — /Users 바로 아래 한 칸이라 테넌트가 바꿔치기할 수 없다
  chown "$OSUSER:staff" "$HOME_DIR"
  chmod 700 "$HOME_DIR"
  converge_owner_acl "$HOME_DIR" "$DAEMON_DIR" "$OWNER"
}

# 이 맥의 다른 홈이 열려 있으면 알린다 (남의 홈은 고치지 않는다)
warn_open_homes() {
  local h m
  for h in /Users/*; do
    [ -d "$h" ] || continue
    case "$(basename "$h")" in Shared|Guest) continue ;; esac
    [ "$h" = "$OWNER_HOME" ] && continue
    [ "$h" = "$HOME_DIR" ] && continue
    id "$(basename "$h")" >/dev/null 2>&1 || continue
    m=$(stat -f '%Lp' "$h")
    if [ $(( 0$m & 077 )) -ne 0 ]; then
      case "$(basename "$h")" in
        pv-*) echo "   ⚠ 다른 테넌트 홈 ${h} 가 ${m} 입니다 — sudo $0 --perms-only $(basename "$h" | sed 's/^pv-//')" ;;
        *)    echo "   ⚠ ${h} 가 ${m} 입니다 — 테넌트(staff)가 통과할 수 있습니다. 그 계정에서 chmod 700 ${h}" ;;
      esac
    fi
  done
  return 0
}

# 고친 뒤 실제로 막혔는지·포털이 읽는지 계정을 바꿔 가며 확인한다. 하나라도 어긋나면 1.
verify_isolation() {
  local bad=0 t other
  if sudo -u "$OSUSER" /bin/ls "$OWNER_HOME" >/dev/null 2>&1; then
    echo "   ✗ 테넌트 ${OSUSER} 가 주인 홈 ${OWNER_HOME} 을 볼 수 있습니다"; bad=1
  fi
  for t in /Users/pv-*; do
    other="$(basename "$t")"
    [ "$other" = "$OSUSER" ] && continue
    id "$other" >/dev/null 2>&1 || continue
    if sudo -u "$other" /bin/ls "$HOME_DIR" >/dev/null 2>&1; then
      echo "   ✗ 다른 테넌트 ${other} 가 ${HOME_DIR} 을 볼 수 있습니다"; bad=1
    fi
  done
  if ! sudo -u "$OWNER" /bin/cat "$DAEMON_DIR/config.json" >/dev/null 2>&1; then
    echo "   ✗ 주인 계정이 config.json 을 못 읽습니다 — 포털이 이 테넌트를 전부 401 로 거절합니다"; bad=1
  fi
  if ! sudo -u "$OWNER" /bin/ls "$DAEMON_DIR/projects" >/dev/null 2>&1; then
    echo "   ✗ 주인 계정이 projects 를 못 봅니다 — 문서탭이 빕니다"; bad=1
  fi
  if [ -f "$DAEMON_DIR/.env.secrets" ] && sudo -u "$OWNER" /bin/cat "$DAEMON_DIR/.env.secrets" >/dev/null 2>&1; then
    echo "   ✗ 주인 계정이 .env.secrets 를 읽습니다"; bad=1
  fi
  if sudo -u "$OWNER" /bin/ls "$HOME_DIR" >/dev/null 2>&1; then
    echo "   ✗ 주인 계정이 테넌트 홈 목록을 볼 수 있습니다 (통과만 돼야 합니다 — 옛 넓은 ACL 이 남았습니다)"; bad=1
  fi
  # 홈 권한과 별개의 길: 주인의 포탈(127.0.0.1:3000)은 주인 계정으로 돈다. 옛 판은 「터널 헤더가 없으면
  # 로컬 = 주인」으로 보아, 테넌트 계정이 인증 없이 물어도 주인 홈을 읽고 썼다(12/09 수정 — home-portal.js
  # isTrustedLocal). 테넌트 계정으로 실제로 물어 본다. 본문은 버리고 상태 코드만 본다.
  local pcode portal_note=""
  pcode="$(sudo -u "$OSUSER" /usr/bin/curl -s -o /dev/null -m 5 -w '%{http_code}' \
    --get --data-urlencode "dir=${OWNER_HOME}" "http://127.0.0.1:3000/api/docs" 2>/dev/null || true)"
  case "$pcode" in
    200)
      echo "   ✗ 테넌트 ${OSUSER} 가 로컬 포탈(127.0.0.1:3000)에 인증 없이 물어 주인 홈을 읽습니다 — 주인 계정의 포탈이 옛 판입니다."
      echo "     주인 데몬 레포를 최신으로 올리고 포탈을 다시 띄운 뒤(launchctl kickstart -k gui/<주인 uid>/com.petervoice.home-portal) 다시 실행하세요"
      bad=1 ;;
    401|403) portal_note=" · 테넌트→로컬 포탈 주인 범위 막힘" ;;
    *) echo "   ⚠ 로컬 포탈(127.0.0.1:3000)이 응답하지 않아(${pcode:-응답 없음}) 포탈 경로는 확인하지 못했습니다" ;;
  esac
  # 프로젝트 폴더에서 주인 계정(포털)이 실제로 못 읽는 것을 센다. 모드가 아니라 access(2) 로 본다 —
  # 600 파일도 ACL 로 읽히므로 모드만 보면 틀린다. 실패로 치지는 않고 알리기만 한다.
  local unread
  unread="$(sudo -u "$OWNER" /usr/bin/perl -e 'use filetest "access"; use File::Find; my ($bad,@ex)=(0); my @r=grep { -d $_ } @ARGV; find({no_chdir=>1,wanted=>sub{ return if -l $_; unless(-r $_){$bad++; push @ex,$_ if @ex<3} }}, @r) if @r; print "$bad\n"; print "$_\n" for @ex;' \
    "$DAEMON_DIR/projects" "$HOME_DIR/Projects" "$HOME_DIR/workspace" 2>/dev/null || true)"
  if [ -n "$unread" ] && [ "$(printf '%s\n' "$unread" | head -1)" != "0" ]; then
    echo "   ⚠ 프로젝트 폴더에서 주인 계정이 못 읽는 것 $(printf '%s\n' "$unread" | head -1)개 — 문서탭에 안 보일 수 있습니다:"
    printf '%s\n' "$unread" | tail -n +2 | sed 's/^/       /'
  fi
  if [ "$bad" = "0" ]; then
    echo "   ✓ 확인: 테넌트→주인 홈 막힘 · 다른 테넌트→이 홈 막힘 · 주인→config.json·projects 읽힘 · 주인→.env.secrets·홈 목록 막힘${portal_note}"
  fi
  return "$bad"
}

if [ "$PERMS_ONLY" = "1" ]; then
  id "$OSUSER" >/dev/null 2>&1 || { echo "${OSUSER} 계정이 없습니다"; exit 1; }
  mount | grep -F " on ${HOME_DIR} (" >/dev/null || { echo "${HOME_DIR} 에 볼륨이 붙어 있지 않습니다"; exit 1; }
  [ -d "$DAEMON_DIR" ] || { echo "${DAEMON_DIR} 가 없습니다"; exit 1; }
  echo "== 권한만 다시 맞춤: ${OSUSER} (주인 ${OWNER})"
  PERMS_OK=1
  close_owner_home || PERMS_OK=0
  apply_tenant_perms || PERMS_OK=0
  warn_open_homes
  verify_isolation || PERMS_OK=0
  if [ "$PERMS_OK" != "1" ]; then echo "✗ ${USERNAME} 권한 확인 실패 — 위 ✗ 항목을 보세요 (고친 뒤 같은 명령을 다시 실행 · 멱등)"; exit 1; fi
  echo "✓ ${USERNAME} 권한 맞춤 완료 (데몬은 재시작하지 않았습니다)"
  exit 0
fi

echo "== [1/6] macOS 계정 ${OSUSER}"
if id "$OSUSER" >/dev/null 2>&1; then
  echo "   already exists — skip"
else
  PW=$(openssl rand -base64 24)
  sysadminctl -addUser "$OSUSER" -fullName "PV ${USERNAME}" -password "$PW" -home "$HOME_DIR" >/dev/null 2>&1
  # 로그인 화면에서 숨김
  dscl . create "/Users/${OSUSER}" IsHidden 1
fi

echo "== [2/6] APFS 쿼터 볼륨 (${QUOTA_GB}GB) → ${HOME_DIR}"
if mount | grep -F " on ${HOME_DIR} (" >/dev/null; then
  echo "   already mounted — 소유권만 보정"
  chown "$OSUSER:staff" "$HOME_DIR"
  chmod 700 "$HOME_DIR"
else
  # 시스템 볼륨이 속한 APFS 컨테이너 자동 감지
  CONTAINER=$(diskutil info / | awk -F': *' '/APFS Container/{print $2}' | tr -d ' ')
  [ -n "$CONTAINER" ] || { echo "APFS container not found"; exit 1; }
  # 기존 홈 내용 보존
  TMP_BAK=""
  if [ -d "$HOME_DIR" ] && [ -n "$(ls -A "$HOME_DIR" 2>/dev/null)" ]; then
    TMP_BAK=$(mktemp -d "/tmp/pv-provision-${OSUSER}.XXXX")
    cp -a "$HOME_DIR/." "$TMP_BAK/"
  fi
  mkdir -p "$HOME_DIR"
  diskutil apfs addVolume "$CONTAINER" APFS "PV-${USERNAME}" -quota "${QUOTA_GB}g" -mountpoint "$HOME_DIR" >/dev/null
  # 재부팅 후에도 같은 위치에 마운트 (synthetic fstab)
  if [ -n "$TMP_BAK" ]; then cp -a "$TMP_BAK/." "$HOME_DIR/"; rm -rf "$TMP_BAK"; fi
  chown -R "$OSUSER:staff" "$HOME_DIR"
  chmod 700 "$HOME_DIR"
fi
# 재부팅 자동 마운트: /etc/fstab 은 일부 머신에서 보안 에이전트가 접근을 가로채
# 무한 대기하므로(2026-09-04 실사고) 사용 금지. 대신 부팅 시 PV-* 볼륨 전체를
# 마운트하는 LaunchDaemon 하나로 처리한다 (전 테넌트 공용, 멱등).
mkdir -p /usr/local/lib/petervoice
[ -f /usr/local/lib/petervoice/pv-mount-homes.sh ] || \
  install -m 755 "$SELF_DIR/pv-mount-homes.sh" /usr/local/lib/petervoice/pv-mount-homes.sh
MOUNTD="/Library/LaunchDaemons/com.petervoice.mount-homes.plist"
if [ ! -f "$MOUNTD" ]; then
  cat > "$MOUNTD" << 'MEOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.petervoice.mount-homes</string>
    <key>ProgramArguments</key>
    <array><string>/usr/local/lib/petervoice/pv-mount-homes.sh</string></array>
    <key>RunAtLoad</key><true/>
</dict>
</plist>
MEOF
  launchctl bootstrap system "$MOUNTD" 2>/dev/null || true
fi

echo "== [3/6] 데몬 설정"
mkdir -p "$SHARED_DIR"
if [ ! -d "$REPO_DIR" ]; then
  echo "   ⚠ ${REPO_DIR} 없음 — 공유 데몬 체크아웃을 먼저 두세요 (git clone peter-voice-daemon)"
fi
# 소유자 config 에서 공유 터널 ID 추출
OWNER_TUNNEL=$(python3 -c "import json;print(json.load(open('${OWNER_HOME}/.claude-daemon/config.json')).get('cloudflare_tunnel_id',''))")
[ -n "$OWNER_TUNNEL" ] || { echo "소유자 터널 ID 없음 (${OWNER_HOME}/.claude-daemon/config.json)"; exit 1; }
sudo -u "$OSUSER" mkdir -p "$DAEMON_DIR" "$DAEMON_DIR/projects" "$DAEMON_DIR/prompts"
if [ ! -f "$DAEMON_DIR/config.json" ]; then
  cat > "$DAEMON_DIR/config.json" << EOF
{
  "api_url": "${API_URL}",
  "api_key": "${API_KEY}",
  "username": "${USERNAME}",
  "max_concurrent": 3,
  "stream_interval_sec": 2.0,
  "session_ttl_hours": 24,
  "rewriter_enabled": false,
  "portal_shared": true,
  "shared_tunnel_id": "${OWNER_TUNNEL}",
  "auto_update_enabled": false
}
EOF
  chown "$OSUSER:staff" "$DAEMON_DIR/config.json"
  chmod 600 "$DAEMON_DIR/config.json"
fi
# 기존 config 에도 공유맥 필수 키를 보정 (멱등) — 테넌트는 공유 체크아웃을 직접
# git pull 하지 않는다 (소유권 불일치 + 동시 pull 충돌; 갱신은 관리자 1곳에서만)
python3 - << PYEOF
import json
p = "$DAEMON_DIR/config.json"
c = json.load(open(p))
changed = False
for k, v in {"portal_shared": True, "shared_tunnel_id": "$OWNER_TUNNEL", "auto_update_enabled": False}.items():
    if c.get(k) != v:
        c[k] = v; changed = True
if changed:
    json.dump(c, open(p, "w"), indent=2, ensure_ascii=False)
    print("   config patched")
PYEOF

echo "== [4/6] 권한 — 테넌트 홈 700 · 주인 홈 닫기 · 주인 계정 ACL 은 포털이 읽는 것만"
# 테넌트 데몬을 띄우기 **전에** 닫는다 (띄운 뒤에 닫으면 그 사이 테넌트가 주인 홈을 읽을 수 있다)
close_owner_home || { echo "✗ 주인 홈을 닫지 못해 중단합니다 (계정·볼륨·config 는 만들어졌습니다 — 고친 뒤 같은 명령을 다시 실행 · 멱등)"; exit 1; }
apply_tenant_perms || { echo "✗ 권한 적용 실패로 중단합니다 (고친 뒤 같은 명령을 다시 실행 · 멱등)"; exit 1; }
warn_open_homes

echo "== [5/6] LaunchDaemon ${LABEL} (로그인 없이 부팅 기동)"
PLIST="/Library/LaunchDaemons/${LABEL}.plist"
# 파이썬 경로 자동 탐지: 공유 체크아웃 venv → homebrew python3 → homebrew 버전별 → 시스템
# (하드코딩하면 안 된다 — 박태준 맥은 /opt/homebrew/bin/python3 가 없고 python3.12 만 있었다)
PYBIN="${PV_PYTHON:-}"
if [ -z "$PYBIN" ]; then
  for cand in "${REPO_DIR}/.venv/bin/python" /opt/homebrew/bin/python3 /opt/homebrew/bin/python3.14 \
              /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /usr/local/bin/python3 /usr/bin/python3; do
    [ -x "$cand" ] && { PYBIN="$cand"; break; }
  done
fi
[ -n "$PYBIN" ] || { echo "파이썬을 찾지 못했습니다 (PV_PYTHON 으로 지정하세요)"; exit 1; }
echo "   python: ${PYBIN}"
# 주인 홈을 닫았으므로, 테넌트가 쓰는 파이썬·코드가 주인 홈 아래에 있으면 데몬이 뜨지 못한다
# (venv 의 python 은 링크다 — 실제 위치와 표준 라이브러리 위치까지 본다)
PY_REAL="$("$PYBIN" -c 'import os,sys;print(os.path.realpath(sys.executable));print(os.path.realpath(sys.base_prefix))' 2>/dev/null || true)"
REPO_REAL="$(cd "$REPO_DIR" 2>/dev/null && pwd -P || true)"
while IFS= read -r p; do
  case "$p" in "$OWNER_HOME"/*)
    echo "   ✗ ${p} 가 주인 홈 아래에 있습니다 — 주인 홈은 닫혀 있어 테넌트 데몬이 못 뜹니다."
    echo "     공유 venv(${REPO_DIR}/.venv)나 homebrew 파이썬처럼 주인 홈 밖의 것을 쓰세요 (PV_PYTHON)"
    exit 1 ;;
  esac
done <<< "${PYBIN}
${PY_REAL}
${REPO_REAL}"
# 데몬 의존성이 그 파이썬에 있는지 확인 (없으면 데몬이 기동 직후 죽는다)
if ! "$PYBIN" -c "import requests" >/dev/null 2>&1; then
  echo "   ⚠ ${PYBIN} 에 데몬 의존성이 없습니다 — 공유 체크아웃 venv 를 만드세요:"
  echo "     ${REPO_DIR}/.venv (pv-bootstrap-host.sh 가 생성)"
  exit 1
fi
cat > "$PLIST" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>${LABEL}</string>
    <key>UserName</key><string>${OSUSER}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${PYBIN}</string>
        <string>${REPO_DIR}/scripts/claude_daemon.py</string>
        <string>--config-dir</string>
        <string>${DAEMON_DIR}</string>
    </array>
    <key>WorkingDirectory</key><string>${HOME_DIR}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
        <key>HOME</key><string>${HOME_DIR}</string>
        <key>LANG</key><string>en_US.UTF-8</string>
    </dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>ThrottleInterval</key><integer>10</integer>
    <key>StandardOutPath</key><string>${DAEMON_DIR}/daemon-stdout.log</string>
    <key>StandardErrorPath</key><string>${DAEMON_DIR}/daemon-stderr.log</string>
</dict>
</plist>
EOF
launchctl bootout system "$PLIST" 2>/dev/null || true
launchctl bootstrap system "$PLIST"

echo "== [6/6] 포탈 레지스트리 등록"
python3 - << EOF
import json, os
reg = {}
if os.path.exists("${REGISTRY}"):
    reg = json.load(open("${REGISTRY}"))
reg["${USERNAME}"] = {"home": "${HOME_DIR}", "config_dir": "${DAEMON_DIR}"}
json.dump(reg, open("${REGISTRY}", "w"), indent=2, ensure_ascii=False)
print("   registry updated:", list(reg.keys()))
EOF

# 레지스트리 디렉토리 잠금: /Users/Shared 는 기본이 전원 쓰기 가능 — 그대로 두면
# 아무 로컬 프로세스나 레지스트리를 조작해 타 유저 홈을 자기 이름에 매핑할 수 있다
chown root:wheel "$SHARED_DIR" 2>/dev/null || true
chmod 755 "$SHARED_DIR" 2>/dev/null || true
chown root:wheel "$REGISTRY" 2>/dev/null || true
chmod 644 "$REGISTRY" 2>/dev/null || true

# 데몬이 뜨면서 만든 파일까지 포함해 권한을 한 번 더 맞추고, 계정을 바꿔 가며 실제로 확인한다
echo "== 권한 확인"
PERMS_OK=1
converge_owner_acl "$HOME_DIR" "$DAEMON_DIR" "$OWNER" || PERMS_OK=0
verify_isolation || PERMS_OK=0

echo ""
if [ "$PERMS_OK" != "1" ]; then
  echo "✗ ${USERNAME} 프로비저닝은 끝났지만 권한 확인이 실패했습니다 — 위 ✗ 항목을 고친 뒤"
  echo "  sudo $0 --perms-only ${USERNAME}  로 다시 확인하세요"
  exit 1
fi
echo "✓ ${USERNAME} 프로비저닝 완료"
echo "  - 데몬: launchctl print system/${LABEL} 로 상태 확인"
echo "  - 남은 수동 단계: 유저 클로드 구독 로그인 →  sudo -u ${OSUSER} -H claude  후 /login"
echo "  - 문서탭: https://${USERNAME}.peter-voice.site (데몬이 DNS 라우트 자동 등록)"
