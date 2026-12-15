# 12. 하트비트 (자율 반복 작업)

## 개요

프로젝트별로 반복 작업을 등록하면 데몬이 정해진 인터벌마다 해당 프로젝트의 Claude 봇에게 "할 일 확인"을 지시하는 시스템.
데몬은 타이머 역할만 하고, 작업 판단과 실행은 Claude 봇이 담당.

## 아키텍처

```
유저: "자율적으로 돌려"
  ↓ Claude 봇
1. docs/HEARTBEAT.md 작성 (작업 체크리스트)
2. POST /api/tasks (태스크 등록)
  ↓
HeartbeatThread (데몬, 매 60초 체크)
  ↓ due 태스크 발견
"[heartbeat] HEARTBEAT.md를 확인하고 할 일이 있으면 처리해줘"
  → messages 테이블에 주입 (inject_system_message)
  ↓ Worker가 폴링
Claude Code CLI 실행
  ↓ HEARTBEAT.md 읽고 다음 미완료 항목 처리
  ↓ 완료 시 [x] 마킹
  ↓ 전부 완료 → 태스크 status='done'으로 변경
```

## 브랜치 타겟팅 (2026-08-07~)

브랜치 세션도 **자기 앞으로** 하트비트를 등록할 수 있다. 별도 컬럼 없이 `project` 문자열에
`branch:{내부ID}`를 넣는 기존 브랜치 주소 관례를 그대로 쓴다.

- 등록: `POST /api/tasks {"project": "branch:656", "interval_min": 30, "max_runs": 20}`
  - 웹이 **본인 소유·활성 브랜치인지 검증** (아니면 404/400) — 죽은 브랜치로 주입되는 것 방지
  - UNIQUE(user_id, project) 기준으로 `branch:656`은 메인과 별개 값 → **메인+브랜치 동시 등록 가능**
- 체크리스트 파일: 브랜치는 부모와 작업 디렉토리를 공유하므로 파일을 분리한다 →
  `docs/HEARTBEAT-branch-{내부ID}.md` (메인은 기존 `docs/HEARTBEAT.md`)
- 주입 메시지도 해당 파일명을 지시하며, 워커가 `branch:` 프리픽스를 브랜치 세션으로 라우팅한다
- 데몬 `get_project_dir`가 `branch:`/`kanban:`을 부모 프로젝트 디렉토리로 해석한다
  (이전에는 `~/.claude-daemon/projects/branch:N` 빈 디렉토리를 만들어 하트비트가 영구 skip됐다)

## DB 스키마 (tasks 테이블)

| 컬럼 | 타입 | 설명 |
|------|------|------|
| id | uuid | PK |
| user_id | integer | 소유자 |
| project | varchar(50) | 프로젝트 ID |
| interval_min | integer (default 30) | 실행 간격 (분) |
| status | varchar(20) | `active` / `paused` / `done` |
| active_hours | text | `"09:00-23:00"` 또는 NULL |
| next_run_at | timestamptz | 다음 실행 시각 |
| max_runs | integer | 최대 실행 횟수 (NULL = 무제한) |
| run_count | integer (default 0) | 현재까지 실행 횟수 |
| created_at | timestamptz | 생성 시각 |

인덱스:
- `idx_tasks_heartbeat`: (user_id, status, next_run_at) — 폴링 최적화
- `idx_tasks_project_active`: (user_id, project) WHERE status='active' — 프로젝트당 1개 제한

## API

### 사용자 API: `/api/tasks`

인증: 쿠키 또는 API 키

| 메서드 | Body | 설명 |
|--------|------|------|
| GET | ?project=xxx | 태스크 조회 |
| POST | `{project, interval_min?, max_runs?, active_hours?}` | 태스크 생성 (201) |
| PATCH | `{id, status?, interval_min?, max_runs?, active_hours?, next_run_at?}` | 태스크 수정 |
| DELETE | `{id}` | 태스크 삭제 |

에러:
- 400: project 필수값 누락
- 409: 동일 프로젝트에 active 태스크 이미 존재

### 데몬 API: `/api/bot/tasks`

인증: API 키 (verifyApiKey)

| 메서드 | 설명 |
|--------|------|
| GET | due 태스크 조회 (status=active, next_run_at <= now) |
| PATCH | 태스크 갱신 (next_run_at, run_count 등) |

### 프로젝트당 1개 제한

동일 프로젝트에 `status='active'` 태스크는 1개만 허용 (DB UNIQUE 인덱스).

## HeartbeatThread (데몬)

파일: `peter-voice-daemon/scripts/daemon/heartbeat.py`

### 동작 주기

