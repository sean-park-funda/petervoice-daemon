#!/bin/bash
# pv-tenant-ctl.sh — 테넌트 데몬 제어/제거 (공유 맥미니 호스트용)
#
# 사용: sudo ./pv-tenant-ctl.sh <username> <status|start|stop|restart|remove> [--with-volume] [--with-account]
#   status  : 데몬·마운트·디스크·로그 요약
#   remove  : 데몬 정지 + LaunchDaemon 제거 + 레지스트리 삭제 (홈 데이터는 그대로 남긴다)
#             --with-volume  : 쿼터 볼륨까지 삭제 (되돌릴 수 없음)
#             --with-account : macOS 계정까지 삭제 (되돌릴 수 없음)
set -euo pipefail
export PATH=/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin

USERNAME="${1:?usage: sudo ./pv-tenant-ctl.sh <username> <status|start|stop|restart|remove> [--with-volume] [--with-account]}"
ACTION="${2:?action required}"
shift 2 || true
WITH_VOLUME=0; WITH_ACCOUNT=0
for a in "$@"; do
  [ "$a" = "--with-volume" ] && WITH_VOLUME=1
  [ "$a" = "--with-account" ] && WITH_ACCOUNT=1
done

OSUSER="pv-${USERNAME}"
HOME_DIR="/Users/${OSUSER}"
LABEL="com.petervoice.daemon-${USERNAME}"
PLIST="/Library/LaunchDaemons/${LABEL}.plist"
REGISTRY="/Users/Shared/petervoice/portal-users.json"
[ "$(id -u)" = "0" ] || { echo "sudo 로 실행하세요"; exit 1; }

case "$ACTION" in
  status)
    echo "== ${USERNAME} (${OSUSER})"
    launchctl print "system/${LABEL}" 2>/dev/null | grep -E "^\s*(state|pid|last exit code) " || echo "   LaunchDaemon 미등록"
    ps -u "$OSUSER" -o pid=,etime=,%cpu=,rss=,command= 2>/dev/null | grep claude_daemon || echo "   데몬 프로세스 없음"
    mount | grep " on ${HOME_DIR} " || echo "   쿼터 볼륨 미마운트"
    df -h "$HOME_DIR" 2>/dev/null | tail -1
    tail -3 "${HOME_DIR}/.claude-daemon/daemon.log" 2>/dev/null || true
    ;;
  start)   launchctl bootstrap system "$PLIST"; echo "started" ;;
  stop)    launchctl bootout "system/${LABEL}" 2>/dev/null || true; echo "stopped" ;;
  restart) launchctl kickstart -k "system/${LABEL}"; echo "restarted" ;;
  remove)
    echo "== 1. 데몬 정지·제거"
    launchctl bootout "system/${LABEL}" 2>/dev/null || true
    [ -f "$PLIST" ] && mv -f "$PLIST" "${PLIST}.removed-$(date +%Y%m%d%H%M)"
    echo "== 2. 포탈 레지스트리에서 삭제"
    python3 - << PYEOF
import json, os
p = "${REGISTRY}"
if os.path.exists(p):
    reg = json.load(open(p))
    reg.pop("${USERNAME}", None)
    json.dump(reg, open(p, "w"), indent=2, ensure_ascii=False)
    print("   남은 테넌트:", list(reg.keys()))
PYEOF
    if [ "$WITH_VOLUME" = "1" ]; then
      echo "== 3. 쿼터 볼륨 삭제 (되돌릴 수 없음)"
      diskutil unmount force "$HOME_DIR" 2>/dev/null || true
      diskutil apfs deleteVolume "PV-${USERNAME}" || echo "   볼륨 삭제 실패(수동 확인)"
    else
      echo "== 3. 홈/볼륨은 그대로 둠 (--with-volume 없음)"
    fi
    if [ "$WITH_ACCOUNT" = "1" ]; then
      echo "== 4. macOS 계정 삭제 (되돌릴 수 없음)"
      sysadminctl -deleteUser "$OSUSER" -keepHome 2>/dev/null || dscl . -delete "/Users/${OSUSER}" || true
    fi
    echo "✓ ${USERNAME} 제거 완료"
    ;;
  *) echo "알 수 없는 action: $ACTION"; exit 1 ;;
esac
