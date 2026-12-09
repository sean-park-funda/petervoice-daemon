#!/bin/bash
# pv-import-home.sh — 다른 머신에서 뽑아온 테넌트 홈 데이터를 이 호스트의 테넌트 홈에 넣는다.
#
# 사용: sudo ./pv-import-home.sh <username> <tarball>
#   tarball : `.claude-daemon/...` 상대경로로 말아둔 tgz
#             (원본에서: tar -czf out.tgz -C /Users/pv-<u> .claude-daemon)
#
# config.json 은 **가져오지 않는다.** 머신마다 공유 터널 ID 가 달라서
# 덮어쓰면 문서탭이 옛 머신 터널로 붙는다 (프로비저닝이 만든 것을 그대로 쓴다).
set -euo pipefail
export PATH=/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin

USERNAME="${1:?usage: sudo ./pv-import-home.sh <username> <tarball>}"
TARBALL="${2:?tarball required}"
OSUSER="pv-${USERNAME}"
HOME_DIR="/Users/${OSUSER}"
DAEMON_DIR="${HOME_DIR}/.claude-daemon"
OWNER="${SUDO_USER:?run with sudo}"
LABEL="com.petervoice.daemon-${USERNAME}"

[ "$(id -u)" = "0" ] || { echo "sudo 로 실행하세요"; exit 1; }
id "$OSUSER" >/dev/null 2>&1 || { echo "${OSUSER} 계정이 없습니다 — 먼저 provision-macuser.sh"; exit 1; }
[ -f "$TARBALL" ] || { echo "tarball 없음: $TARBALL"; exit 1; }
mount | grep -q " on ${HOME_DIR} " || echo "⚠ ${HOME_DIR} 에 쿼터 볼륨이 안 붙어 있습니다 (계속 진행)"

echo "== 1. 데몬 정지 (${LABEL})"
launchctl bootout "system/${LABEL}" 2>/dev/null || true

echo "== 2. 기존 데이터 백업"
if [ -d "$DAEMON_DIR/projects" ]; then
  BAK="${DAEMON_DIR}.pre-import-$(date +%Y%m%d%H%M)"
  cp -a "$DAEMON_DIR" "$BAK"
  echo "   → $BAK"
fi

echo "== 3. 전개 (config.json·로그 제외)"
mkdir -p "$HOME_DIR"
tar -xzf "$TARBALL" -C "$HOME_DIR" \
  --exclude='.claude-daemon/config.json' \
  --exclude='*.log' --exclude='*.pid'
chown -R "$OSUSER:staff" "$DAEMON_DIR"

echo "== 4. 권한 다시 맞춤 (홈 700 · 주인 ${OWNER} 계정 ACL 은 포털이 읽는 것만)"
# 가져온 파일에는 ACL 이 없다(+a 상속은 '이후 생성' 파일에만 붙는다). 권한 규칙은 provision-macuser.sh 한 곳에만 둔다 —
# 여기서 .claude-daemon 전체에 읽기 ACL 을 다시 걸면 .env.secrets 까지 주인 계정에 읽힌다 (2026-12-09 KI-158)
"$(cd "$(dirname "$0")" && pwd)/provision-macuser.sh" --perms-only "$USERNAME"

echo "== 5. 데몬 기동"
launchctl bootstrap system "/Library/LaunchDaemons/${LABEL}.plist"
sleep 6
tail -3 "${DAEMON_DIR}/daemon.log" 2>/dev/null || echo "   (로그 아직 없음)"

echo ""
echo "✓ ${USERNAME} 홈 데이터 이관 완료"
echo "  남은 수동 1단계: 클로드 구독 로그인 — sudo -u ${OSUSER} -H /opt/homebrew/bin/claude setup-token"