매 60초마다:
1. `status='active'` AND `next_run_at <= now()` 태스크 조회
2. 각 태스크에 대해:
   - **활성 시간 확인**: active_hours 범위 밖이면 스킵 — `next_run_at` 을 **다음 창 시작 시각**으로 미루고 로그 1줄
     (`outside active hours … → skipped, next window MM-DD HH:MM`). 2026-10-21 전에는 로그 없이 돌아가 매 폴링마다 due 로 다시 떴고,
     건너뛴 날이 어디에도 남지 않았다
   - **최대 실행 확인**: run_count >= max_runs이면 `status='done'`
   - **프로젝트 busy 확인**: 이미 작업 중이면 `min(interval_min, 5)`분 연기 (1분 간격이면 1분 뒤 다시 확인 — 긴 단계가 끝난 직후 다음 단계가 뜬다. 2026-10-12 전엔 고정 5분)
   - **직전 주입 확인**: 직전 하트비트 메시지를 워커가 아직 집지 않았으면(동시 처리 슬롯 포화) 1분 연기 — 짧은 간격에서 메시지가 쌓여 연속 실행되는 것을 막는다 (`_previous_wakeup_queued`, 10분 TTL)
   - **메시지 주입**: `inject_system_message(project, msg, prefix="[heartbeat]")`
   - **스케줄 갱신**: `next_run_at = 예정 시각(next_run_at) + interval_min` — 깬 시각이 아니라 **예정 시각 기준**이라 폴링 지연이
     쌓이지 않는다. 이미 지난 칸은 건너뛰고 미래의 첫 칸을 잡는다(밀린 회차를 연달아 돌리지 않음). 하한 1분(폴링 주기 60초).
     (2026-10-21 수정 — 전에는 `now + interval` 이라 일일 태스크가 하루 약 30초씩 밀렸고, 좁은 active_hours 창을 쓰는 태스크는
     창을 넘긴 날 조용히 하루를 건너뛰었다: evolution 05:00–06:00 이 10-19 05:59:26 → 10-20 결번 → 10-21 05:00:55)
   - **카운터 증가**: `run_count += 1` (연기된 회차는 세지 않는다)

### 메시지 주입 (inject_system_message)

```python
POST /api/bot/message
Body: {
    "project": project,
    "text": "[heartbeat] HEARTBEAT.md를 확인하고 할 일이 있으면 처리해줘. 없으면 '할 일 없음'이라고 답해.",
    "type": "user",
    "processed": False
}
```

Worker가 다음 폴링에서 이 메시지를 감지하여 Claude Code CLI 실행.

### 활성 시간 (active_hours)

포맷: `"HH:MM-HH:MM"`

```
"09:00-23:00"  → 오전 9시 ~ 밤 11시
"22:00-06:00"  → 밤 10시 ~ 오전 6시 (야간 작업, 자정 넘김 지원)
```

NULL이면 24시간 활성.

- **저장 시 API 가 검증한다 (2026-11-03)**: `"07-24"`·`"7:30~22"` 같은 약식은 정식(`"07:00-23:59"`·`"07:30-22:00"`)으로 고쳐 저장하고, 못 읽는 값은 400. 끝 `24:00` 은 `23:59` 로 저장한다.
- 데몬(`heartbeat.py parse_active_hours`)도 같은 약식을 읽는다. 그래도 못 읽는 값이 DB 에 있으면(직접 쓴 경우) **24시간 켜짐**으로 돌면서 로그 경고 + 태스크 `warning` 에 「형식 오류」를 적는다 — 전에는 예외를 삼키고 조용히 항상 켜짐이었다(10/31 한 담당이 13개에 `07-24` 를 넣어 밤 정지가 사흘간 효과 0, 11/03 발견).
- 비교는 분 단위 포함: `"07:00-23:59"` 는 23:59:59 까지 창 안. 적용했으면 그날 밤 데몬 로그의 `outside active hours → skipped` 로 확인한다.

## HEARTBEAT.md

프로젝트 `docs/HEARTBEAT.md`에 작업 체크리스트 작성:

```markdown
# 반복 작업

- [x] 데이터 수집 #1
- [x] 분석 실행 #2
- [ ] 결과 리포트 생성
- [ ] 알림 발송
```

### 크기 규칙 — 체크리스트는 작게, 기록은 따로 (2026-11-03 Sean 지시)

