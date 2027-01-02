# 03. Claude 데몬 (claude_daemon.py)

Python 데몬. 유저 로컬 머신에서 실행되며, 웹 UI와 Claude Code CLI를 연결하는 브릿지.

## 소스 코드 레포지토리

- **데몬 코드**: `sean-park-funda/petervoice-daemon` (PUBLIC)
- **웹앱 코드**: `sean-park-funda/sonolbot_web` (PRIVATE)
- 데몬과 웹앱은 별도 레포로 분리됨 (2026-04-02~)
- 고객 머신에는 `petervoice-daemon` 레포만 clone됨
- deploy token 불필요 (PUBLIC 레포)

### 개발 환경 디렉토리 (Sean)

```
~/Projects/peter-voice/peter-voice-daemon/  ← petervoice-daemon (데몬, 고객과 동일 구조)
~/Projects/peter-voice/peter-voice-web/     ← sonolbot_web (웹앱, Vercel 배포)
```

- 데몬 수정 → `peter-voice-daemon/`에서 커밋/푸시 → AutoUpdater가 고객에 자동 반영
- 웹앱 수정 → `peter-voice-web/`에서 커밋/푸시 → Vercel 자동 배포

## 구성 요소

```
claude_daemon.py + scripts/daemon/
├── Worker               — 메시지 폴링 + Claude Code CLI 실행 (메인)
│   └── kanban 폴링      — 칸반 메시지 폴링 + 카드별 에이전트 세션
├── SecretsSyncer        — 환경변수 DB→로컬 (60초)
├── SkillsSyncer         — 스킬 업데이트 전용 (5분)
├── AutoUpdater          — Git 기반 자동 업데이트 (5분)
├── SessionHealthChecker — 세션 수명 관리 (2시간) (Stall 감지는 2026-07-16 제거 — 26장)
├── HeartbeatThread      — 반복 작업 스케줄링 (1분)
├── ManagerThread        — 자율 프로젝트 점검 (설정 가능)
├── SummonManager       — 다중 에이전트 리뷰 세션 관리
└── cloudflared 헬스체크 — 메인 루프 내 함수 (60초)

칸반 관련 모듈:
└── daemon/kanban.py     — 칸반 세션 관리, 프롬프트 빌드, Claude 실행
```

## 데이터 접근 방식

데몬은 **Supabase에 직접 접근하지 않는다.** 모든 DB 작업은 PeterVoice 웹 API(`/api/bot/*`)를 프록시로 사용한다.

```
데몬 → GET/POST /api/bot/* (Authorization: Bearer api_key)
  → Vercel 서버 → Supabase (service_role key)
```

**이유:** 고객 머신에 `service_role_key`를 배포하면 RLS 바이패스로 전체 DB 접근 가능 → 보안 위험

**주요 API 엔드포인트:**
| 엔드포인트 | 용도 |
|-----------|------|
| `GET /api/bot/poll` | 새 메시지 폴링 |
| `POST /api/bot/reply` | 응답 전송 |
| `GET /api/bot/prompt` | 프로젝트 프롬프트 조회 |
| `GET /api/bot/system-prompt` | `_petervoice_system` 시스템 프롬프트 조회 |
| `GET /api/bot/conversation` | 최근 대화 조회 (최신순 `limit`건, 더 이전은 응답 `next_before` 를 `before` 로) |
| `GET /api/secrets?raw=true` | 환경변수 조회 |
| `GET /api/branches` | 브랜치 목록/관리 |
| `GET /api/bot/skills` | 스킬 목록 |
| `GET /api/bot/tasks` | HeartBeat 작업 조회 |
| `GET/POST /api/bot/kanban/*` | 칸반 관련 |

## 설정 (config.json)

위치: `~/.claude-daemon/config.json`

```json
{
  "api_key": "pv_xxxxxxxx",
  "api_url": "https://peter-voice.vercel.app",
  "bot_name": "Peter",

  "max_concurrent": 3,
  "human_reserved_lanes": 0,
  "merge_auto_messages": true,
  "merge_auto_max": 10,
  "boot_grace_sec": 180,
  "boot_auto_lanes": 1,
  "boot_grace_uptime_sec": 600,
  "auto_priority_patterns": [],
  "auto_priority_extra_lanes": 0,
  "claude_spawn_retry_sec": 120,
  "cli_update_boot_grace_sec": 900,
  "cli_update_max_defer_sec": 21600,
  "cli_update_retry_sec": 21600,
  "cli_install_timeout_sec": 900,
  "cli_repair_retry_sec": 1800,
  "session_ttl_hours": 24,
  "poll_interval_sec": 3,
  "stream_interval_sec": 2.0,

  "claude_effort": "medium",
  "claude_stdout_timeout_sec": 600,
  "claude_hard_timeout_sec": 900,
  "claude_hard_timeout_with_tools_sec": 1800,

  "rewriter_enabled": false,
  "rewriter_model": "haiku",

  "project_dirs": {
    "peter-voice": "/Users/sean/Projects/peter-voice"
  },

  "accounts": {
    "account-b": {
      "config_dir": "~/.claude-account-b/.claude"
    }
  },

  "manager": {
    "enabled": false,
    "interval_minutes": 60,
    "projects": ["peter-voice", "thegrim"],
    "quiet_hours": [0, 7]
  }
}
```

`claude_model` 은 보통 적지 않는다 — 없으면 웹의 「종류 → 버전」 표가 정한 기본 종류의 최신 버전으로 돈다(32장 「모델은 종류만 고른다」). 종류 이름(`opus` 등)을 적으면 이 머신의 기본 종류가 되고, 정식 ID 를 적으면 이 머신만 그 버전에 고정된다.

