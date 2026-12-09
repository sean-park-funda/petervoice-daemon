#!/bin/bash
# test_provision_perms.sh — provision-macuser.sh 의 주인 계정 ACL 규칙 회귀 시험 (root 불필요, macOS 전용)
#
# 사용: bash scripts/test_provision_perms.sh
# 임시 폴더에 「옛 넓은 ACL」이 걸린 가짜 테넌트 홈을 만들고 converge_owner_acl 을 돌린 뒤,
# 주인 계정 ACL 이 포털이 읽는 것(홈 통과 · config.json · 프로젝트 폴더)에만 남는지 본다.
# 실제 스크립트에서 함수 본문을 그대로 뽑아 쓰므로, 누가 ACL 을 다시 넓히면 여기서 걸린다.
# (2026-12-09 KI-158: 홈 전체 상속 ACL 때문에 600 파일까지 주인 계정에 읽혔다)
set -uo pipefail
[ "$(uname)" = "Darwin" ] || { echo "skip: macOS 전용"; exit 0; }
SELF_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="$SELF_DIR/provision-macuser.sh"
P="${PV_TEST_PRINCIPAL:-daemon}"      # ACL 을 받을 '주인 계정' 역할 — 어느 맥에나 있는 계정이면 된다
id "$P" >/dev/null 2>&1 || { echo "skip: 계정 $P 없음"; exit 0; }

FN="$(sed -n '/^converge_owner_acl() {$/,/^}$/p' "$SRC")"
[ -n "$FN" ] || { echo "FAIL: converge_owner_acl 을 $SRC 에서 찾지 못함"; exit 1; }
tchmod() { /bin/chmod "$@"; }         # 시험에서는 내가 파일 주인이다
tsh()    { /bin/sh -c "$1" sh "${@:2}"; }
eval "$FN"

T="$(mktemp -d /tmp/pv-perms-test.XXXXXX)"
trap 'rm -rf "$T"' EXIT
H="$T/home"; D="$H/.claude-daemon"
mkdir -p "$D/projects/p1/docs" "$D/prompts" "$H/.claude" "$H/Library" "$H/workspace/w1/docs" "$H/Projects/q1/docs" "$H/share"
echo w > "$H/workspace/w1/docs/w.md"; chmod 600 "$H/workspace/w1/docs/w.md"   # 모드가 조여 있어도 ACL 로 읽혀야 한다
echo q > "$H/Projects/q1/docs/q.md"; echo o > "$H/share/o.txt"
echo k > "$D/config.json"; chmod 600 "$D/config.json"
# 옛 스크립트가 하던 것: 홈에 상속 ACL, .claude-daemon 에 -R
BROAD="user:$P allow list,search,read,readattr,readextattr,file_inherit,directory_inherit"
/bin/chmod +a "$BROAD" "$H"
/bin/chmod -R +a "$BROAD" "$D"
echo s > "$D/.env.secrets"; chmod 644 "$D/.env.secrets"      # 일부러 느슨하게 — 600 으로 조여지는지 본다
echo c > "$H/.claude.json"; chmod 600 "$H/.claude.json"       # 상속으로 읽기 ACL 을 받은 600 파일
echo l > "$D/daemon.log"
echo d > "$D/projects/p1/docs/a.md"
chmod 700 "$H"

fail=0
acl() { /bin/ls -lde "$1" | tail -n +2 | grep "user:$P" | sed 's/^ *[0-9]*: //' | sort | tr '\n' '|'; }
expect() {  # <설명> <경로> <기대 ACL(정렬, | 구분)>
  local got; got="$(acl "$2")"
  if [ "$got" = "$3" ]; then echo "  ok   $1"; else echo "  FAIL $1"; echo "       기대: $3"; echo "       실제: $got"; fail=1; fi
}
# 프로젝트 문서: 읽기 항목이 하나 이상 있고(직접 붙인 것·물려받은 것 모두 인정) 그보다 넓은 항목은 없어야 한다.
# 옛 넓은 ACL 에서 넘어온 테넌트는 물려받은 항목과 새로 붙인 항목이 같이 남는다 — 권한은 같다.
expect_read() {  # <설명> <경로>
  local got; got="$(acl "$2")"
  if printf '%s' "$got" | grep -Eq "^(user:$P (inherited )?allow read,execute,readattr,readextattr\\|)+\$"; then echo "  ok   $1"
  else echo "  FAIL $1"; echo "       실제: $got"; fail=1; fi
}
check_all() {
  expect "홈: 통과만"                       "$H"                         "user:$P allow search|"
  expect ".claude-daemon: 통과 + 새 파일 읽기 상속" "$D"                  "user:$P allow list,file_inherit,only_inherit|user:$P allow search|"
  expect "config.json: 읽기"                "$D/config.json"             "user:$P allow read|"
  expect ".env.secrets: ACL 없음"           "$D/.env.secrets"            ""
  expect "daemon.log: ACL 없음"             "$D/daemon.log"              ""
  expect "prompts/: ACL 없음"               "$D/prompts"                 ""
  expect "~/.claude.json: ACL 없음"         "$H/.claude.json"            ""
  expect "~/.claude/: ACL 없음"             "$H/.claude"                 ""
  expect "~/Library/: ACL 없음"             "$H/Library"                 ""
  expect "projects/: 읽기 + 상속"           "$D/projects"                "user:$P allow list,search,readattr,readextattr,file_inherit,directory_inherit|"
  expect_read "projects 문서: 읽기"         "$D/projects/p1/docs/a.md"
  expect_read "~/workspace 문서(600): 읽기" "$H/workspace/w1/docs/w.md"
  expect_read "~/Projects 문서: 읽기"       "$H/Projects/q1/docs/q.md"
  expect "그 밖의 폴더(~/share): ACL 없음"  "$H/share"                   ""
  expect "그 밖의 폴더의 파일: ACL 없음"    "$H/share/o.txt"             ""
}