HEARTBEAT 파일은 **담당이 깨어날 때마다 통째로 읽힌다**(본 세션도, 정찰도). 바이트의 약 절반이 토큰이 되므로 30KB 파일은 매 회 1.5만 토큰을
문맥에 넣고, 50분 간격이면 하루 40만 토큰을 읽으며 세션 문맥 25만 비우기를 앞당긴다. 11/03 실측: 살아있는 84개 중 중앙값 14KB, 10개가 100KB 이상
(최대 319KB — 끝난 회차 로그를 체크리스트 안에 매일 2만 바이트씩 쌓은 결과).

- **권장 상한 10KB**(한글 약 3천 자). 체크리스트에는 **할 일 항목과 판정 기준만** 둔다.
- **30KB 이상이면 데몬이 경고한다**: ① 태스크 `warning`(설정 화면·채팅 반복 작업 목록)에 「체크리스트가 너무 큼」 ② 그 담당을 깨우는 하트비트 메시지 끝에
  「끝난 회차 기록·과거 판정·배경 설명을 `docs/ops/` 기록 파일로 옮기고 10KB 아래로 줄여라」 한 줄. 담당은 그 회차에 옮긴다 — **규칙을 지우지 말고 옮긴다.**
- 회차 기록은 `docs/ops/<작업>-last.txt` 같은 기록 파일(첫 줄 = 마지막 실행 날짜)에 쓰고, 체크리스트 항목은 「기록 파일 첫 줄이 오늘이면 스킵」으로 적는다
  (peter-voice `docs/HEARTBEAT.md` 가 이 형식이다, 15KB).

### Claude 봇의 처리

1. `[heartbeat]` 접두어 메시지 수신
2. `docs/HEARTBEAT.md` 읽기
3. 다음 미완료(`[ ]`) 항목 처리
4. 완료 시 `[x]`로 마킹
5. 전부 완료 시:
   - HEARTBEAT.md 정리 또는 비우기
   - `PATCH /api/tasks` body `{"id": "<task_id>", "status": "done"}`
     (⚠️ `/api/tasks/{id}` 경로는 404 — id는 body에 넣는다, 2026-08-01 실측)

## 사용 시나리오

### 자율 모니터링

```
유저: "서버 상태를 30분마다 확인해줘"
  → HEARTBEAT.md:
    - [ ] CPU/메모리 확인
    - [ ] 에러 로그 확인
    - [ ] 비정상이면 알림
  → 태스크: interval=30, max_runs=48 (24시간)
```

### 배치 작업

```
유저: "이 데이터를 하나씩 처리해줘"
  → HEARTBEAT.md:
    - [ ] 항목 1 처리
    - [ ] 항목 2 처리
    - [ ] 항목 3 처리
  → 태스크: interval=30, max_runs=10
```

### 일회성 예약 작업

```
유저: "새벽 3시에 배치 돌려줘"
  → HEARTBEAT.md: 작업 내용
  → 태스크: interval=30, max_runs=1, active_hours="03:00-03:30"
```

## 짧은 하트비트로 긴 작업 잇기 (2026-10-12~)

피터보이스는 턴제라 "작업이 끝나면 다음 단계"를 이어 줄 신호가 없다. 그래서 단계가 여러 개인 긴 작업은
**작업 목록 + 짧은 하트비트**로 돌린다 (처음 적용: 2026-10-12 AI피디, Sean 지시로 30분 하한 폐지).

```
docs/HEARTBEAT.md 에 단계 목록 → POST /api/tasks interval_min=1~5, max_runs=N
매 회차: 이전 단계 끝났나? ─ 아니오 → "할 일 없음"으로 조용히 종료
                            └ 예 → 다음 단계 수행 → 전부 끝나면 PATCH status=done (스스로 끈다)
```