> **동시 실행 칸(`max_concurrent`)은 실제로 도는 턴만 센다 (2026-11-03).** 같은 담당(프로젝트·브랜치)에 몰린 메시지는 칸을 쥐지 않고 디스패처 대기열(`daemon/dispatch.py`)에서 기다리며, 담당당 한 번에 한 턴만 돈다. 사람이 친 메시지가 자동 메시지(`[relay from:` · `[heartbeat]` 등)보다 먼저 시작한다. `human_reserved_lanes` 는 사람 메시지 전용 예비 칸 수 (기본 `max_concurrent // 4`, 최대 2 — 3칸이면 0). 로그 `[queue] msg #N → … started after Ns wait` 가 5초 넘게 기다린 메시지를 남긴다. 배경: 11/03 Sean 맥 12칸이 실제 실행 3 + 잠금 대기 9 로 차서 사람 메시지가 16분 기다렸다. **예외(2026-11-16, axl 작업대 카드 839 E):** 작업대 실무자 글 — 릴레이 머리 `[relay from:…]` 바로 뒤(줄바꿈 뒤)에 `[작업대 대화] ` 가 오는 메시지 — 는 릴레이 길로 와도 **사람 메시지**로 센다(`dispatch.py` `WORKBENCH_HUMAN`). 우선순위·예비 칸·부팅 완충은 사람과 같고, 자동 메시지 묶기에는 안 들어간다. `[시험 자리] `·`(○○ 시험) ` 표식이 앞에 붙은 글과 `[작업대 확인]`·`[작업 중지]` 는 자동 그대로. 배경: 11/03 11:35~12:13 맥 전체 칸 부족 때 실무자 글 4건이 예비 칸을 못 쓰고 3분 넘게 기다렸다.
>
> **쌓인 자동 메시지는 한 턴에 묶인다 (2026-11-12, Sean 「둘 다 해」).** 자동 턴을 시작할 때 같은 담당에게 대기 중인 릴레이·알림(`[relay from:` · `[외부 relay` · `[자료수신` · `[stall-check`)이 더 있으면 도착순으로 한 통에 묶어 한 턴으로 돈다 — 머리 `[자동 메시지 N건 묶음]`, 통마다 `━━━ i/N · #id · 시각(KST) ━━━`. 「A 가 맡아」 뒤에 온 「A 말고 B」 를 같은 턴에 보게 하고 턴 수를 줄인다(11/09 revenue-lab 부산진 중복 답). 사람 메시지·하트비트(`[heartbeat]`, 「할 일 없음」 조용한 회차 판정이 입력 1건 기준)·`[매니저]`·첨부·댓글(reply_to)·암호화 메시지는 묶지 않는다. 묶음 턴은 메시지 전부를 처리완료로 표시하고 답의 `reply_to` 에 전부를 넣는다(영구 큐에도 묶음 하나로). `merge_auto_messages`(기본 true, false 면 끔) · `merge_auto_max`(기본 10통, 본문 합 60,000자 상한). 릴레이의 `metadata.supersede` 키가 같은 옛 대기 메시지는 새 메시지가 들어오는 순간 대기열에서 빠지고 처리완료로 표시된다(서버 쪽 규칙은 11장 「대기 중 메시지 합치기·대체」). 이미 시작된 턴은 막지 못한다. 로그 `[queue] merged N auto msgs → <담당>: #a,#b` · `[queue] msg #N → <담당> dropped: superseded by #M`. 시험 `scripts/test_worker_dispatch.py`.
>
> **부팅 직후 완충 (2026-11-16).** 기계가 막 켜진 뒤(데몬 기동 시 uptime < `boot_grace_uptime_sec`, 기본 600초) 데몬이 시작하면 `boot_grace_sec`(기본 180초) 동안 **자동 턴**(릴레이·하트비트·복구 재개)을 `boot_auto_lanes`(기본 1)개까지만 동시에 돈다. 사람 메시지는 평소대로 바로 간다. 배포 재시작(따뜻한 기계)에는 걸리지 않는다. 배경: 11/15 23:53 커널 패닉 → 자동로그인 → 로컬 사이트 45개·감시 크롬 50개·whisper 4개·업데이터 npm 과 함께 중단된 긴 턴 3개가 즉시 재개돼 2분 뒤 WindowServer 워치독 크래시(16GB 맥미니). 로그 `[queue] boot grace: machine up Ns → auto turns capped at 1 for 180s`. `boot_grace_sec: 0` 이면 끔. 같은 날 정정: 재시작 복구 머리말(`[안내: 직전 턴이 데몬 재시작으로 중단되었습니다…]`)은 분류 전에 벗긴다 — 전엔 복구된 릴레이가 사람 메시지로 분류돼 우선순위·예비 칸·묶기를 건너뛰었다.
>
> **급한 자동 메시지 먼저 (2026-11-25).** 자동 칸이 긴 턴으로 차 있으면 자동 메시지는 도착순으로 줄을 서는데, 그중 「사람이 기다리는 알림」(고객 문의 전달 등)까지 맨 뒤에 서면 안 된다. config `auto_priority_patterns`(정규식 목록, 기본 없음 = 꺼짐)에 **본문 머리부터** 맞는 자동 메시지는 「급한 자동」으로 세어 사람 메시지 다음·나머지 자동 메시지 앞에 선다(담당이 달라도, 같은 담당 안에서도. 같은 종류끼리는 도착순). 식은 `re.match` 로 본문 앞 400자에만 대 보므로 `^` 로 시작해 보낸 담당까지 좁게 쓴다 — 예: `"^\\[relay from:revenue-lab branch:(959|1085)\\]\\s*\\[숨고 (고객 추가 메시지|진행 중 방)"` (JSON 안이라 역슬래시가 둘). 무엇이 급한지는 보내는 담당이 아니라 **기계 주인이 config 로 정한다** — 보내는 쪽 표식으로 받으면 담당마다 자기 릴레이를 급하다고 붙여 순서가 다시 무너진다. `auto_priority_extra_lanes`(기본 0)를 주면 급한 자동 턴은 자동 칸이 다 차도 사람 예비 칸을 그만큼 빌려 시작한다(사람 칸은 최소 1개 남긴다 — 예비 2 면 최대 1칸. 부팅 완충 중에는 빌리지 않는다). 급한 대우로 동시에 도는 턴은 자동 칸의 절반까지이고, 넘으면 급한 메시지도 도착순으로 선다(하트비트·릴레이가 굶지 않게). 묶기는 그대로라 급한 메시지가 턴을 열 때 같은 담당에 쌓인 다른 릴레이도 도착순으로 같이 묶인다. **담당당 한 턴 규칙은 넘지 않는다** — 그 담당이 이미 긴 턴(예: 60분 하트비트)을 돌고 있으면 그 턴이 끝나야 시작하므로, 급한 알림을 받는 담당의 긴 자동 작업은 `active_hours`(매뉴얼 12)로 한가한 시간에 두거나 다른 담당으로 뺀다. 로그: 시작 때 `[queue] priority auto: N pattern(s), auto cap A → priority cap P of M, at most K priority turns at once`, 급한 턴마다 `[queue] msg #… started after Ns wait (…) [priority #id]`(대기 시간과 무관하게 남는다). 배경: 11/25 11:00~15:50 Sean 맥 자동 칸 10개가 20~60분 턴으로 차 자동 턴 164개의 대기 중앙값이 22분(전 주 낮 1~3분), 숨고 고객이 결제 요청을 20분 동안 5번 재촉했다(revenue-lab #946 카드 981). 설정을 바꾸면 데몬 재시작이 필요하다 — 재시작은 돌던 턴을 전부 끊어 처음부터 다시 돌리므로(긴 턴은 그만큼 더 길어진다) 칸이 차 있는 시간대는 피한다. 재시작으로 끊긴 **묶음 턴**이 복구될 때도 자동으로 세고(칸 하나라도 급한 패턴에 맞으면 급한 줄), 사람 예비 칸을 쓰지 않는다(2026-11-25 수정 — 전에는 복구된 묶음이 사람 메시지로 세어져 예비 칸을 차지했다). 시험 `scripts/test_worker_dispatch.py` 14~24.
>
> **실행 파일 공백 재시도 (2026-11-16).** claude 를 띄울 때 `FileNotFoundError`(업데이터가 npm 으로 CLI 를 교체하는 수십 초 동안 `/opt/homebrew/bin/claude` 심링크가 끊김)가 나면 바로 오류를 돌려주지 않고 3초 간격으로 `claude_spawn_retry_sec`(기본 120초)까지 경로를 다시 찾아 재시도한다(`daemon/utils.popen_retry_missing_binary`). 로그 `[spawn] … missing — updater reinstalling? retrying up to 120s`. 11/10~15 Sean 맥에서 이 공백에 걸린 턴 16건이 `(Claude 실행 오류: [Errno 2] …)` 로 끝났다. **공백이 공백으로 끝나지 않을 때(2026-11-17)**: 실행 파일이 계속 없으면 업데이터가 다음 5분 점검에서 「복구」(아래 CLI 교체 시점 절)를 돌려 다시 깐다. 업데이터가 CLI 를 설치하는 동안(`globals.cli_install_inflight`)에는 이 재시도가 설치가 끝날 때까지(최대 `cli_install_timeout_sec`) 기다린다.
> **(2026-12-05) 못 도는 실행 파일도 같은 길로.** npm 이 플랫폼 패키지를 못 받은 채 끝나면 `claude` 가 500바이트 글자 파일로 남아 `Errno 8 Exec format error` 가 난다 — 이것(과 `Errno 26`)도 같은 재시도를 타고, 실패할 때마다 업데이터를 깨워(`globals.cli_check_kick`, 20초 간격) 5분 주기를 기다리지 않고 복구를 당긴다. 복구(지우기 + 재설치) 전체가 `cli_install_inflight` 구간이라 그 사이 시작한 턴은 설치가 끝날 때까지 기다린다. 로그 `[spawn] … missing or not runnable`.

## 파일 구조

```
~/.claude-daemon/
├── config.json          — 데몬 설정
├── sessions.json        — 활성 세션 목록
├── queue.json           — 미처리 메시지 큐 (crash recovery)
├── daemon.log           — 로그 (일별 로테이션, 7일 보관)
├── .env.secrets         — 환경변수 파일 (0o600)
├── manager_state.json   — ManagerThread 상태
├── pending_resets.json  — 세션 리셋 대기열
├── prompts/             — 시스템 프롬프트 캐시
├── workflows/           — ManagerThread 워크플로우
├── downloads/           — 파일 첨부 다운로드
└── projects/            — 자동 생성 프로젝트 디렉토리
```

## Worker — 메시지 처리

### 메시지 폴링

```
매 3초 → GET /api/bot/poll
  ↓ pending 메시지 수신
중복 제거 (processed_ids 셋, 최대 1000개)
  ↓
ThreadPoolExecutor에 제출 (프로젝트별 직렬, 프로젝트 간 병렬)
```

### Claude Code CLI 실행

```python
claude -p "{메시지}" \
  --resume "{session_id}" \
  --model "{모델}" \
  --output-format stream-json \
  --max-turns 50 \
  --verbose
```

- `--resume`: 세션 유지 (없으면 새 세션 생성)
- `--output-format stream-json`: JSON 라인 스트리밍
- 작업 디렉토리: 프로젝트별 `directory` 설정

### 스트리밍 응답 처리

```
Claude CLI stdout (JSON 라인)
  ↓ content_block_delta → 텍스트 누적
  ↓ assistant 이벤트 → 툴 사용 감지 (🔧 Bash, 🔧 Read 등)
  ↓ 2초마다 → POST /api/bot/reply (is_final=false) → 스트리밍 표시
  ↓ result 이벤트 → 최종 응답
POST /api/bot/reply (is_final=true)
  + 툴 로그 별도 메시지 (subtype='tool_log')
```

### 실행 중인 턴에 메시지 넣기 (2026-11-30 · 설치형 맥은 2026-12-06 부터 기본 켜짐)

턴이 도는 동안 같은 담당에게 **사람이 보낸 메시지**를 그 턴에 바로 넣는다(예전에는 대기열에서 턴이 끝나길 기다렸다 따로 한 턴).
「덧붙임인지 · 바꾸라는 것인지」는 사람이 고르지 않고 에이전트가 글을 보고 판단한다.

- **기본 켜짐 (2026-12-06 Sean 「설치형에다가 다 기본으로 넣어 줘」)**: config 에 `stream_input` 줄이 없으면 켜진다. 끄려면 `stream_input: false` + 데몬 재시작.
- **CLI 판 확인**: 줄이 없을 때는 설치된 `claude --version` 이 **2.1.332 이상**일 때만 켠다(그 판에서 실험 · 운영 확인). 낮거나 판을 못 알아내면 예전처럼 다음 턴으로 간다 — 턴이 깨지지 않는다. 확인은 뒤에서 돌고(10분마다 · 못 알아냈으면 1분 뒤) 상태가 바뀌면 로그 `[live] mid-turn input on by default — Claude CLI x.y.z` / `mid-turn input off — Claude CLI x.y.z is older than 2.1.332` 가 남는다. `stream_input: true` 로 적은 설치는 판과 상관없이 켠다.
- **켜졌는지 보기**: 박스 DB `user_status.mid_turn_input`(기기는 `daemon_devices.mid_turn_input`) — 데몬이 하트비트로 신고한 값이다.
- **시간 제한**: 실행 중에 넣은 사람 글을 에이전트가 읽으면 턴 시간 제한(`claude_hard_timeout_sec` · `…_with_tools_sec`)을 그 순간부터 다시 센다 — 예전에는 그 글이 새 턴이 되어 제한을 처음부터 받았기 때문이다. 자동 메시지(릴레이)는 다시 세지 않는다.

```
config stream_input: 없음(기본) 또는 true
  → claude -p --input-format stream-json --replay-user-messages …   (본문은 인자가 아니라 stdin 첫 줄)
  → 턴이 도는 중 사람 메시지 도착 → 같은 프로세스 stdin 에 한 줄 더 (daemon/live_turns.py LiveTurn.inject)
  → CLI 가 돌던 도구 호출이 끝나면 같은 턴에서 읽는다 · 읽은 순간 uuid 를 되돌려 준다 → 「읽음」
  → result 이벤트 때 안 읽힌 것이 없으면 stdin 을 닫는다(→ CLI 종료). 있으면 같은 프로세스가 다음 턴으로 이어 읽는다
```

- **무엇이 들어가나**: 평범한 사람 글(첨부 포함). `/명령` · 재로그인 · BP 지시 · 검진 키워드는 평소 경로(다음 턴)로 간다. 자동 메시지(릴레이 · 하트비트)만 오면 턴 뒤에 돈다 — 릴레이는 아래 「릴레이만 와도 넣기」를 켜면 달라진다.
- **릴레이 섞어 보기**: 사람 메시지를 넣는 순간 같은 담당에 줄 서 있던 묶을 수 있는 자동 메시지(`[relay from:` 등)는 같이 태운다 — 사람 글과 한 번에 본다. 하트비트는 줄에 남는다.
- **머리말**: 넣는 글 앞에 `[실행 중 전달 — …]` 한 문단이 붙는다 — 어떻게 받아들였는지 답에 한 줄로 밝히고, 되돌릴 수 없는 행동 직전인데 애매하면 멈추고 묻게 한다.
- **일하는 중간의 답이 사라지지 않게 (2026-12-28)**: Opus · Sonnet 5.5 이후와 Fable 5 계열은 **도구 사이에 쓴 글**을 본문(`text`)이 아니라 짧게 요약된 진행 칸(`thinking`)으로 돌려주기도 한다. 데몬은 본문만 채팅에 올리므로 「비밀번호 줘」의 답이 통째로 사라지고 에이전트는 준 줄 안다(branch:1973). 그래서 머리말이 질문의 답은 Bash `cat <<'PV_SAY' … PV_SAY` 로 보내게 하고, 데몬이 그 안의 글을 꺼내 본문으로 올린다(`live_turns.expand_say` — 도구 입력은 요약되지 않는다). 사람이 시키지 않은 중간 진행 글은 여전히 안 보일 수 있다. 로그: `mid-turn answer sent to chat (N chars)`
- **잃지 않는 장치**: 넣은 메시지는 넣는 순간 처리완료로 적힌다. 에이전트가 읽은 것은 그 턴 답의 `reply_to` 에 들어가고, 못 읽은 채 턴 · 프로세스가 끝난 것은 `_live_requeue` 표시로 대기열에 돌아가 자기 턴으로 돈다. 재시도(과부하 · 컨텍스트 초과 등)로 프로세스를 다시 띄우면 못 읽힌 것을 이어받아 다시 넣는다.
- **중단**: 웹의 중단은 SIGINT 대신 `control_request interrupt` 로 간다 — 도구만 취소되고 프로세스 · 세션은 남는다. 줄 선 메시지가 있으면 중단 안내 뒤에 이어서 읽는다(「이거 말고 저거」를 치고 중단을 누른 경우). 10초 안에 반응이 없으면 예전처럼 프로세스 그룹을 끝낸다.
- **웹 표시**: 넣을 때 `POST /api/bot/read {state:"queued"}`, 읽힐 때 `{state:"read"}` → 채팅 말풍선의 「대기 중 → 읽음」. 하트비트 payload 의 `mid_turn_input` 으로 웹이 음성 「지금 말하기」 문구를 가른다.
- **유저가 지운 「대기 중」 메시지 거두기 (2026-12-21)**: 넣은 글이 안 읽힌 동안 유저가 웹에서 삭제를 누르면, 그 턴의 멈춤 폴러가 2초마다 하는 상태 조회에 「안 읽힌 사람 메시지 id」를 얹어(`GET /api/bot/status?midturn=…`) `cancel_ids` 로 받는다. 데몬은 CLI 에 제어 요청 `cancel_async_message {message_uuid}` 를 보내고(`LiveTurn.cancel`), 답이 `cancelled: true` 면 그 통을 장부에서 빼고 디스크 큐 기록을 지운 뒤 `POST /api/bot/read {state:"cancelled"}` 로 서버의 메시지를 지운다. 같은 통에 같이 탔던 릴레이는 턴이 끝날 때 대기열로 돌아가 자기 턴으로 돈다.
  - 답이 `false` 면 통은 장부에 그대로 둔다 — 읽히면 평소처럼 「읽음」(메시지는 남는다), 끝내 안 읽히고 턴이 끝나면 대기열로 돌아가고, **그 글의 턴이 시작되기 직전에** 삭제 요청이 걸렸는지 다시 물어 걸렸으면 돌리지 않고 지운다(`live_turns.cancel_requests`). 재시작으로 디스크 기록에서 되살아난 글(`_live_injected` 표시)도 같은 확인을 거친다. (CLI 2.1.353 실험: 턴이 막 끝난 순간에 넣고 곧바로 거두면 `false` 인데도 그 글이 안 도는 수가 있어 `false` 를 「읽힌다」로 단정하지 않는다.)
  - 웹의 삭제 버튼은 데몬이 「대기 중」과 함께 `cancellable: true` 를 보낸 글에만 생긴다. CLI 가 그 제어 요청을 모른다고 답하면(`unsupported_request`) 그 뒤로는 보내지 않고, 이미 표시한 글에는 `state:"kept"` 로 버튼을 내린다.
  - 로그: `user deleted waiting message(s) #id — asking the CLI to withdraw` · `waiting message #id withdrawn before it was read (deleted by the user)` · `the CLI did not withdraw a waiting message` · `msg #id was deleted by the user while it waited — not run`
- **범위**: Claude 엔진의 본 세션 턴만. 팀 세션 · 코덱스 · 제미나이 · 윈도우 · 클라우드 데몬은 현행(다음 턴) 그대로.
- **순서 보존**: 그 담당에 사람 메시지가 이미 줄 서 있으면 새 메시지를 턴에 먼저 넣지 않고 그 뒤에 세운다. 넣는 일은 한 줄짜리 실행기(`live-inject`)가 도착순으로 한다.
- 로그: `delivered into the running turn of <담당>` · `[live] <담당>: mid-turn message read after N.Ns (#id)` · `was not read before the turn ended — requeued`
- 시험: `python3 scripts/test_live_turns.py`. 설계 · 실험 기록: peter-voice `docs/plans/2026-11-30-mid-turn-messages.md`

#### 릴레이만 와도 넣기 (2026-12-01 · config `stream_input_auto`, 기본 꺼짐)

사람 글 없이 **릴레이 · 알림만 온 경우에도** 그 담당이 돌고 있는 턴에 넣는다. 「A 가 맡아」 뒤에 온 「A 말고 B」가 앞 턴이 끝난 뒤에야
읽히던 문제(11/09)와, 릴레이가 앞 턴 뒤에서 기다리는 시간(Sean 맥 7일 실측: 342통 · 중앙 8분 · 최대 93분)을 줄인다. 순서는 에이전트가 정한다.

- **넣는 것**: 우리 쪽 담당의 릴레이(`[relay from:`)와 자료 수신 알림(`[자료수신`) 가운데 묶을 수 있는 것(첨부 · 암호화 없음). 줄 서 있던 것까지 도착순으로 한 통에 묶어 넣는다.
- **넣지 않는 것**: 다른 유저의 에이전트가 보낸 글(`[외부 relay`) · `[stall-check` · 하트비트 · `[매니저]` — 평소처럼 자기 턴으로 돈다.
- **어느 턴에**: 우리 쪽 릴레이 · 자료 수신 알림(묶음이면 모든 칸이 그것) · 하트비트로 시작한 턴에만(`dispatch.is_live_base`). **사람이 시킨 턴, 실행 중에 사람 글이 들어온 턴에는 넣지 않는다** — 답은 턴이 끝나야 나가므로, 릴레이 일을 얹으면 사람이 기다리는 답이 그만큼 늦어진다. 그 담당에 사람 메시지가 줄 서 있을 때도 넣지 않는다(그 사람의 턴이 늦어진다). 외부 relay · stall-check · 매니저 글로 시작한 턴도 뺀다. 그 릴레이는 평소처럼 턴 뒤에 돈다.
- **상한**: 한 턴에 `stream_input_auto_max` 통(기본 6)까지, 턴이 `stream_input_auto_window_min` 분(기본 45 · 턴 시간 제한 `claude_hard_timeout_sec` 의 절반을 넘지 않음) 넘게 돌았으면 더 넣지 않는다 — 릴레이가 몰리는 담당의 턴이 끝없이 늘거나 시간 제한에 걸리지 않게. 넘친 것은 줄에 남아 다음 턴에 묶여 돈다.
- **머리말**: `[실행 중 전달 — … 자동 메시지 … 유저가 지금 친 글이 아니다 …]` — 하던 일을 바꾸거나 거두는 내용이면 바로 반영, 별개의 일이면 하던 일을 끝낸 뒤 이어서, 답에 한 줄로 밝히게 한다.
- **대체 키**: 대기열을 먼저 거친 뒤 꺼내 넣으므로 `supersede` 가 그대로 적용된다(같은 키의 줄 선 옛 릴레이는 빠진다). 이미 넣은 것은 못 거둔다 — 뒤의 릴레이가 같은 턴에서 이어 읽힌다. 넣으려다 못 넣어 줄에 되돌릴 때 그 사이에 같은 키의 새 릴레이가 와 있으면, 되돌리는 쪽(옛 글)을 대체된 것으로 닫는다(`enqueue(front=True)`).
- **조용한 하트비트**: 하트비트 턴에 릴레이가 들어와 읽히면 답의 `reply_to` 맨 앞에 릴레이를 둔다 — 그 일을 한 답이 「할 일 없음」으로 접혀 숨지 않게.
- **장부**: 사람 글에 같이 탄 릴레이와 같다 — 넣는 순간 처리완료 · 디스크 큐, 읽히면 그 턴 답의 `reply_to`, 못 읽히면 `_live_requeue` 로 자기 턴. 이미 처리한 메시지가 폴에 다시 잡힌 것(좀비)은 꺼내지 않는다(줄에 남아 평소 경로가 처리완료를 다시 적는다). 못 넣었을 때는 줄에 되돌리는 것이 먼저이고 디스크 기록은 그 다음에 거둔다.
- 로그: `auto msg #id,#id: delivered into the running turn of <담당> (n/6 this turn)`
- 켜기: config `stream_input_auto: true`(`stream_input` 도 켜져 있어야 하고, `merge_auto_messages` 를 끈 설치에서는 동작하지 않는다) + 데몬 재시작. 끄기: 그 줄을 지우고 재시작. 시험은 `test_live_turns.py` ④ · ⑤.

### 타임아웃

| 타임아웃 | 기본값 | 설명 |
|----------|--------|------|
| stdout_timeout | 600초 (10분) | 출력 없음 → kill |
| hard_timeout | 900초 (15분) | 절대 시간 제한 |
| hard_timeout_with_tools | 1800초 (30분) | 툴 사용 시 확장 |

코덱스 턴도 같다. 「도구를 썼는가」는 코덱스 `--json` 의 item 종류로 정하고(`_codex_tool_line`), 시작만 온 명령과 처음 보는 종류도 도구로 친다 — 0.180.0 에서 셸 명령의 이름이 `command` → `command_execution` 으로 바뀐 뒤 2026-12-29 까지 모든 코덱스 턴이 「도구 없음」으로 처리돼 900초에 끊기고 도구 줄도 채팅에 안 나왔다. 처음 보는 종류는 로그에 `Codex: unknown item type '…'` 으로 한 번 남는다. 시험은 `test_codex_tool_events.py`.

### 컨텍스트 오버플로 처리

```
stderr에 "context" 포함 감지
  ↓ 세션 컨텍스트 자동 저장
  ↓ 세션 리셋
  ↓ 재시도 (최대 2회)
```

### 특수 명령어

| 명령어 | 설명 |
|--------|------|
| `/restart` | 데몬 재시작 |
| `/reset`, `/새세션` | 세션 리셋 (컨텍스트 요약 저장) |
| `/status` | 봇 상태, 세션 정보, 모델 표시 |
| `/prompt` | 현재 시스템 프롬프트 표시 |
| `/rewriter` | 음성 친화 후처리 토글 |
| `/manager run` | 매니저 즉시 실행 |
| `/do <작업>` | 딥 태스크 큐잉 |
| `/advisor <fable\|opus\|sonnet\|off>` | 조언 모델을 **이 대화(프로젝트·브랜치)에만** 켜고 끈다. `/advisor` 만 치면 지금 값 조회 |

#### `/advisor` 는 데몬이 받는다 (2026-11-23)

Claude Code 의 `/advisor <모델>` 은 `-p` 에서도 동작하고 값을 `~/.claude/settings.json`(`advisorModel`)에 저장한다. 그 파일은
그 기기의 모든 세션이 읽으므로 채팅 한 줄이 하트비트를 포함한 전 담당의 턴에 조언 모델을 붙인다(조언 모델이 대화를 읽는 비용은
캐시되지 않는다). 그래서 데몬이 가로챈다.

- **설정·해제**(`/advisor opus`, `/advisor off`)는 CLI 로 보내지 않는다(대소문자 무관). 값은 `~/.claude-daemon/advisor.json` 에 담당 키
  (`프로젝트id` 또는 `branch:N`)별로 저장한다. **상속 없음** — 프로젝트에서 켜도 그 브랜치에는 안 붙는다.
- 그 담당의 턴에만 `--advisor <모델>` 플래그가 붙는다(플래그는 그 세션 한정, 실행 로그 `[claude] project=… advisor=opus`).
  붙이지 않는 턴: 한도 폴백으로 모델을 바꿔 다시 띄운 턴, 팀 세션, 데모, 하트비트 정찰 턴(정찰은 러너가 다르다).
- **조회**(`/advisor`)도 데몬이 답한다(이 담당의 값 + 기기 설정에 남은 값이 있으면 그 경고). CLI 로 보내면 새 세션·브랜치
  첫 턴에서는 맥락이 앞에 붙어 슬래시 명령으로 읽히지 않기 때문이다.
- **예외 하나**: 이 장치 전에 CLI 가 기기 설정(`settings.json` 의 `advisorModel`)에 저장해 둔 값이 남아 있는 기기에서는
  `/advisor off` 를 CLI 로 흘려보낸다 — 그 값은 CLI 만 지울 수 있기 때문이다(데몬은 설정 파일을 읽기만 한다).
- 받는 값은 `fable`·`opus`·`sonnet`·`off` 뿐이다. 전체 모델 id 나 다른 값은 사용법만 답하고 저장하지 않는다
  (CLI 는 `--advisor` 에 모르는 값·`off` 가 오면 rc=1 로 죽는다 — 2.1.330 실측).
- 조언 모델이 본 모델보다 낮으면 CLI 가 경고만 하고 쓰지 않는다(턴은 정상).
- **안전망**: `--advisor` 때문에 CLI 가 뜨지 못하면(구형 CLI 가 플래그를 모름 등) 값을 지우고 플래그 없이 한 번 다시 띄운 뒤,
  답 맨 앞에 「조언 모델 … 을 이 기기의 Claude 가 받지 못해 껐습니다」 한 줄을 붙인다.
- 조언 호출은 도구줄에 `🔧 Advisor` 로 보인다.
- 한계: **클라우드 데몬(`cloud_daemon.py`)에는 이 가로채기가 없다**(러너가 따로다). 터미널에서 직접 `/advisor` 를 치면
  예전처럼 기기 전체에 저장된다 — 되돌리려면 터미널에서 `/advisor off`.
- 시험: `python3 scripts/test_advisor_scope.py`

## 세션 관리

### 프롬프트 결합 순서

```
1. _petervoice_system  — 피터보이스 시스템 가이드 (모든 유저 공유, user_id=0)
2. _common             — 유저별 공통 프롬프트 (유저의 모든 프로젝트 공유)
3. project prompt      — 프로젝트별 프롬프트
4. session context     — 이전 세션 요약 + 최근 대화
```

- `_petervoice_system`은 `GET /api/bot/system-prompt`로 조회
- 나머지는 `GET /api/bot/prompt?project=...`으로 조회

### 세션 키 형식
`"project:task"` (예: `"peter-voice:default"`)

### 세션 수명주기

```
1. 새 메시지 도착
2. get_session_id(project) 호출
   - 세션 존재 + TTL 내 → 기존 세션 재사용
   - 세션 없음 또는 TTL 만료 → None (새 세션 생성)
3. Claude CLI 실행 → 세션 ID 반환
4. update_session(project, sid) → sessions.json 저장
5. TTL 만료 시 → save_session_context() → 요약 저장
```

### 세션 컨텍스트 연속성

```
이전 세션 요약 (GET /api/bot/session-summary)
  + 최근 메시지 (GET /api/bot/conversation)
  → 새 세션의 시스템 프롬프트에 주입
  → Claude가 이전 대화 맥락을 유지
```

### 멀티 계정

```json
"accounts": {
  "account-b": {
    "config_dir": "~/.claude-account-b/.claude"
  }
}
```
- 프로젝트별 `account` 필드 → 해당 계정의 config_dir 사용
- **브랜치도 `account` 를 가질 수 있다**(2026-11-18, 카드 823): 브랜치 → 부모 브랜치 → 루트 프로젝트 순으로 첫 값. 없으면 지금처럼 루트 계정
- `CLAUDE_CONFIG_DIR` 환경변수로 Claude CLI에 전달
- 계정 변경 시 세션 자동 리셋
- `accounts.<라벨>` 에 `email`(그 폴더의 주인)·`relogin: "terminal"`(채팅 재로그인 대신 터미널 안내만)을 적을 수 있다 — 아래 「팀원 방」 절
- **자동 비우기(`daemon/autoreset.py`, 2시간 주기)** 임계: 수명 48h · 메시지 500 · 전사 10MB · **문맥 25만 토큰**(2026-10-31 추가 — 전사 꼬리의 마지막
  assistant usage = 입력+캐시 쓰기+캐시 읽기. 파일 크기보다 문맥이 비용을 정한다). 컨텍스트 저장이 3회 연속 실패하면 저장 없이 리셋(좀비 세션).
  config: `session_max_context_tokens`(0=끔) · `session_summary_max_failures`.
  - **메시지 적은 세션(3건 이하 · `session_stale_message_count`)은 LLM 요약 없이 리셋하되 메모는 남긴다(2026-12-05)**: 최근 대화 발췌 20건 +
    서버에 있던 메모를 인계 메모로 저장한다(호출 0 · 머리말 `[메시지 적은 세션 자동 리셋 — 요약 없이 최근 대화 원본]`). 전에는 메모를 갱신하지 않아,
    긴 턴 한두 번으로 문맥 25만을 넘긴 세션(큰 작업)이 지워지면 새 세션이 그 앞 세션의 메모만 들고 열렸다(Sean 맥 8일 254건 · 문맥 중앙값 28만).
    프로젝트 잠금을 쥐고 하므로 턴이나 쉼 요약이 도는 담당은 다음 주기로 넘긴다(전에는 도는 턴 밑에서 리셋해 무효가 됐다). 최근 대화 · 기존 메모를 못 읽었거나
    저장이 실패해도 다음 주기로 미룬다(위 실패 상한과 같고 횟수는 따로 센다). 확인: 로그 `auto-reset stale (…, memo saved|empty|failed|skip|off)`. 끄기 `session_stale_memo: false`(데몬 재시작 뒤 적용 — 이 값은 시작할 때만 읽는다).
- **비우기 전 회고(`session_retro`, 2026-10-31)**: 요약 호출 한 번에 「`docs/playbook.md` 에 `## 회고 <날짜> (세션 리셋 전)` 절(잘 된 방법·실패·유저 피드백,
  15줄, 근거 괄호, 대화에 있던 것만) → 인계 요약」을 시킨다. 다음 세션 인계 메모 끝에 플레이북 안내가 붙는다. 끄기 `session_retro.enabled=false`.
- **쉼 요약(`daemon/idlecompact.py`, 2026-12-05 · 기본 꺼짐)**: 1시간 넘게 쉬고 이어 간 턴은 프롬프트 캐시가 식어 대화 전체를 다시 쓴다. 그래서 마지막 턴 뒤
  **50~58분** 쉬었고 문맥이 15만 토큰 이상인 본 세션을 캐시가 따뜻할 때 위와 같은 요약(회고 포함)으로 저장하고 리셋해 둔다 → 다음 메시지는 새 세션 + 인계 메모.
  턴이 돌고 있거나 대기 메시지가 있으면 · 마지막 턴 뒤 계정 자리가 바뀌었으면(캐시는 계정별 — 세션 기록 `seat_dir` 로 판정) · 요약이 실패했으면 아무것도 하지 않는다.
  요약이 도는 동안 온 메시지는 프로젝트 잠금에서 기다렸다가 새 세션으로 시작한다. config `session_idle_compact`:
  `{"enabled": true, "projects": ["<담당 키>" 또는 "*"], "include_branches": false, "idle_min": 50, "max_idle_min": 58, "min_context_tokens": 150000, "retro": true, "retro_branches": false}`
  — `"*"` 는 **브랜치까지 전부**다(`include_branches` 값과 무관). 본 세션만 넓히려면 루트 프로젝트 id 를 나열한다(새 프로젝트는 목록에 손으로 더한다).
  브랜치 하나만 켜려면 `"branch:<번호>"` 를 목록에 넣는다. **브랜치의 쉼 요약은 회고 없이 요약만 한다**(2026-12-23 · `retro_branches` 기본 끔) — 자기 폴더가 없는 브랜치의
  회고는 부모 루트의 `docs/playbook.md` 에 쌓여, 하트비트 브랜치가 루트 담당의 기록을 밀어낸다. 2시간 스윕 · `/reset` 의 브랜치 회고는 그대로다.
  **config.json 을 고치면 재시작 없이 다음 주기(2분)부터 적용**(끄기도 같다). 확인: 로그 `[idle-compact] settings changed/start/done/kept/skip`, 기록 `~/.claude-daemon/idle-compact.jsonl`
  (쉼 · 문맥 · 걸린 시간 · 캐시 읽기/쓰기 · warm · `session_cost_usd` 는 요약 한 번이 아니라 이어받은 세션의 누적값). 근거 실측(전사 98건): 요약 호출의 캐시 읽기 비중은 쉼 50~60분 0.95, 60분을 넘으면 0.04.
- **인계 메모를 받는 세션(2026-12-04)**: 새 세션의 시스템 프롬프트 끝에 저장된 메모(「이전 세션 컨텍스트」)가 한 번 붙는다 — 루트 프로젝트(`build_project_prompt`)와
  **브랜치**(`_run_claude` 브랜치 길, 본 세션 키만). 브랜치는 12/04 전까지 주입이 없어 자동 비우기가 저장한 메모를 읽는 곳이 없었다(8일 실측 저장 397 · 주입 0).
  칸반 카드 · 팀 세션 · 데모는 받지 않는다. 확인: 로그 `Injecting session context for <담당> (N chars)`.
  2026-12-15 부터 Codex · Gemini 브랜치의 새 세션도 받는다.
- **엔진을 바꿨을 때(2026-12-15)**: 세션은 엔진마다 따로라, 담당의 엔진(claude · codex · gemini)이 바뀐 첫 턴에 데몬이 대화를 잇는다 — 새 엔진에 세션이 남아 있으면
  이어받고 떠나 있던 구간의 대화를 메시지 앞에 붙이고, 없으면 인계 메모를 새로 저장해 새 세션으로 연다(`daemon/engine_handoff.py`). 자세한 것은 32장.
- **세션 기록 파일을 잃었을 때(`No conversation found`, 2026-12-04)**: 요약을 시킬 세션이 없으므로 최근 대화 발췌(인계 메모와 같은 20건 · 3,000자)를 메모로 남기고
  새 세션으로 다시 돈다(`sessions.save_lost_session_memo`). 서버에 있던 메모는 지우지 않고 「그 전에 저장돼 있던 인계 메모」로 뒤에 붙인다(4만 자 상한).
  남길 대화가 없거나 기존 메모를 못 읽으면 아무것도 쓰지 않는다. 생기는 경우: 담당을 다른 맥 · 폴더로 옮겼을 때, CLI 가 오래된 기록 파일을 지웠을 때.
- **인계 메모를 줄여서 붙이기(2026-12-27)**: 메모는 그 세션의 모든 호출에 실리므로, 새 세션에 붙일 때 발췌를 「최근은 길게 · 오래된 것은 짧게」 줄인다
  (`sessions.memo_view`). **서버에 저장된 메모에서는 아무것도 빼지 않는다** — 저장할 때는 지금처럼 20건 · 3,000자를 남기고, 붙이는 순간에만 줄인 모양을 만든다.
  - 길이: 최근 8건은 그대로, 그 앞은 유저가 직접 쓴 글 1,500자 · 자동 메시지(`[relay` · `[heartbeat` 등으로 시작하는 글) 400자 · 답변 400자까지. 잘린 메시지에는
    `…[잘림: 원문 N자 중 앞 M자만 표시]` 가 붙는다(전문은 대화 조회 API, 메모 끝에 「원본 기록」 줄이 있으면 그 대화 파일). 「새 발췌 + 그 전 메모」 꼴이면 그 전 메모의
    옛 발췌는 전부 「그 앞」 상한이다(새 발췌가 8건이 안 되면 모자란 몫만 옛 발췌 끝에서 그대로 둔다).
  - **길이는 12-27 이후에 저장된 발췌에만 줄인다.** 발췌는 줄머리의 `[유저] ` · `[클로드] ` 로 메시지를 가르는데, 그 전에 저장된 발췌는 본문 속에 같은 모양의 줄이
    있으면(대화를 인용한 답 · 릴레이) 그것이 별개의 메시지처럼 갈려, 줄이면 「아래는 예시」라는 설명이 떨어져 나가고 인용만 유저의 말처럼 남는다. 그래서 12-27 부터
    저장할 때 본문 속 그런 줄을 `│ [유저] …` 로 밀고(`supabase.quote_body_tags` — 메모의 층 표지 줄 · 발췌 제목 줄과 같은 모양의 본문 줄도 민다) 제목 줄에 `· 실린 메시지 N개 · 본문 속 줄머리 … 「│ 」 뒤에 인용` 을 적는다
    (`sessions.recent_excerpt_title`). 붙일 때는 이 제목 줄이 있고 조각 수가 N 인 발췌만 줄인다. 옛 모양 메모 · 제목 줄 없는 폴백 메모(`[… 최근 대화 원본]`)는 길이 그대로다 —
    담당마다 다음 리셋에서 새 모양으로 저장되면 그때부터 줄어든다.
  - 겹침: 「새 발췌 + 그 전 메모」 꼴에서 그 전 메모의 끝과 새 발췌의 앞이 **이어져 글자까지 같은** 조각은 옛 쪽에서 빼고, 뺀 자리에
    `(여기 있던 N건은 위 최근 대화와 같아 뺐습니다)` 한 줄을 둔다. 글자가 같은 것만 빼므로 옛 모양 메모에도 한다. 한 건만 겹치고 40자 미만이면(다른 때의 「응」) 빼지 않는다.
    문구가 고정된 글(하트비트와 「할 일 없음」)은 다른 때의 것이어도 이어져 같으면 빠진다 — 글자가 같아 잃는 것은 횟수뿐이다.
  - 요약 글 · 「원본 기록」 줄 · 층 안내 · 4만 자 잘림 안내 줄은 건드리지 않는다. 줄이다 오류가 나면 저장된 그대로 붙는다.
  - config: `session_recent_full_turns`(8) · `session_recent_older_user_chars`(1500) · `session_recent_older_auto_chars`(400) · `session_recent_older_reply_chars`(400).
    **끄기 `session_recent_taper: false`** + 데몬 재시작 — 다음에 열리는 세션부터 메시지가 저장된 크기 그대로 붙는다(저장분에서 뺀 것이 없어 되돌릴 것이 없다.
    겹친 메시지 빼기는 잃는 것이 없어 계속 한다). 줄였으면 로그에 `[memo] <담당> view <저장 글자 수> → <붙인 글자 수> chars` 가 남는다.
  - 측정(coo #1621, 메모 있는 세션 323 · 호출 20,434 — 옛 모양 메모를 줄였다고 치고 잰 값): 메모 −34% · 호출당 약 −4천 토큰. 12-27 확인: 저장돼 있던 옛 모양 메모
    355개는 겹침만 빠져 −9%(바뀐 글자는 뺀 구간뿐). 실제 대화 160개 담당분을 새 모양으로 만들어 보면 한 층 −25% · 두 층 −53%, 조각 수 = 메시지 수.
- **CLI 자동 압축 창**: config `claude_auto_compact_window`(토큰)를 두면 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` 로 Claude Code 가 그 근처에서 같은 세션 안에서
  압축한다(기본 모델 창 1M — 실측 24건 전부 96.5만+에서 압축). 기본 미설정, 값은 Sean 결정.

## SecretsSyncer — 환경변수 싱크

```
매 60초 → GET /api/secrets?raw=true (API 프록시)
  ↓ 유저 시크릿 + OAuth 토큰 (환경변수 형태로)
  ↓
~/.claude-daemon/.env.secrets 작성 (퍼미션 0o600)
  ↓
os.environ에 주입 → Claude 서브프로세스 상속
```

포함되는 환경변수:
- 유저가 직접 설정한 시크릿
- `GOOGLE_REFRESH_TOKEN`, `GOOGLE_ACCESS_TOKEN`
- `NOTION_ACCESS_TOKEN`, `NOTION_API_TOKEN`
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` (앱 자격증명)

## DocsSyncer — 제거됨

DocsSyncer는 제거되었다. docs는 DB 싱크 없이 Home Portal API가 로컬 파일을 직접 서빙한다.
`docs_state.json`은 레거시 파일로 남아 있지만 사용되지 않는다.

## HeartbeatThread — 반복 작업

```
매 60초 → GET /api/bot/tasks (API 프록시)
  ↓ 활성 시간대 확인 (active_hours) — 창 밖이면 next_run_at 을 다음 창 시작으로 미루고 로그 1줄
  ↓ max_runs 확인
  ↓ 프로젝트 busy 확인
  ↓
"[heartbeat] HEARTBEAT.md를 확인하고 할 일이 있으면 처리해줘"
  → POST /api/bot/message로 주입 (inject_system_message, api.py)
  ↓
next_run_at = 예정 시각 + interval (깬 시각 기준 아님, 2026-10-21), run_count 증가
```

## ManagerThread — 자율 점검

### 사이클

```
1. 딥 태스크 큐 확인 (/do 명령)
2. 재시도 큐 확인 (실패한 프로젝트)
3. 라운드 로빈 프로젝트 점검
   → Scout (1턴: 문제/개선점 식별)
   → Triage (AUTO/ASK/SKIP 결정)
   → Execute (승인 시 실행, 멀티턴 지원)
```

### 워크플로우 설정 (`~/.claude-daemon/workflows/*.md`)

```yaml
---
project: peter-voice
scout:
  focus: [bugs, performance]
  auto_fix: false
agent:
  autonomous: false
  max_turns: 3
---
프로젝트별 점검 가이드라인...
```

## AutoUpdater — Git 기반 자동 배포

파일: `scripts/daemon/syncers/auto_updater.py`

### 배포 구조

```
개발 (Sean Mac Mini)
│
├─ 웹앱 코드 변경 (sonolbot_web, PRIVATE)
│   └─ git push → GitHub → Vercel 자동 배포 ✅
│
└─ 데몬 코드 변경 (petervoice-daemon, PUBLIC)
    └─ git push → GitHub
        └─ 각 머신의 AutoUpdater가 5분마다 git fetch
            └─ 새 커밋 감지 시 git pull → 데몬 자동 재시작 ✅
```

**핵심: 각 레포에 `git push`만 하면 자동 배포.**
- 웹앱: `sonolbot_web` → Vercel
- 데몬: `petervoice-daemon` → 고객 머신 AutoUpdater

### 동작 흐름 (5분 주기)

```
1. git fetch origin main
2. 로컬 HEAD vs origin/main HEAD 비교
3. 다르면:
   a. git pull --ff-only origin main (fast-forward만 허용)
   b. requirements.txt 변경 감지 시 → pip install -r requirements.txt
   c. shutdown_event.set() → launchd가 10초 후 자동 재시작
4. 같으면: 패스
```

### 안전장치

- **fast-forward only**: 로컬 수정이 있으면 pull 거부 → 충돌 방지
- **연속 실패 3회**: 자동 일시 중단 + 로그 경고
- **30초 지연 시작**: 데몬 초기화 완료 후 첫 체크

### Claude·Codex CLI 교체 시점 — `CliUpdatePolicy` (2026-11-16)

매 5분 사이클에 CLI(npm 전역 패키지) 최신 버전도 확인하지만, **설치는 아래 조건에서만** 한다 (`daemon/syncers/auto_updater.py`, 시험 `scripts/test_auto_updater_policy.py`):

- 데몬 시작 뒤 `cli_update_boot_grace_sec`(기본 900초) 안에는 하지 않는다 — 11/15 부팅 32초 뒤 npm 설치·Codex 재설치가 넘친 기계를 더 눌렀다.
- 턴이 도는 중(`globals.turns_inflight > 0`)에는 미룬다. 새 버전을 처음 본 뒤 `cli_update_max_defer_sec`(기본 6시간)가 지나면 그래도 한다. 이유: `npm install -g` 는 옛 패키지를 치운 뒤 새것을 깔아 수십 초 동안 실행 파일이 없다.
- 설치가 실패한 버전은 `cli_update_retry_sec`(기본 6시간) 동안 다시 시도하지 않는다(다른 버전이 나오면 바로). 전엔 같은 버전을 5분마다 283회/일 실패·롤백하며 매번 공백을 만들었다.
- **플랫폼 패키지(`@anthropic-ai/claude-code-darwin-arm64` 등)를 전역에 따로 깔지 않는다.** 본체의 optionalDependencies 로 따라온다. 전역 최상위에 따로 있으면 설치 전에 `npm rm -g` 로 치운다 — 2.1.32x 의 `install.cjs` 는 두 벌이면 "Two copies of the native package" 로 설치를 거절한다(11/10~15 실패 원인). 설치 뒤 실행이 안 되면 공식 처방(본체·플랫폼 둘 다 지우고 재설치)을 한 번만 더 해 보고, 그래도 안 되면 ERROR 로그와 수동 명령을 남긴다.
- **복구는 업데이트와 다른 규칙이다 (2026-11-17).** `claude` 실행 파일이 없거나(`Errno 2`) `--version` 이 두 사이클 연속 실패하면 장애로 보고, 턴 유무·6시간 백오프를 기다리지 않고 **바로 공식 처방으로 다시 깐다**(스트레이 플랫폼 패키지·죽은 npm 의 `.claude-code-XXXX` 찌꺼기·본체를 지우고 `npm i -g @anthropic-ai/claude-code@최신`). 부팅 완충(`cli_update_boot_grace_sec`)과 `cli_repair_retry_sec`(기본 30분, 복구 시도 간격)만 지킨다. 로그 `[updater] Claude CLI binary missing (Errno 2) — repairing now …` → `Claude CLI repaired: 2.1.326`. 배경: 11/15~16 고객 맥 3곳(안형수·박태준·이정욱 테넌트)에서 설치가 아래 타임아웃에 죽어 실행 파일이 사라졌는데, 전 코드는 `claude --version` 실패를 「건너뜀」으로 처리해 30~36시간 동안 아무도 다시 깔지 않았다(사고 기록 `docs/incidents/2026-11-17-claude-cli-missing-npm-timeout.md`).
- **있는데 못 도는 실행 파일 (2026-12-05).** `claude --version` 이 `OSError`(글자 파일 `Errno 8` 등)로 못 뜨는 것도 복구 대상이다 — 전에는 이 예외가 점검 밖으로 빠져나가 `CLI update check failed (non-blocking)` 만 5분마다 찍혔다(안형수 대표 맥 85분 정지, `docs/incidents/2026-12-05-claude-cli-stub-errno8.md`). 두 번 연속이고 처음 본 뒤 60초가 지나면 깨끗한 재설치, 우리 설치 직후에 깨진 것이면 같은 점검에서 바로. 실행 확인이 10초 안에 안 끝나면 「모름」으로 두고 세지 않는다. 다른 npm 이 claude-code 를 설치 중이면 끝나길 기다리고(설치 상한까지), **전역 npm 폴더가 다른 OS 계정 것이면 복구 · 업데이트를 시도하지 않고** `cannot repair from this account … owner=<계정>` 을 남긴다(한 맥에서 두 계정이 실행 파일 하나를 같이 쓰는 경우 — 주인 계정 쪽에서 고친다).
- **설치 상한은 `cli_install_timeout_sec`(기본 900초, 바닥 300초).** 전엔 180초였고 고객 맥에서는 `npm install -g @anthropic-ai/claude-code` 가 3~5분 걸린다(플랫폼 바이너리 138MB). 상한에 걸려 npm 을 죽이면 옛 패키지는 치워지고 새 패키지의 실행 파일 링크는 안 만들어진 채 남는다 — 그래서 상한을 넉넉히 두고, 데몬 종료 드레인도 설치가 진행 중이면(`globals.cli_install_inflight`) 끝날 때까지 기다린다(자발 종료·재시작 한정. `launchctl stop` 은 plist `ExitTimeOut` 120초 뒤 launchd 가 죽인다). 그래도 죽었으면 위 복구가 30분 안에 다시 깐다.
- Codex 「설치돼 있는데 안 돎 → 재설치」 복구는 부팅 완충 중·첫 관측에서는 하지 않는다(두 사이클 연속 관측 뒤). codex 가 애초에 없는 기계(실행 파일도 npm 전역 목록에도 없음)는 건너뛴다(11/17 — 전엔 매 5분 `Errno 2 'codex'` 경고를 남겼다).
- 로그: `[updater] Claude CLI 2.1.325 available — deferred (3 turn(s) in flight)`(같은 사유는 한 번만) · `… update failed: … — next try for 2.1.325 in 6h` · `removing stray top-level @anthropic-ai/claude-code-darwin-arm64`.

### config.json 설정

```json
{
  "auto_update_enabled": true,   // 자동 업데이트 ON/OFF (신규 설치 기본 true)
  "update_branch": "main"        // 따라갈 브랜치
}
```

### 배포 절차

| 시나리오 | 방법 |
|----------|------|
| 일반 배포 | `git push` → 끝. 5분 내 모든 머신 자동 반영 |
| 즉시 배포 | `./scripts/push-daemon-ssh.sh` (SSH로 git pull + 재시작) |
| 긴급 복구 | SSH 접속 → `git pull --ff-only` → `launchctl stop` |

### push-daemon-ssh.sh (수동 배포)

파일: `scripts/push-daemon-ssh.sh`

```bash
./scripts/push-daemon-ssh.sh            # 실제 배포
./scripts/push-daemon-ssh.sh --dry-run  # 확인만
```

고객 목록 형식: `"user@host:os:service_name:repo_path:ssh_opts"`

AutoUpdater가 켜진 후에는 긴급 상황에서만 사용.

### 기존 고객 활성화

`~/.claude-daemon/config.json`에 추가:
```json
"auto_update_enabled": true,
"update_branch": "main"
```

### 확인 명령어

```bash
# AutoUpdater 로그
tail -f ~/.claude-daemon/daemon.log | grep updater

# 원격과 버전 차이 확인
git fetch origin main && git log --oneline HEAD..origin/main
```

### 폐기된 방식

- `deploy-daemon.sh` + `daemon_releases` 테이블: Supabase에 단일 파일 업로드 방식 → Git 기반으로 대체, 삭제됨
- `daemon.zip` 배포: 초기에 ZIP으로 데몬 배포 → `git clone petervoice-daemon`으로 대체
- `sonolbot_web` 모노레포: 웹+데몬 통합 레포 → `petervoice-daemon` (PUBLIC) + `sonolbot_web` (PRIVATE)으로 분리
- Supabase 직접 접근: `supabase_url`/`supabase_key`로 REST API 직접 호출 → API 프록시(`/api/bot/*`)로 전환

## SessionHealthChecker — 세션 건강 리포트 (2시간)

파일: `scripts/daemon/health.py`

> ⚠️ **SessionHealthChecker 의 Stall Detection(30분마다 대화 스니펫을 모아 session-manager 가 미완료 작업을 판단하고 `[stall-check]` nudge 를 보내던 기능)은 2026-07-16 커밋 `f5c69b3` 로 제거됐다.**
> 이유: 매시간 모든 세션의 스니펫을 Claude 에 보내고 연달아 nudge 를 쏴서 워커가 claude 프로세스를 여러 개 동시에 띄웠다.
> 지금 코드에는 `_check_stalls`·`stall_check_report` 가 없다. "대화 맥락을 읽고 깨우는" 자동 복구는 없지만, 워커 스레드 사망 감시·턴 타임아웃 후속 처리 등 다른 자동 복구는 별개로 남아 있다. 유저 대응 절차는 유저 매뉴얼 18장(맥: 데몬 재시작 → 강제 재시작 요청 → 문제 신고 / 클라우드: `데몬 진단` → 문제 신고).

이 스레드에 남은 것은 **2시간 주기 세션 건강 리포트** 다. 초기 대기 30분 후 루프를 시작하고, 60초마다 tick 하며 주기 도달 시 실행한다.

```
2시간마다:
  1. 활성 세션 목록(프로젝트별 메시지 수·미사용 시간·수명) 수집
  2. session-manager 프로젝트에 리포트 전송 (subtype: "session_health_report")
  3. session-manager(Haiku)가 세션 TTL 관리·리셋 제안·좀비 세션 정리를 판단
```

### session-manager 프로젝트

session-manager는 **Haiku 모델**의 Claude Code 세션으로, 세션 건강 관리를 담당한다.

**자동 생성**: `_ensure_session_manager()`가 첫 실행 시 프로젝트 존재 여부를 확인하고, 없으면 자동 생성한다:
1. `GET /api/projects` → session-manager 존재 여부 확인 (결과 캐싱)
2. 없으면 → `POST /api/projects`로 프로젝트 생성
3. `PUT /api/projects`로 모델을 haiku로 설정
4. `PUT /api/prompts`로 세션 관리 프롬프트 자동 주입
   (프롬프트는 `health.py`의 `_SESSION_MANAGER_PROMPT` 클래스 변수에 내장)

## 멀티 계정 (Claude Code Account Switching)

Claude Code Max 플랜의 주간 사용량 한도를 관리하기 위해, 프로젝트별로 다른 Claude Code 계정을 선택할 수 있다.

### 왜 필요한가

Claude Code Max 플랜은 주간 사용량 제한이 있다. 프로젝트가 많으면 한 계정으로 일주일을 버티기 어렵다. 두 번째 Claude Code 계정(다른 이메일로 가입)을 추가하고, 프로젝트를 나눠서 배분하면 실질적으로 사용량이 2배가 된다.

### 현재 환경 비교: Sean vs Willy

**Sean (2계정 운영 중)**

```
~/.claude/                      ← 기본 계정 (default)
~/.claude-account-b/.claude/    ← 두 번째 계정 (secondary)
~/.claude-daemon/config.json    ← accounts 설정 있음
```

```json
// Sean의 config.json (accounts 부분)
{
  "accounts": {
    "secondary": {
      "config_dir": "~/.claude-account-b/.claude"
    }
  }
}
```

> **Q: 계정이 2개인데 왜 accounts에는 1개만?**
>
> 기본 계정(`~/.claude/`)은 Claude Code가 원래 사용하는 경로라서 등록할 필요가 없다.
> accounts에는 **기본이 아닌 추가 계정만** 등록한다.
>
> - 프로젝트 설정이 `default` → `~/.claude/`를 그냥 씀 (accounts 조회 안 함)
> - 프로젝트 설정이 `secondary` → accounts에서 `config_dir` 찾아서 환경변수로 전달

프로젝트 분배 현황 (41개 프로젝트):
```
default    계정: general, to-do, tl, danguen-hunter, ship-flip, dokbo 등 (22개)
secondary  계정: peter-voice, cocktail, thegrim, signalflow, evolution 등 (19개)
```
→ 사용량이 많은 핵심 프로젝트를 secondary에 분산

**Willy (1계정 — 아직 추가 안 함)**

```
~/.claude/                      ← 기본 계정뿐
~/.claude-daemon/config.json    ← accounts 설정 없음
```

프로젝트: general, willy, crewariworks 등 — 전부 default 계정 사용

### 계정 추가 가이드 (Willy 기준 step-by-step)

#### 1단계: 두 번째 Claude Code 구독

- 다른 이메일로 Anthropic 계정 가입
- Claude Code Max 플랜 구독
- 이 계정의 이메일/비밀번호를 기억해둘 것

#### 2단계: 두 번째 계정용 폴더 만들기

Mac 터미널에서:

```bash
mkdir -p ~/.claude-account-b/.claude
```

#### 3단계: 두 번째 계정으로 Claude Code 인증

```bash
# 두 번째 계정 폴더를 지정해서 Claude CLI 실행
CLAUDE_CONFIG_DIR=~/.claude-account-b/.claude claude

# → 브라우저가 열리면 두 번째 이메일로 로그인
# → 인증 완료 후 claude를 종료해도 됨 (/exit)
```

인증이 끝나면 `~/.claude-account-b/.claude/` 안에 `.claude.json`, `credentials.json` 등이 생긴다.

#### 4단계: config.json에 계정 등록

`~/.claude-daemon/config.json`을 열어서 `accounts` 항목 추가:

```json
{
  "api_key": "pv_xxxx",
  "api_url": "https://peter-voice.vercel.app",
  "bot_name": "Peter",

  "accounts": {
    "secondary": {
      "config_dir": "~/.claude-account-b/.claude"
    },
    "kim": {
      "config_dir": "~/.claude-accounts/kim",
      "email": "kim@example.com",
      "relogin": "terminal"
    }
  },

  ... (나머지 설정)
}
```

- `"secondary"` — 계정 이름(라벨). 프로젝트·브랜치의 `account` 값으로 쓴다. 원하는 이름 사용 가능
- `"config_dir"` — 3단계에서 인증한 폴더 경로
- `"email"` — (선택) 이 폴더의 주인 계정. 값만 적는다(자격증명 아님). 재로그인 안내문에 「누구 계정으로」를 적고, 턴을 띄울 때 폴더의 로그인 계정과 대조해 다르면 그 방에 경고 1회(턴은 돈다)
- `"relogin"` — (선택) `"chat"`(기본, 지금 동작) 또는 `"terminal"`: 그 폴더는 채팅·설정 화면 재로그인을 띄우지 않고 「본인이 터미널에서 로그인하세요」 안내만 보낸다. 팀원 폴더용(아래 절)
- 기본 계정(`~/.claude/`)은 여기에 넣지 않는다 — Claude Code가 알아서 쓰는 경로이므로 추가 계정만 등록
- 저장하면 **재시작 없이** 다음 턴부터 반영된다(2026-11-18부터 config.json 의 `accounts` 를 mtime 으로 다시 읽는다)

#### 5단계: 프로젝트(또는 브랜치)에 계정 라벨 걸기 — API

화면 칸은 없다(2026-11-11 확인 — 설정 모달은 값을 보내기만 하고 「계정 드롭다운」을 그리지 않는다). API 키로 건다:

```bash
API_URL=$(python3 -c "import json; c=json.load(open('$HOME/.claude-daemon/config.json')); print(c.get('api_url','https://www.peter-voice.site'))")
API_KEY=$(python3 -c "import json; print(json.load(open('$HOME/.claude-daemon/config.json'))['api_key'])")
# 프로젝트
curl -s -X PATCH "$API_URL/api/projects" -H "X-Api-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"id": "willy", "account": "secondary"}'
# 브랜치 (2026-11-18부터 — 값이 없으면 부모 브랜치 → 루트 프로젝트 순으로 상속, 빈 문자열 = 상속으로 되돌림)
curl -s -X PATCH "$API_URL/api/branches/123" -H "X-Api-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"account": "kim"}'
```

계정이 바뀐 방은 다음 턴에 세션이 한 번 리셋된다(정상 — 이전 대화 요약이 주입된다). 사용량이 많은 프로젝트를 secondary로 옮기면 된다. 예시:

```
default 유지:    general (기본), system-admin
secondary 이동:  willy (메인 업무), crewariworks (개발)
```

#### 6단계: 확인

프로젝트에 아무 메시지나 보내보면 된다. 데몬 로그에서 확인 가능:

```bash
tail -20 ~/.claude-daemon/daemon.log | grep account
# → "project=willy, ... account=secondary" 같은 로그가 보이면 성공
```

### 작동 원리

```
유저가 메시지 전송
  → 데몬이 계정 라벨을 해석 (브랜치 account → 부모 브랜치 사슬 → 루트 프로젝트 설정, 전부 null이면 "default")
  → config.json의 accounts에서 config_dir 조회 (mtime 감시 — 재시작 없이 반영)
  → CLAUDE_CONFIG_DIR 환경변수를 설정한 채로 Claude CLI 실행
  → Claude CLI가 해당 폴더의 인증 정보를 사용
```

프로젝트의 계정 설정이 바뀌면 데몬이 자동으로:
1. 현재 세션 컨텍스트 저장 (대화 요약)
2. 세션 리셋 — 이전 계정의 세션은 새 계정에서 무효
3. 다음 메시지부터 새 계정으로 새 세션 시작

### 웹 UI

- 계정 라벨 칸은 화면에 없다 — 프로젝트·브랜치 모두 위 5단계의 API 로 건다(수요가 보이면 화면 칸을 함께 만든다)
- 프로젝트 목록에서 계정이 지정된 프로젝트는 보라색 뱃지 표시
- 브랜치는 자기 `account` 가 없으면 부모(브랜치 사슬 → 루트 프로젝트)의 계정을 따른다

### 팀원 방 하나 열기 — 「그 폴더의 로그인은 그 사람 것」 (2026-11-18, 결정 카드 823 기본값 A)

팀 고객의 팀원 방은 브랜치다. 팀원마다 **자기 계정 폴더**를 두고, 그 폴더의 로그인은 본인이 터미널에서 한다(채팅 재로그인 링크를 쓰지 않는다 — Claude 약관 준수 판정 ②·§3(d)). 설정이 없는 폴더·고객은 아무것도 바뀌지 않는다.

1. 소유자 맥에서 폴더를 만들고, 팀원이 **그 자리에서 자기 브라우저로** 로그인한다:
   `mkdir -p ~/.claude-accounts/<이름>` → `CLAUDE_CONFIG_DIR=~/.claude-accounts/<이름> claude auth login`
2. `config.json` 의 `accounts.<이름>` 에 `config_dir`·`email`·`"relogin": "terminal"` 을 적는다(4단계 예시의 `kim`). 재시작 불필요
3. 팀원 방(브랜치)에 라벨을 건다: `PATCH /api/branches/{id}` body `{"account": "<이름>"}` (5단계). 그 방의 세션이 1회 리셋된다(정상). 방을 루트 프로젝트로 따로 만들었다면 `PATCH /api/projects` 의 `account`
4. 팀원은 그 방에서만 말한다. 소유자·다른 담당자는 그 방에 하트비트·릴레이·칸반을 걸지 않는다(안내로 지킨다, 코드 차단 없음)
5. 약 29일 뒤 로그인이 만료되면 데몬이 그 방에 **터미널 안내문**을 보낸다(링크 없음, 데몬 로그 `[relogin] … terminal-only`). 팀원이 1의 명령을 다시 실행하고 방에 말을 걸면 이어진다. 「재로그인」을 입력해도 같은 안내만 온다
6. 그 폴더에 다른 사람 계정이 로그인돼 있으면(email 과 다름) 턴은 돌되 방에 경고가 1회 온다 — 맞는 계정으로 다시 로그인하면 사라진다

되돌리기: `accounts.<이름>` 의 `relogin` 칸을 지우면 그 폴더는 채팅 재로그인(지금 동작)으로, 브랜치 `account` 를 `""` 로 PATCH 하면 부모 계정으로 돌아간다.
한계: 팀원 폴더의 로그인 만료일은 사용량 보드(`login_expires_at`)에 안 잡힌다(기본 계정만 잼). 계획서: peter-voice `docs/plans/2026-11-11-team-member-folder-terminal-login.md`.

### 트러블슈팅

| 증상 | 원인 | 해결 |
|------|------|------|
| 계정 전환 후 이전 대화 맥락이 없다 | 정상 — 계정이 바뀌면 세션이 리셋됨 | 이전 대화 요약이 자동 주입되므로 맥락은 유지됨 |
| "authentication required" 에러 | config_dir 폴더에서 인증을 안 했음 | 3단계 다시 수행: `CLAUDE_CONFIG_DIR=... claude` |
| 라벨을 걸었는데 기본 계정으로 돈다 | config.json `accounts.<라벨>` 이 없거나 라벨 오타 | 4단계 확인(저장 뒤 다음 턴부터 반영, 재시작 불필요). 로그 `account=<라벨>` 로 확인 |
| 팀원 방에 재로그인 링크가 안 오고 터미널 안내만 온다 | 정상 — 그 폴더가 `relogin: "terminal"` | 본인이 터미널에서 `CLAUDE_CONFIG_DIR=… claude auth login` |
| 「다른 계정이 로그인돼 있다」 경고가 방에 온다 | 폴더의 로그인 계정 ≠ `email` | 그 폴더에서 맞는 계정으로 다시 로그인(턴은 그동안도 돈다) |
| 계정을 바꿨는데 반영이 안 된다 | — | 다음 메시지부터 반영됨 (설정은 매번 fetch) |
| 두 계정 다 한도가 찼다 | 주간 리셋 대기 | 리셋까지 대기, 또는 3번째 계정 추가 |
| config_dir 경로에 오타 | 폴더를 못 찾아서 인증 실패 | `ls ~/.claude-account-b/.claude/` 로 폴더 존재 확인 |

---

### 채팅에서 클로드 로그인 시작 — 어떤 말에 링크가 나가나 (2027-01-02)

- **바로 링크**: 「클로드 로그인」 · 「재로그인」 · 「클로드 연결」 · `/login` 처럼 클로드를 가리키는 것이 분명한 말(공백 · 대소문자 · 끝 문장부호 무시). 유저가 입력해 시작한 안내는 「만료되었습니다」라고 말하지 않고, 10분이 지나 닫혀도 「쓰던 로그인은 바뀌지 않았습니다」라고 알린다.
- **평소 대화**: 「로그인」 · 「연결」 · 「인증」 · 「로그인해줘」 한 단어. 다른 사이트 이야기일 수 있다(2026-12-30 숨고 로그인 이야기 중 「로그인?」에 클로드 만료 안내가 나갔다). 로그인이 정말 끝났으면 그 턴이 인증 오류로 끝나 링크가 나간다. 그 방에서 로그인 링크를 보낸 뒤 10분 안이면 이 말에도 링크를 다시 보낸다.
- 낱말 목록은 `daemon/relogin.py` 와 `cloud_daemon.py` 두 곳에 같은 사본이 있다(시험 `scripts/test_login_words.py` 가 대조).

### 설정 화면 「Claude 재로그인」 (설정 → 연결) — 2026-12-19 정리

채팅의 「재로그인」과 같은 엔진(`daemon/relogin.py`)을 쓴다. 웹이 `user_status.relogin_state` 에 요청을 적으면 데몬(`daemon/relogin_settings.py`)이 5초마다 보고 `claude auth login` 을 띄워 링크를 돌려준다. 로그인하는 폴더는 기본 계정(계정 자리가 걸려 있으면 그 자리)이다.

- 상태: `requested`(화면) → `starting` → `url_ready`(링크) → `code_submitted`(화면) → `verifying` → `done`/`failed`. `null` 은 유저의 [취소] — 데몬이 띄워 둔 로그인 프로세스를 끝낸다.
- **방금 누른 쪽이 이긴다**: [재로그인 시작]을 누를 때 앞선 로그인(취소 직후의 것 · 인증 만료로 채팅에 먼저 뜬 것)이 살아 있으면 그것을 끝내고 새 링크를 만든다. 끝낸 것이 채팅 재로그인이면 그 채팅에 「이 채팅에서 진행하던 로그인은 멈췄다」 한 줄이 간다. 서버에 「starting」을 쓰지 못하면(통신 끊김) 앞선 로그인을 끊지 않고 5초 뒤 다시 한다 — 먼저 끊고 새 로그인을 못 띄우면 둘 다 잃는다.
- **늦은 알림은 쓰지 않는다**: 취소되거나 새 요청으로 바뀐 옛 로그인이 뒤늦게 보내는 링크·결과는 DB 에 쓰지 않는다(로그 `late '…' from a login that was cancelled or replaced — not written`). 새 요청이 죽은 링크나 가짜 「완료」를 받지 않게 하는 장치다.
- 화면에 보이는 상태는 DB 값 그대로가 아니다(웹 `lib/relogin.ts`): 완료 · 실패는 10분만 보이고, 데몬이 60초 안에 요청을 받아 가지 않으면 「비서가 응답하지 않아요」, 데몬이 쥐고 멈춘 상태(재시작 · 통신 끊김)는 제한 시간이 지나면 실패로 보인다.
- **클라우드 계정에는 이 버튼이 없다** — 받아 줄 데몬이 없어 채팅의 「재로그인」으로만 한다(화면에 그 한 줄만 보인다).
- 기기(한 계정 · 여러 기기)의 로그인은 이 화면으로 못 한다. 계정 줄은 본기기 것이다 — 기기는 그 기기 프로젝트의 채팅에서 「재로그인」.

| 증상 | 원인 | 확인 · 해결 |
|------|------|------|
| 「비서가 응답하지 않아요」 | 맥이 꺼졌거나 데몬이 멈춤 · 옛 판 데몬이 앞선 로그인(최대 10분)에 묶임 | 데몬 생존(`user_status.last_heartbeat`) → 살아 있으면 채팅에 「재로그인」 |
| 링크는 떴는데 코드를 넣으면 실패 | 다른 링크(채팅에 온 옛 링크)의 코드 · 10분 경과 · 그 사이 데몬 재시작 | [다시 시도]로 새 링크를 받아 그 링크로 로그인 |
| 방금 됐는데 화면이 처음 상태 | 완료 표시는 10분만 보인다 | 정상. 데몬 로그 `[relogin] login successful` 로 확인 |

로그: `[relogin-settings] engine started` → `url_ready -> DB` → `code injected` → `done -> DB`. 그 밖에 `new request supersedes an active …`(앞선 로그인을 끝냄), `DB said … but no such login is running here`(재시작 등으로 어긋난 상태를 닫음). 시험: `python3 scripts/test_relogin_settings.py`(가짜 CLI, 실제 로그인은 건드리지 않는다).

## launchd 관리

### 시작/중지

launchd 라벨은 설치 세대에 따라 다르다: **고객 설치본 = `com.petervoice.daemon`** (install.sh·willy-install.sh·onboarding_daemon.py 기준), 일부 개발 머신(Sean·Joory) = `com.petervoice.claude-daemon`. `launchctl list | grep petervoice`로 확인.

```bash
# 데몬 시작 (라벨에 맞는 plist 사용)
launchctl load ~/Library/LaunchAgents/com.petervoice.daemon.plist

# 데몬 중지 (10초 내 자동 재시작) — 라벨 폴백 포함
launchctl stop com.petervoice.daemon 2>/dev/null || launchctl stop com.petervoice.claude-daemon

# 지연 재시작 (현재 응답 완료 후)
(sleep 5 && (launchctl stop com.petervoice.daemon 2>/dev/null || launchctl stop com.petervoice.claude-daemon)) &
```

### 재시작 트리거

| 트리거 | 메커니즘 |
|--------|----------|
| `/restart` 명령 | restart_requested → exit(1) → launchd 재시작 |
| AutoUpdater | 새 버전 감지 → 교체 → exit(1) |
| 웹 UI Force Restart | user_status.force_restart → exit(1) |
| Worker 스레드 사망 | 메인 스레드 watchdog → exit(1) |
| cloudflared 프로세스 사망 | 60초마다 헬스체크 → `_ensure_home_portal()` 자동 복구 |

### 주의사항

- **절대 `pkill`, `kill`, `killall`로 직접 종료하지 말 것** → PID 파일 정리 실패
- 반드시 `launchctl stop`을 사용
- 지연 재시작으로 현재 응답 전달 보장

## Cloudflare 터널 자동 복구

데몬 메인 루프의 watchdog이 60초마다 Cloudflare 터널 상태를 점검하고 자동 복구한다.

### 터널 토큰 복구 (`_fetch_tunnel_token_from_cf`)

`config.json`에 `cloudflare_tunnel_id`는 있지만 `cloudflare_tunnel_token`이 누락된 경우:
1. `CLOUDFLARE_API_TOKEN` 환경변수로 Cloudflare API 호출
2. 계정 ID 조회 → 기존 터널 토큰 가져오기
3. 복구된 토큰을 `config.json`에 저장
4. 실패 시에만 새 터널을 생성

### cloudflared 프로세스 헬스체크 (`_check_cloudflared_health`)

메인 루프에서 60초(`watchdog_tick % 60`)마다 실행:
1. `pgrep -f "cloudflared.*tunnel.*run"`으로 프로세스 생존 확인
2. 프로세스가 죽어 있으면 `_ensure_home_portal()` 재호출하여 자동 복구
3. `home_portal_enabled=false`인 경우 체크 스킵

### 복구 시나리오

| 상황 | 동작 |
|------|------|
| `cloudflared` plist 삭제됨 | 헬스체크가 감지 → plist 재생성 + `launchctl bootstrap` |
| `cloudflare_tunnel_token` 누락 | Cloudflare API로 기존 토큰 복구 → config 저장 |
| `cloudflared` 크래시 | 헬스체크가 감지 → `_ensure_home_portal()` 재실행 |
| `CLOUDFLARE_API_TOKEN` 없음 | 토큰 복구 불가 → 새 터널 생성 시도 |