echo "== 1회차"
converge_owner_acl "$H" "$D" "$P"; check_all
[ "$(stat -f '%Lp' "$D/.env.secrets")" = "600" ] && echo "  ok   .env.secrets 600" || { echo "  FAIL .env.secrets 모드 $(stat -f '%Lp' "$D/.env.secrets")"; fail=1; }
echo "== 2회차 (멱등)"
converge_owner_acl "$H" "$D" "$P"; check_all

echo "== 맞춘 뒤 새로 생긴 파일"
python3 - "$D" <<'PY'
import os, sys, tempfile
d = sys.argv[1]
fd, tmp = tempfile.mkstemp(dir=d, prefix=".cfg-"); os.write(fd, b"new"); os.close(fd)
os.replace(tmp, os.path.join(d, "config.json"))          # 임시 파일 → 바꿔치기 (새 inode)
PY
mkdir -p "$D/projects/p2/docs" "$D/sub" "$H/newdir"
echo z > "$D/projects/p2/docs/b.md"; echo x > "$D/sub/deep.txt"; echo h > "$H/newfile"; echo y > "$H/newdir/f"
expect "다시 만들어진 config.json: 읽기(상속)"   "$D/config.json"             "user:$P inherited allow read|"
expect "새 프로젝트 문서: 읽기(상속)"            "$D/projects/p2/docs/b.md"   "user:$P inherited allow read,execute,readattr,readextattr|"
expect ".claude-daemon 하위 폴더: 상속 없음"     "$D/sub"                     ""
expect ".claude-daemon 하위 폴더의 파일: 상속 없음" "$D/sub/deep.txt"          ""
expect "홈에 새 파일: 상속 없음"                 "$H/newfile"                 ""
expect "홈에 새 폴더의 파일: 상속 없음"          "$H/newdir/f"                ""
# 알고 두는 대가: .claude-daemon 바로 아래 새 파일은 600 이어도 읽기를 물려받는다 (config.json 재생성 대비).
# 이 줄이 깨지면 그 대가가 없어진 것이니, 스크립트 주석과 운영 문서의 「남는 한계」도 같이 고친다.
echo n > "$D/new-secret"; chmod 600 "$D/new-secret"
expect "(알고 두는 대가) .claude-daemon 새 600 파일: 읽기(상속)" "$D/new-secret" "user:$P inherited allow read|"

echo "== 3회차 (재생성 뒤 다시 맞춤 → 명시 항목으로 돌아옴)"
converge_owner_acl "$H" "$D" "$P"
expect "config.json: 읽기"                "$D/config.json"             "user:$P allow read|"
expect "홈: 통과만"                       "$H"                         "user:$P allow search|"

# 살아 있는 테넌트에 다시 돌릴 때 포털이 끊기지 않는 구조인지: 재귀 정리(find … chmod -R -a)가
# 홈·.claude-daemon·config.json·프로젝트 폴더를 건너뛰어야 한다. 정리 단계만 따로 돌려 그 자리가 그대로인지 본다.
echo "== 재귀 정리 단계만 다시 (포털이 읽는 자리는 안 건드려야 한다)"
STRIP="$(printf '%s\n' "$FN" | awk '/^  # 3\)/{on=1} on{print}' | sed '$d' | sed '$d')"
[ -n "$STRIP" ] || { echo "  FAIL 3) 단계를 함수에서 찾지 못함"; fail=1; }
( home="$H"; ddir="$D"; owner="$P"
  old="user:${owner} allow read,execute,readattr,readextattr,file_inherit,directory_inherit,only_inherit"
  eval "$STRIP" ) || true
expect "정리 뒤 홈: 통과만"               "$H"                         "user:$P allow search|"
expect "정리 뒤 config.json: 읽기"        "$D/config.json"             "user:$P allow read|"
expect_read "정리 뒤 projects 문서: 읽기" "$D/projects/p1/docs/a.md"
expect_read "정리 뒤 ~/workspace 문서: 읽기" "$H/workspace/w1/docs/w.md"
expect "정리 뒤 새 600 파일: ACL 걷힘"    "$D/new-secret"              ""

# 스크립트에 옛 넓은 ACL 줄이 되살아나지 않았는지
if grep -nE 'chmod (-R )?\+a .*directory_inherit.*"\$(HOME_DIR|DAEMON_DIR)"' "$SELF_DIR/provision-macuser.sh" "$SELF_DIR/pv-import-home.sh" 2>/dev/null; then
  echo "  FAIL 홈/.claude-daemon 전체에 상속 ACL 을 거는 줄이 있습니다"; fail=1
else
  echo "  ok   홈/.claude-daemon 전체 상속 ACL 줄 없음"
fi
if grep -n 'chmod 750 "\$HOME_DIR"' "$SELF_DIR/provision-macuser.sh"; then echo "  FAIL 테넌트 홈 750"; fail=1; else echo "  ok   테넌트 홈 750 줄 없음"; fi

[ "$fail" = "0" ] && echo "PASS" || { echo "FAILED"; exit 1; }