데몬 쪽 안전장치:
- 프로젝트가 **작업 중이면 주입하지 않고** `min(interval, 5)`분 미룬다 → 같은 프로젝트에서 두 턴이 겹치지 않는다
- 직전 주입 메시지가 **아직 큐에 있으면** 1분 미룬다 → 워커 슬롯이 꽉 찼을 때 메시지가 쌓이지 않는다
- 간격 하한은 1분 (API 는 1 이상의 정수만 받는다). 공용 클라우드 요금제는 티어별 최소 간격(`lib/tiers.ts automationMinIntervalMin`: 베이직 60·프로 30·MAX 15)이 따로 있어 400 이 오면 응답의 값으로 맞춘다
- **정찰 턴(scout, 2026-10-31)**: 맥 데몬은 하트비트가 due 가 되면 본 세션을 바로 깨우지 않고, resume 없는 가벼운 새 세션
  (`daemon/scout.py`: Sonnet 5.5·effort medium·도구 Read/Glob/Grep/Bash·10턴 상한)이 HEARTBEAT 파일·기록 파일·점검 스크립트로
  「지금 할 일이 있나」를 먼저 판정한다. 「있음」이면 `[heartbeat] … (정찰 결과: …)` 로 본 세션을 깨우고, 「없음」이면 채팅에 아무것도
  남기지 않는다(기록은 `~/.claude-daemon/heartbeat-scout.jsonl`·로그 `[scout]`). **4회마다 1회는 정찰 없이 본 세션을 깨운다**(상태를
  세션 안에만 둔 담당 보호), 판정을 못 읽거나 시간 초과·오류면 「있음」, 계정 한도 쿨다운이면 5분 미룸. 끄기: config `heartbeat_scout.enabled=false`.
  배경: 10/30~31 실측 데몬 턴의 44%가 「할 일 없음」 회차였고 문맥 45만 세션은 그 한 줄에 API 환산 $5 였다(정찰 1회 ≈ $0.1~0.3).
  담당자가 할 일: **상태를 파일에 두라**(HEARTBEAT 체크리스트·기록 파일 첫 줄 날짜) — 정찰은 본 세션의 기억을 모른다. 그리고 **매 회차 하는
  조회·기록은 `정찰 점검 명령` 절로 묶어라** — 아래 절.
- ⚠️ **클라우드(cloud_daemon)에는 2026-10-31 현재 실행기가 없다.** 등록(`POST /api/tasks`)은 받지만 돌지 않는다(박스 DB: 클라우드 유저 작업 9건 run_count 0). 공용 클라우드 유저의 201 응답에 `notice: "등록됨 — 실행은 설치형에서만 됩니다…"` 가 붙고, 클라우드 환경 프롬프트가 에이전트에게 「아직 실행되지 않는다 — Claude 앱의 예약 작업이나 설치형을 안내하라」고 지시한다(문구 정정 묶음 B-3). 실행기가 생기면 이 줄과 그 프롬프트·`/pricing` 괄호를 같이 지울 것.

주의: "할 일 없음"으로 끝나는 회차도 턴 1개를 쓴다. 단계가 같은 프로젝트 세션에서 돌면 busy 연기 덕에 헛턴이 없지만,
단계를 브랜치·외부 프로세스에서 돌리면 매 회차가 턴이다 — max_runs 를 단계 수에 맞춰 넉넉하되 유한하게 둔다.

## 정찰 점검 명령 — 매 회차 조회·기록은 정찰이 끝내게 (2026-12-16)

정찰은 파일만 보고 판정하므로, 「매 회차 결제를 조회한다」「퍼널 숫자를 한 줄 남긴다」 같은 항목이 있으면 볼 때마다 「있음」이다. 그러면 본 세션이 깨어나
조회하고 한 줄 적은 뒤 「할 일 없음」으로 끝난다. 실측(12/09~15, 대표 맥): 정찰이 깨운 752회 중 397회(53%)가 이렇게 끝났고, 이유의 92%가 이 두 종류였다.

그 일을 스크립트 하나로 묶고 HEARTBEAT 에 절로 적으면 정찰이 직접 돌려 기록까지 끝낸다.

```markdown
## 정찰 점검 명령
`python3 scripts/hb_check.py` — 첫 줄 `QUIET` 면 할 일 없음(기록까지 끝), `WORK: 무엇` 이나 `ERROR` 면 있음.
- 하는 일: 새 결제 조회 · 퍼널 한 줄을 docs/log.md 에 기록 · 광고 노출 0 확인
- 하지 않는 일: 보고 · 광고 끄기 · docs/state.json 의 기준 id 갱신 (아래 「본 세션 처리」)

## 본 세션 처리 (WORK · ERROR 일 때만)
1. 새 결제: 대표님께 보고한 뒤 docs/state.json 의 last_paid_id 를 바꾼다.

## 게이트 (날짜 박힌 1회성 — 명령 밖)
- 12/20 07시: 광고 재개 판정
```

스크립트를 쓸 때:
- **조회와 기록만 한다.** 발송·광고 끄기·설정 변경은 `WORK` 로 알리고 본 세션이 한다.
- **`WORK` 로 낸 새 건을 「본 것」으로 적지 않는다.** 기준 id 를 스크립트가 먼저 바꾸면, 정찰이 시간 초과로 끊기거나 본 세션이 명령을 다시 돌렸을 때
  `QUIET` 가 나와 그 건이 사라진다. 기준은 본 세션이 처리한 뒤 바꾼다.
