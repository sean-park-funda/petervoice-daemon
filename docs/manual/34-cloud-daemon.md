# 34. 클라우드 데몬 (멀티테넌트)

> 2026-07-23 도입. 계획 원문: peter-voice 프로젝트 `docs/plans/2026-07-23-cloud-first-signup.md`

## 개요

가입하면 누구나 즉시 쓰는 **클라우드 기반 피터보이스**의 실행 인프라.
공용 호스트 1대에서 데몬 프로세스 1개(`cloud_daemon.py`)가 `daemon_target=cloud` 유저 전원을 서비스한다.
유저는 웹 설정 없이 채팅에서 `클로드 로그인`(또는 `재로그인` 등, 공백·대소문자 무시) 만 입력하면 본인 클로드 구독으로 AI 비서가 활성화된다. `로그인`·`연결`·`인증` 한 단어는 아직 연결 전이거나, 로그인 링크를 보낸 뒤거나, 방금 「로그인이 만료됐어요」를 받았을 때만 로그인 요청으로 읽는다 — 연결된 유저에게는 평소 대화다(2027-01-02).

## 유저 모델

`users.daemon_target` 이 유저 종류의 단일 진실:

| 값 | 의미 | 데몬 위치 |
|----|------|----------|
| `cloud` (가입 기본) | 클라우드 유저 | 공용 호스트 multi 데몬 |
| `self` | 맥미니 프로비저닝 완료 | 본인 맥 (기존 claude_daemon.py, 무변경) |
| `none` | 독립(웹+DB 자체 서빙) / 시스템 | 본인 인프라 |

- `user_type`(lite/full)은 은퇴 수순 — 라우팅/분류에 쓰지 말 것
- 자체호스팅 승인(approve-user) 시 `cloud→self` 자동 전환 (이중응답 방지)
- "라이트 유저" 개념은 폐지 — 클로드 미연결 클라우드 유저가 같은 역할 (초대 프로젝트 대화만 가능)

## 인프라

- **호스트**: Lightsail `petervoice-golden-snapshot-ubuntu` (3.36.88.139) 재활용
- **서비스**: `pv-cloud.service` (데몬), `pv-portal.service` (docs 포탈, home-portal.js 클라우드 모드 --port 8899)
- **설정**: `/etc/pv-cloud/config.json` — api_url, host_key, users_root, max_concurrent, isolate_users
- **유저 디렉토리**: `/srv/pv/users/<id>/` — `claude/`(클로드 토큰, 700), `workspace/<project>/docs/`
- **세션 상태**: `/srv/pv/state/<id>.json` (데몬 소유, 프로젝트별 --resume 세션ID)

## 메시지 흐름 (통합 폴링)

1. 데몬이 `GET /api/cloud/poll` (X-Host-Key 인증)을 2~3초 간격 폴링 — **클라우드 유저 전원의 pending 을 요청 1개로**
2. 서버는 셀프 유저와 동일한 클레임(markMessagesFetched) 적용 → 이중 소비 방지
3. 유저 로스터(`GET /api/cloud/roster`)로 user_id↔api_key 매핑 (60초 갱신, 미스 시 즉시 재동기화)
4. 응답/처리마킹/heartbeat 는 해당 유저의 api_key 로 기존 `/api/bot/*` 호출

푸시(webhook)는 채택하지 않음 — 보정 폴링이 어차피 필요해 이중관리가 되기 때문. 유저 수와 무관하게 폴링 부하는 요청 1개/2~3초.

## 유저 격리 (보안)

- 유저별 unix 계정 `pv<id>` 를 첫 메시지 때 자동 생성, 홈 700
- claude 실행/로그인은 `sudo -u pv<id>` 강등 — 파일시스템 권한으로 교차 접근 차단
- sudoers: `/etc/sudoers.d/pv-cloud` (useradd/chown/mkdir/install/setfacl + pvusers 강등 env/claude, SETENV, runcwd)
- **시크릿 주입**: 턴마다 해당 유저 api_key 로 `/api/secrets?raw=true` 조회(60초 캐시) → `sudo --preserve-env=<이름들>` 로 env 전달. **값은 argv 에 절대 노출 금지** (/proc cmdline 교차 열람 방지)
- **ACL**: workspace 에 `u:ubuntu:rwx` — 포탈/데몬(ubuntu)과 claude(pv<id>)가 모두 접근, 다른 pv 유저는 차단. claude 토큰 폴더는 ubuntu 도 접근 불가
- 스킬: `/srv/pv/shared/skills` (레포 skills/ 복사본) → 유저 `claude/skills` 심링크

## 클로드 로그인 (온보딩 = 재로그인)

