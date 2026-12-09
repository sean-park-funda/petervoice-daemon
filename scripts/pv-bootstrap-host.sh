#!/bin/bash
# pv-bootstrap-host.sh — 공유 맥미니(멀티테넌트 호스트) 1회 부트스트랩.
#
# 사용: sudo bash ~/pv-staging/pv-bootstrap-host.sh [admin_user]
#   admin_user : 이 머신의 소유자 계정(기본 SUDO_USER). 포탈·터널을 공유하고,
#                이후 프로비저닝을 비밀번호 없이 실행할 주체가 된다.
#
# 하는 일 (전부 멱등):
#   1. /Users/Shared/petervoice 생성 + 공유 데몬 체크아웃 배치 (스테이징 tgz 에서)
#   2. 프로비저닝 스크립트를 /usr/local/lib/petervoice 로 설치 (root 소유)
#   3. sudoers NOPASSWD 위임 (admin_user → 그 스크립트들만)
#   4. 부팅 마운트 LaunchDaemon(com.petervoice.mount-homes) 설치
#   5. 소유자 config 의 cloudflare_tunnel_id 확인 (테넌트가 공유할 터널)
#
# 이 한 줄이 끝나면 테넌트 추가는 비밀번호 없이:
#   sudo /usr/local/lib/petervoice/provision-macuser.sh <username> <api_key> [quota_gb]
set -euo pipefail
export PATH=/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin

ADMIN="${1:-${SUDO_USER:-}}"
SHARED_DIR="/Users/Shared/petervoice"
REPO_DIR="${SHARED_DIR}/peter-voice-daemon"
LIB_DIR="/usr/local/lib/petervoice"
STAGE_TGZ="/Users/${ADMIN}/pv-staging/peter-voice-daemon.tgz"

[ "$(uname)" = "Darwin" ] || { echo "macOS only"; exit 1; }
[ "$(id -u)" = "0" ] || { echo "sudo 로 실행하세요"; exit 1; }
[ -n "$ADMIN" ] && id "$ADMIN" >/dev/null 2>&1 || { echo "admin_user 확인 실패: '${ADMIN}'"; exit 1; }

echo "== [1/5] 공유 디렉토리 + 데몬 체크아웃"
mkdir -p "$SHARED_DIR"
if [ -d "$REPO_DIR/scripts" ]; then
  echo "   이미 있음 — skip ($REPO_DIR)"
elif [ -f "$STAGE_TGZ" ]; then
  tar -xzf "$STAGE_TGZ" -C "$SHARED_DIR"
  [ -d "$REPO_DIR/scripts" ] || { echo "   tgz 안에 peter-voice-daemon/scripts 가 없습니다"; exit 1; }
  echo "   배치 완료: $REPO_DIR"
else
  echo "   ⚠ 체크아웃도 스테이징 tgz($STAGE_TGZ)도 없습니다"; exit 1
fi
chown -R "$ADMIN:staff" "$REPO_DIR"

echo "== [2/5] 스크립트 설치 → ${LIB_DIR}"
mkdir -p "$LIB_DIR"
for f in provision-macuser.sh pv-mount-homes.sh pv-sync-scripts.sh pv-import-home.sh pv-tenant-ctl.sh; do
  [ -f "$REPO_DIR/scripts/$f" ] && install -m 755 -o root -g wheel "$REPO_DIR/scripts/$f" "$LIB_DIR/$f"
done
echo "   installed: $(ls "$LIB_DIR" | tr '\n' ' ')"