- **조회가 실패하면 `ERROR`** 를 낸다. 실패를 `QUIET` 로 내면 며칠이고 조용히 놓친다.
- **2분 안에 끝나야 한다**(정찰의 Bash 기본 제한). 정찰 전체 제한은 5분이다.
- 4회마다 1회는 정찰 없이 본 세션이 깨어나므로 본 세션도 같은 명령을 돌린다. 기록 줄이 겹치는 것이 싫으면 직전 기록과의 간격을 스크립트가 본다.

**헛깨움 안내**: 데몬은 정찰이 깨운 회차가 「할 일 없음」으로 끝났는지 `~/.claude-daemon/heartbeat-wakes.jsonl` 에 센다. 최근 7일에 그런 회차가 10번 이상이고
40% 이상이면, 하트비트 메시지 끝에 「정찰 점검 명령 안내」를 하루 한 번까지 붙인다. HEARTBEAT 에 `정찰 점검 명령` 이라는 글이 생기면 멈춘다 — 묶을 수 없는 일이면
그 절에 이유 한 줄만 적으면 된다. 30KB 크기 안내가 붙는 회차에는 붙지 않는다. 끄기: config `heartbeat_scout.check_hint=false`
(문턱은 `hint_min_quiet` · `hint_min_ratio` · `hint_every_hours`).

## 비용 관리

| 제어 항목 | 방법 |
|-----------|------|
| interval_min | 1 이상의 정수(분). **2026-10-12 Sean 지시로 30분 하한 폐지.** 작업 중인 프로젝트엔 주입하지 않고 미루므로 짧은 간격도 겹치지 않지만, "할 일 없음" 회차도 턴 1개다 — max_runs 로 상한 |
| max_runs | 설정 필수 (무한 루프 방지) |
| active_hours | 불필요 시간 제외 |
| HEARTBEAT.md 비우기 | 봇이 "할 일 없음" 즉시 종료 → 짧은 토큰 소비 |

예상 비용 (1회 heartbeat):
- Opus: ~$0.225 (5K input + 2K output 기준)
- Sonnet: ~$0.045

## _common 프롬프트 가이드

```
## HeartBeat (자율 반복 작업)

유저가 "자율적으로 돌려" 등 요청 시:
1. docs/HEARTBEAT.md에 체크리스트 작성
2. POST /api/tasks로 태스크 등록 (interval_min 1 이상의 정수(분), max_runs 필수)
3. 유저에게 인터벌, max_runs 확인

[heartbeat] 메시지 수신 시:
1. docs/HEARTBEAT.md 읽기
2. 다음 미완료 항목 처리
3. 완료 마킹
4. 전부 완료 → status='done' 변경
```

## 구현 상태

### Phase 1 (완료)
- tasks 테이블 및 인덱스
- /api/tasks, /api/bot/tasks REST API
- HeartbeatThread 구현 및 데몬 통합
- inject_system_message 함수
- 활성 시간 필터링 (야간 범위 포함)
- max_runs 자동 완료
- _common 프롬프트 안내

### Phase 2 (미구현)
- 지수 백오프 재시도
- lightContext 패턴 (토큰 절약)
- 웹 UI 태스크 관리 페이지

## 조용한 회차 — 「할 일 없음」은 한 줄로 끝낸다 (2026-10-26)

하트비트에 할 일이 없으면 답의 **첫 줄을 「할 일 없음」으로** 쓰고 그 한 줄로 끝낸다. 점검 내용은 `docs/` 기록 파일에, 대표의 결정이 필요한 것은 결정 카드(17장)에 둔다. 채팅에 반복해 적지 않는다.

서버가 그런 답에 표식(`subtype heartbeat_quiet`)을 붙이고, 웹은 그 회차를 접는다.
- 채팅: 한 줄 「하트비트 10:04 — 할 일 없음」, 연속이면 「조용한 하트비트 6회 · 07:04 ~ 10:04」. 눌러서 펼치면 회차별 전문. 표시 설정 25번 「조용한 하트비트 접기」로 끌 수 있다.
- 최근순·안 읽음 점: 조용한 회차는 세지 않는다(하트비트 입력·「할 일 없음」 답·같은 회차 머리말·도구 로그). 일한 회차는 지금처럼 올라온다.
- 음성: 조용한 회차는 낭독하지 않는다.
- 기록은 지우지 않는다. 회차 = 하트비트 입력부터 다음 사람 입력 직전까지이고, 마지막 본문이 「할 일 없음」이어야 조용한 회차다 — 「할 일 없음」 뒤에 보고를 덧붙이면 접히지 않는다.
- 배경·실측: peter-voice `docs/plans/2026-10-26-heartbeat-noop-noise.md` (7일 실측: 하트비트 답의 78%가 「할 일 없음」, 결정 대기 문구 408회 반복).