- 미연결 유저의 메시지 → "클로드 로그인 필요" 안내 응답
- 로그인 트리거 입력 → `claude auth login --claudeai` 를 pty 로 실행, **완전한 OAuth URL**(redirect_uri 포함 ~450자)을 캡처해 채팅으로 전달
  - ⚠️ `setup-token` 은 redirect_uri 없는 불완전 URL — 쓰지 말 것. URL 이 잘리지 않게 출력 종료+redirect_uri 포함 확인 후 전송
- 유저가 코드 붙여넣기 → pty 주입 → 성공 시 자격증명이 유저 claude/ 에 저장
- 연결 여부는 컬럼화하지 않음 — 데몬이 실행 시점에 감지 (신규 온보딩 = 토큰만료 재로그인과 동일 플로우)

## 문서탭 (docs)

```
브라우저 → 웹 /api/cloud/portal/[...] (세션 인증 + dir=본인 workspace 접두사 강제)
        → 호스트 pv-portal:8899 (home-portal.js PV_CLOUD_MODE, host_key, /api/docs* 화이트리스트)
        → /srv/pv/users/<id>/workspace/<project>/docs
```

- `/api/portal/token` 이 클라우드 유저에게 `tunnelUrl="/api/cloud/portal"` 반환 → 기존 문서탭 코드가 그대로 동작
- 클라우드 유저 `projects.directory` = `/srv/pv/users/<id>/workspace/<project>`
- 방화벽: 8899는 웹 박스 IP(54.116.190.85)만 허용

## 상시 운영 (2026-09-17~, 유저별 순차 전환)

클라우드는 요금제와 무관하게 **상시 서버 운영이 기본**이다 (Sean 결정). 옛 방식(턴마다 systemd 임시 유닛)은 턴이 끝나면
프로세스를 전부 정리해 서버·터널을 둘 수 없었다. 전환된 유저는 유저당 podman 컨테이너가 상시 유지된다.

- 전환 대상: 호스트 config `container.users` (공용 호스트 순차 전환 중)
- 세션 보존: 홈을 컨테이너 안에서도 호스트와 같은 경로(`/srv/pv/users/<id>`)로 본다(`same_path`) — 옛 방식에서 쓰던 대화 세션이 그대로 이어진다
- 메모리: 동시 턴 + 상시 서버 + 브라우저 **합계** 한도 = 티어 `containerMemoryMb` (베이직 2GB / 프로 6GB / MAX 8GB),
  유저 컨테이너 전체는 12GB 가드(`pv-users.slice`)
- 유저 도구 (컨테이너 안):
  - `pv-service add <이름> --cwd <폴더> -- <명령>` — 상시 서비스. 데몬이 기동 시와 5분마다 `pv-service up` 으로 되살린다
  - `pv-tunnel route <이름> <포트>` — 유저 터널 `pv-<아이디>` 를 만들고 연결기를 서비스로 등록, `<아이디>-<이름>.peter-voice.site` 공개
- 격리: 컨테이너 간 트래픽 차단(브리지 iptables DROP), 방치된 agent-browser 크롬은 리퍼가 매시간 정리
- 설계·검증: `docs/plans/2026-09-17-cloud-always-on-containers.md`

## Claude 계정 한도 · 사용량 보고 (2026-10-21 이식)

맥 데몬 `daemon/limits.py` 의 장치를 `cloud_daemon.py` 에 옮겼다 (이식 전 실측: 공용 호스트 저널 9/22~10/20 실패 턴 12건 중 11건이 한도 문구였는데 전부 "(처리 중 오류가 발생했어요)" 로 나갔고, 쿨다운이 없어 같은 유저가 1시간에 11번 헛스폰했다).

- **감지**: `_parse_turn_result` 의 세 분기(exit≠0 · exit 0 + `is_error` · json 폴백) 모두에서 `detect_usage_limit` — 정규식은 limits.py 와 같다(`hit your <x> limit` = 세션/주간, `reached your <model> limit` = 모델별).
- **안내**: 첫 문장은 맥과 같은 고정 앞머리 `⏸ Claude 계정 세션 한도에 도달` (모델별은 `⚠️ <모델> 모델 사용 한도에 도달`). 리셋 시각은 CLI 가 찍은 시간대(`(UTC)`·`(Asia/Seoul)`, 없으면 UTC)로 읽어 **KST** 로 보여준다. 호스트가 UTC 라 주간 한도는 `resets Sep 29, 3am (UTC)` 처럼 날짜가 붙는다.
- **쿨다운**: **유저 단위**(`_limit_cooldowns[user_id]`) — 한 데몬이 여러 사람을 돌리므로 맥처럼 데몬 전체를 멈추지 않는다. 세션/주간 한도만 건다(모델별은 안내만, 폴백 모델 재시도 없음). 리셋 시각까지(기본 30분, 상한 6시간), 10분마다 1회 진짜로 찔러보는 카나리아, 정상 완료·재로그인(계정 이메일 변경)·`/usage` 조회가 세션·주간 모두 90% 미만이면 즉시 해제. 쿨다운 중 메시지는 CLI 를 띄우지 않고 `⏸ Claude 계정 사용 한도에 걸려 있습니다 — …` 로 답한다.
- **턴 집계**: 상태 `limited` 는 `record_turn` 을 타지 않는다(auth 실패와 같은 미소비).
- **사용량 보고**: 턴 끝에 맥 `claude_runner.py` 와 같은 필드로 `POST /api/usage` (유저 api_key, 백그라운드) — stream-json 의 assistant `message.model` 과 result `usage` 에서 읽는다. `token_usage` 는 턴 한도 집계와 무관하고 웹 `/api/usage` GET(사용량 화면)만 읽는다.
- 로그: `[limits] user=N … 계정 한도 감지/쿨다운 시작/해제`, `[usage] report failed` (저널 `journalctl -u pv-cloud`).