echo "== [3/5] sudoers NOPASSWD 위임 (${ADMIN})"
# 주의: 아래 스크립트들은 root 로 임의 테넌트를 만들고 지울 수 있다 = 사실상 root 위임.
# 이 머신을 피터보이스 공유 호스트로 쓰겠다는 운영자 결정이 전제다.
TMP_SUDO=$(mktemp)
cat > "$TMP_SUDO" << SUDOERS
${ADMIN} ALL=(ALL) NOPASSWD: ${LIB_DIR}/provision-macuser.sh, ${LIB_DIR}/pv-mount-homes.sh, ${LIB_DIR}/pv-sync-scripts.sh, ${LIB_DIR}/pv-import-home.sh, ${LIB_DIR}/pv-tenant-ctl.sh
SUDOERS
visudo -cf "$TMP_SUDO" >/dev/null || { echo "   sudoers 문법 오류 — 중단"; rm -f "$TMP_SUDO"; exit 1; }
install -m 440 -o root -g wheel "$TMP_SUDO" /etc/sudoers.d/petervoice-provision
rm -f "$TMP_SUDO"
visudo -c | tail -1

echo "== [4/5] 부팅 마운트 LaunchDaemon"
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
  chown root:wheel "$MOUNTD"; chmod 644 "$MOUNTD"
  launchctl bootstrap system "$MOUNTD" 2>/dev/null || true
  echo "   설치·기동"
else
  echo "   이미 있음 — skip"
fi

echo "== [5/6] 공유 체크아웃 venv (테넌트 데몬 실행 환경)"
# 고객 맥마다 파이썬 설치가 다르다(박태준 맥엔 /opt/homebrew/bin/python3 가 없고 python3.12 뿐).
# 테넌트 데몬이 소유자 환경에 기대지 않도록 공유 체크아웃 전용 venv 를 만든다.
VENV="${REPO_DIR}/.venv"
if [ -x "${VENV}/bin/python" ] && "${VENV}/bin/python" -c "import requests" >/dev/null 2>&1; then
  echo "   이미 있음 — skip ($(${VENV}/bin/python --version))"
else
  BASEPY=""
  for cand in /opt/homebrew/bin/python3 /opt/homebrew/bin/python3.14 /opt/homebrew/bin/python3.13 \
              /opt/homebrew/bin/python3.12 /usr/local/bin/python3 /usr/bin/python3; do
    [ -x "$cand" ] && { BASEPY="$cand"; break; }
  done
  [ -n "$BASEPY" ] || { echo "   파이썬을 찾지 못했습니다"; exit 1; }
  echo "   base: ${BASEPY} ($($BASEPY --version))"
  sudo -u "$ADMIN" "$BASEPY" -m venv "$VENV"
  sudo -u "$ADMIN" "${VENV}/bin/pip" install -q --upgrade pip
  sudo -u "$ADMIN" "${VENV}/bin/pip" install -q -r "${REPO_DIR}/requirements.txt"
  "${VENV}/bin/python" -c "import requests" || { echo "   의존성 설치 실패"; exit 1; }
  echo "   venv 준비 완료"
fi
# 테넌트(다른 OS 계정)가 실행만 할 수 있게 — 쓰기는 소유자/root 만
chmod -R a+rX "$VENV" 2>/dev/null || true

echo "== [6/6] 소유자 터널 확인"
OWNER_TUNNEL=$(python3 -c "import json;print(json.load(open('/Users/${ADMIN}/.claude-daemon/config.json')).get('cloudflare_tunnel_id',''))" 2>/dev/null || true)
[ -n "$OWNER_TUNNEL" ] || { echo "   ⚠ /Users/${ADMIN}/.claude-daemon/config.json 에 cloudflare_tunnel_id 가 없습니다 (테넌트 문서탭이 안 붙는다)"; exit 1; }
echo "   공유 터널: ${OWNER_TUNNEL}"

# /Users/Shared 는 기본이 전원 쓰기 가능 — 레지스트리 조작(타 유저 홈 탈취) 차단
chown root:wheel "$SHARED_DIR"; chmod 755 "$SHARED_DIR"

echo ""
echo "✓ 부트스트랩 완료 (admin=${ADMIN})"
echo "  다음: sudo ${LIB_DIR}/provision-macuser.sh <username> <api_key> [quota_gb]"
echo "  포탈은 레지스트리 파일이 생긴 뒤 재시작해야 멀티모드로 전환된다:"
echo "    launchctl kickstart -k gui/\$(id -u ${ADMIN})/com.petervoice.home-portal"