## 운영

- 상태 확인: /admin → 프로비저닝 탭 → "클라우드 데몬" 카드 (heartbeat 기반 생존 판정)

## 반복 작업(HeartBeat)은 아직 실행되지 않는다 (2026-10-31 기준)
`cloud_daemon.py` 에는 맥 데몬의 `daemon/heartbeat.py` 에 해당하는 실행기가 없다. 유저·에이전트가 `POST /api/tasks` 로 등록하면 행은 생기지만
깨우는 주체가 없어 `next_run_at` 이 그대로 멈춘다(박스 DB 10/31: 클라우드 유저 작업 9건 run_count 합 0). 그래서
- 환경 프롬프트 3종(컨테이너·공유·전용 서버)이 에이전트에게 「클라우드에서는 반복 작업이 아직 실행되지 않는다. 필요하면 Claude 앱의 예약 작업을 안내하거나 설치형을 안내한다」고 지시하고,
- 웹 `POST /api/tasks` 는 공용 클라우드 유저에게 `notice: "등록됨 — 실행은 설치형에서만 됩니다…"` 를 함께 돌려주며,
- `/pricing`·`llms.txt` 의 「자동화 N개」는 등록 상한으로만 적혀 있다(「설치형에서 실행 — 클라우드 실행은 준비 중」).
실행기를 넣으면 위 세 곳을 같이 되돌린다. 출처: petervoice-biz 문구 정정 묶음 B-3(10/15 판정), peter-voice 2026-10-31 반영.

## 연결 단계 안내문의 고정 앞머리 (2026-10-31)
클로드 연결 단계의 봇 안내는 petervoice-biz `scripts/traffic_digest.py` 가 **첫 문장(앞머리)** 으로 건수를 센다. 바꾸면 집계가 끊기므로 상수로 떼어 두었다:
`NEED_LOGIN_MESSAGE`(아직 클로드(Claude) 계정이 연결되지 않아…) · 링크 메시지 「아래 링크를 열어 클로드 계정으로 로그인한…」(GATE) · 성공 「✅ 클로드 계정이 연결됐어요」 ·
갈래 A `LOGIN_NOT_CODE_HEAD` 「코드가 아닌 것 같아요.」(링크 뒤 코드 모양이 아닌 답) · 갈래 B `LOGIN_LINK_EXPIRED_HEAD` 「링크 유효시간이 지났어요.」(세션 없음/만료인데 코드 모양) ·
`CONSULT_ACK_HEAD` 「상담 요청을 접수했어요.」('상담' → 헬프데스크 help 티켓 1건/유저). 앞머리를 바꿔야 하면 biz 에 한 줄 통보한다.
- 호스트 SSH: `ssh -i ~/.claude-daemon/cloudhost/lightsail-default.pem ubuntu@3.36.88.139`
- 로그: `sudo journalctl -u pv-cloud.service -f` / `pv-portal.service`
- 배포: 데몬 레포 push → 호스트에서 `git pull` + `sudo systemctl restart pv-cloud.service pv-portal.service` (AutoUpdater 미적용 호스트)
- host_key: 웹 박스 `.env.local` 의 `CLOUD_HOST_KEY` = 호스트 config.json 의 `host_key` (로컬 백업: `~/.claude-daemon/cloudhost/host_key.txt`)
- 골든 스냅샷 원본 백업: `golden-backup-before-cloudhost-20260723`

## 미완 항목

- 유저 삭제/셀프 전환 시 pv<id> 계정·파일 회수 (현재 무해하게 잔존)
- 스킬 마켓의 유저별 설치 스킬 동기화 (현재 번들 스킬만 공유)
- 채팅 인라인 로그인 카드 UI (현재는 대화형 안내로 충분히 동작)
