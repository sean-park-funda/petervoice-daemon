"""턴 디스패처 — 워커 풀의 칸(max_concurrent)은 '실제로 도는 턴'만 쓴다 (2026-11-03).

배경: 전에는 폴링한 메시지를 전부 ThreadPoolExecutor 에 넣고, 스레드 안에서 담당(project) 잠금을 잡았다.
그래서 같은 담당에게 메시지가 몰리면 줄 선 메시지들이 칸을 하나씩 쥔 채 잠금을 기다렸다.
실측 11/03 12:14 (Sean 맥, 12칸): 실제 실행 3개 · 잠금 대기 9개(그중 6개가 한 담당에 몰린 자동 릴레이) ·
칸도 못 받은 대기 11개 → 사람 메시지가 16분을 기다렸다. 하루 실제 동시 실행은 평균 3.2개, 최대 7개였다.

규칙:
- 담당(project 키)마다 한 번에 한 턴. 그 담당의 다음 메시지는 스레드를 쥐지 않고 이 대기열에 남는다.
- 사람 메시지가 자동 메시지(릴레이·하트비트·stall-check 등)보다 먼저 간다 — 담당이 달라도, 같은 담당 안에서도.
  같은 종류끼리는 도착 순.
- 예외(2026-11-16, axl 작업대 카드 839 E): 작업대 실무자 글은 릴레이 길로 오지만 사람이 친 글이라 사람 메시지로 센다
  (WORKBENCH_HUMAN — 릴레이 머리 바로 뒤에 `[작업대 대화] ` 가 올 때만). 11/03 11:35~12:13 맥 전체 칸 부족 때 실무자 글
  4건이 예비 칸을 못 쓰고 하트비트·팀장 릴레이 뒤에 서서 3분 넘게 기다렸다 — 재발 막기.
- 사람 예비 칸(reserve): 자동 턴은 동시에 (max_workers - reserve)개까지만 돈다. 사람 턴은 max_workers 까지.
  자동 턴이 칸을 다 채워도 사람 메시지는 바로 시작한다.

쌓인 자동 메시지 합치기 · 대체 (2026-11-12, Sean 「둘 다 해」 — revenue-lab 이관):
- 배경: 담당당 한 턴이라 「A 가 맡아」 뒤에 「A 말고 B」 를 보내도 A 는 첫 알림만 들고 한 턴을 다 쓴 뒤에야
  둘째를 봤다(11/09 부산진 중복 답 1건, 11/09~12 넘김 9건). 바로잡는 메시지는 구조상 늘 늦었다.
- 합치기: 자동 턴을 시작할 때 같은 담당에게 대기 중인 **합칠 수 있는 자동 메시지**(릴레이·알림 — MERGE_PREFIXES)가
  더 있으면 도착순으로 한 통에 묶어 한 턴으로 돈다(구분선 + 각 통의 #id·시각). 「맡김」과 「취소」를 같은 턴에 보고
  턴 수도 준다. 하트비트는 「할 일 없음」 조용한 회차 판정이 입력 1건 기준이라 묶지 않고, [매니저] 는 자기 1문1답
  흐름이 있어 묶지 않는다. 첨부·댓글(reply_to)·암호화 메시지도 따로 돈다. 사람 메시지는 절대 묶지 않는다.
  config `merge_auto_messages`(기본 true) · `merge_auto_max`(기본 10통).
- 대체: 릴레이 metadata.supersede 키(예: "room:241574666")가 붙은 메시지가 들어오면, 같은 담당 대기열에 있는
  같은 키의 옛 메시지는 빼고 on_superseded 콜백(워커: 처리완료 마킹)으로 넘긴다. 서버(/api/relay/message)도
  아직 안 집어간 옛 메시지를 같은 규칙으로 닫으므로, 데몬은 '이미 받아 와 줄 서 있는' 것만 맡는다.
  이미 시작된 턴은 어느 쪽도 막지 못한다 — 보내는 쪽 관문(revenue-lab 「담당 확인」)과 같이 쓴다.

부팅 직후 완충(boot grace, 2026-11-16 — 11/15 23:53 커널 패닉 → 자동로그인 → 2분 뒤 WindowServer 워치독 재크래시 사고):
- 기계가 막 켜진 직후(기동 시 uptime < `boot_grace_uptime_sec`, 기본 600초)에는 데몬 시작 뒤 `boot_grace_sec`(기본 180초)
  동안 **자동 턴**을 `boot_auto_lanes`(기본 1)개까지만 동시에 돈다. 사람 메시지는 평소대로(max_workers 까지) 바로 간다.
  부팅 때는 로컬 사이트 40여 개·감시 LaunchAgent 의 브라우저·업데이터 npm 이 한꺼번에 뜨므로, 중단됐던 긴 자동 턴
  (전사·크롤링)까지 즉시 재개하면 16GB 기계가 넘친다. 배포 재시작(따뜻한 기계)에는 적용하지 않는다.
- 재시작 복구 메시지의 머리말 `[안내: 직전 턴이 데몬 재시작으로 중단되었습니다. …]` 은 분류 전에 벗긴다 — 전에는 이 머리말
  때문에 복구된 릴레이·하트비트가 '사람 메시지' 로 분류돼 우선순위·예비 칸·묶기 규칙을 전부 건너뛰었다.
- 복구된 **묶음**(재시작 전에 이미 합쳐져 돌던 턴 — 큐에 합쳐진 메시지째 남는다)도 자동이다(2026-11-25). 본문 머리가
  「[자동 메시지 N건 묶음]」이라 머리말로는 안 잡히므로 `merged_ids` 로 판정한다. 다시 묶지 않고, 대체 키는 없으며,
  칸 하나라도 급한 패턴에 맞으면 급한 줄에 선다. 전에는 사람으로 세어져 사람 예비 칸을 긴 자동 턴이 차지했다.

급한 자동 메시지 먼저 (2026-11-25 — revenue-lab #946 카드 981: 숨고 고객 알림이 자동 줄 25통 뒤에서 20~45분 대기):
- 배경: 자동 칸(12칸 중 10)이 20~60분짜리 긴 턴(하부 5개 동시 작업·조사 하트비트)으로 차면, 고객이 기다리는 알림 릴레이도
  도착순 맨 뒤에 섰다. 11/25 11:00~15:50 자동 턴 164개의 대기 중앙값 22분(전 주 낮은 1~3분), 고객이 결제 요청을 20분에 5번 재촉.
- config `auto_priority_patterns`(정규식 목록, 기본 없음): 본문 **머리부터**(re.match — 복구 머리말은 벗긴 뒤) 맞는 자동 메시지는
  「급한 자동」으로 센다. 순서는 사람 → 급한 자동 → 나머지 자동(같은 종류끼리 도착순). 담당이 달라도, 같은 담당 안에서도.
  무엇이 급한지는 보내는 쪽이 아니라 **받는 기계의 주인이 config 로 정한다** — 보내는 쪽 표식으로 받으면 담당마다 자기 릴레이를
  급하다고 붙여 순서가 다시 무너진다. 머리에 보낸 담당까지 넣어 좁게 쓴다(예시 식은 매뉴얼 03 「급한 자동 메시지」).
- config `auto_priority_extra_lanes`(기본 0): 급한 자동 턴은 자동 칸이 다 차도 사람 예비 칸을 이만큼 빌려 시작한다. 사람 예비 칸은
  최소 1개 남긴다(예비 2 → 최대 1칸). 전체 동시 실행은 여전히 max_workers 를 넘지 않는다. 부팅 완충 중에는 빌리지 않는다.
- 급한 대우로 동시에 도는 턴은 자동 칸의 절반까지다. 넘으면 급한 메시지도 보통 자동처럼 도착순으로 선다 — 알림이 몰리거나 패턴을
  넓게 써도 하트비트·릴레이가 굶지 않는다. 같은 supersede 키로 급한 옛 메시지를 대체한 새 메시지는 급한 등급을 물려받는다.
- 묶기는 그대로다: 급한 메시지가 턴을 열 때 같은 담당에 쌓인 다른 릴레이·알림도 **도착순으로** 같이 묶인다(바로잡는 글을 놓치지 않게).
  그 담당이 이미 긴 턴을 돌고 있으면 그 턴이 끝나야 시작한다 — 담당당 한 턴 규칙은 넘지 않는다.
- 로그: 급한 자동 턴은 기다린 시간과 상관없이 `[queue] … started after Ns wait (…) [priority #급한 메시지 id]` 한 줄을 남긴다.
"""
import itertools
import re
import threading
import time
from datetime import datetime, timedelta, timezone

# 사람이 친 메시지가 아닌 것 — 본문 머리말로 판별한다 (서버가 종류 필드를 따로 주지 않는다).
AUTO_PREFIXES = ("[relay from:", "[heartbeat]", "[stall-check", "[외부 relay", "[자료수신", "[매니저]")
# 작업대(axl 작업대) 실무자 글은 릴레이 길로 오지만 사람이 친 글 — 사람 메시지로 센다 (2026-11-16, axl 카드 839 E).
# 릴레이 머리 `[relay from:…]` 바로 뒤(줄바꿈 뒤)에 `[작업대 대화] ` 가 올 때만. 시험 자리 `[시험 자리] `·대신 보기 `(○○ 시험) `
# 표식이 앞에 붙은 글, 작업대 깨우기 `[작업대 확인]`·`[작업 중지]`, 본문 중간에 같은 머리가 있는 다른 릴레이는 그대로 자동.
# 이 머리는 그 작업대만 쓰므로 다른 설치에는 영향이 없다.
WORKBENCH_HUMAN = re.compile(r"^\[relay from:[^\]\n]*\]\s*\[작업대 대화\] ")
# 한 턴에 묶을 수 있는 자동 메시지 — 릴레이·알림만 (하트비트·매니저 제외, 위 모듈 설명 참조)
MERGE_PREFIXES = ("[relay from:", "[외부 relay", "[자료수신", "[stall-check")
MERGE_MAX_DEFAULT = 10
# 사람 글 없이도 실행 중인 턴에 넣는 자동 메시지 (2026-12-01 · config stream_input_auto) — 우리 쪽 담당의 릴레이와 자료 수신 알림만.
# 다른 유저의 에이전트가 보낸 글(`[외부 relay`)은 돌고 있는 일에 끼워 넣지 않고 자기 턴으로 받는다. `[stall-check` 는 멈춘 일을
# 깨우는 글이라 도는 턴에는 뜻이 없다.
LIVE_AUTO_PREFIXES = ("[relay from:", "[자료수신")
MERGE_MAX_CHARS = 60_000   # 묶음 본문 상한 — 넘치면 나머지는 다음 턴
_KST = timezone(timedelta(hours=9))

# 데몬 재시작 복구가 원문 앞에 붙이는 머리말 (claude_daemon.py 가 같은 상수를 쓴다). 분류할 때는 벗긴다.
RESUME_NOTICE = (
    "[안내: 직전 턴이 데몬 재시작으로 중단되었습니다. "
    "이미 완료된 작업은 반복하지 말고, 중단 지점부터 이어서 진행한 뒤 결과를 보고하세요.]\n\n"
)
_NOTICE_RE = re.compile(r"^\s*\[안내:[^\]]*\]\s*")

# 급한 자동 메시지 판정이 보는 본문 앞 글자 수
PRIORITY_MATCH_CHARS = 400
# 묶음 본문의 칸 구분선 (merge_messages 가 쓰는 `━━━ i/n · #id · 시각 ━━━`)
_BUNDLE_SEP = re.compile(r"^━━━ \d+/\d+ · #[^\n]*━━━\n", re.M)

# 부팅 완충 기본값 (config 키와 같은 이름)
BOOT_GRACE_SEC_DEFAULT = 180
BOOT_AUTO_LANES_DEFAULT = 1
BOOT_GRACE_UPTIME_SEC_DEFAULT = 600


def body_text(msg: dict) -> str:
    """분류용 본문 — 복구 머리말(`[안내: …]`)을 벗긴 뒤 앞 공백을 뗀 텍스트."""
    text = msg.get("text") or ""
    return _NOTICE_RE.sub("", text, count=1).lstrip()


def is_bundle(msg: dict) -> bool:
    """merge_messages 가 만든 묶음인가 — 본문이 아니라 merged_ids 로 본다(사람이 같은 글을 붙여 넣어도 묶음이 아니다)."""
    ids = msg.get("merged_ids")
    return isinstance(ids, (list, tuple)) and len(ids) > 1


def bundle_part_heads(msg: dict) -> list:
    """묶음 본문을 구분선으로 나눠 각 칸의 머리(복구 머리말을 벗긴 앞 PRIORITY_MATCH_CHARS 자)만 돌려준다."""
    parts = _BUNDLE_SEP.split(body_text(msg))[1:]
    return [_NOTICE_RE.sub("", p, count=1).lstrip()[:PRIORITY_MATCH_CHARS] for p in parts]


def is_automatic(msg: dict) -> bool:
    # 회사 직원이 친 글은 머리말이 무엇이든 사람 글이다 — 「[relay from:…]」 로 시작하게 써서 자동 메시지 길(묶음 · 실행 중 넣기)로
    # 들어가면 직원 표시가 사라져 명령 막기와 읽기 막이를 비켜 간다 (2026-12-28)
    from daemon.member_gate import is_company_member
    if is_company_member(msg):
        return False
    # 묶음은 자동 메시지만 묶으므로 늘 자동이다. 본문이 「[자동 메시지 N건 묶음]」으로 시작해 머리말로는 안 잡힌다 —
    # 돌던 묶음 턴이 재시작으로 끊겨 복구될 때(큐에는 합쳐진 메시지가 남는다) 사람으로 분류돼 사람 예비 칸을 쓰고
    # 자동 칸 상한에도 안 잡혔다 (2026-11-25 16:45 Sean 맥: 복구 묶음 950·1084·1324, 사람 메시지 82~282초 대기).
    if is_bundle(msg):
        return True
    text = body_text(msg)
    return text.startswith(AUTO_PREFIXES) and not WORKBENCH_HUMAN.match(text)


def compile_priority_patterns(patterns, logger=None) -> list:
    """config `auto_priority_patterns` → 컴파일된 정규식 목록. 틀린 식·빈 값은 경고만 남기고 건너뛴다
    (설정 한 줄 오타로 데몬이 못 뜨거나 대기열이 서는 일은 없어야 한다)."""
    if isinstance(patterns, str):
        patterns = [patterns]
    out = []
    for p in (patterns if isinstance(patterns, (list, tuple)) else []):
        if not isinstance(p, str) or not p.strip():
            continue
        try:
            out.append(re.compile(p))
        except re.error as e:
            if logger:
                logger.warning(f"[queue] auto_priority_patterns: bad regex skipped ({e}): {p[:80]}")
    return out


def is_priority_auto(msg: dict, patterns) -> bool:
    """급한 자동 메시지인가 — 자동 메시지이고 본문 머리가 패턴 중 하나에 맞을 때만."""
    if not patterns or not is_automatic(msg):
        return False
    if is_bundle(msg):
        # 복구된 묶음(재시작 전에 이미 합쳐진 턴): 칸 하나라도 급하면 급하다 — 급한 알림이 턴을 열어 묶였던 것이 복구 뒤 맨 뒤로 가지 않게
        return any(p.match(h) for h in bundle_part_heads(msg) for p in patterns)
    text = body_text(msg)[:PRIORITY_MATCH_CHARS]   # 머리만 본다 — 느린 식이 긴 본문에서 폴링 스레드를 붙잡지 않게
    return any(p.match(text) for p in patterns)


def is_mergeable(msg: dict) -> bool:
    """같은 담당의 다른 자동 메시지와 한 턴에 묶어도 되는 메시지인가."""
    text = body_text(msg)
    if not text.startswith(MERGE_PREFIXES):
        return False
    if msg.get("files") or msg.get("reply_to") or msg.get("encrypted"):
        return False
    return True


def is_live_auto(msg: dict) -> bool:
    """사람 글 없이도 실행 중인 턴에 넣을 수 있는 자동 메시지인가."""
    return (is_automatic(msg) and not is_bundle(msg) and is_mergeable(msg)
            and body_text(msg).startswith(LIVE_AUTO_PREFIXES))


def is_live_base(msg: dict) -> bool:
    """이 글로 시작한 턴에 자동 메시지를 넣어도 되는가 — 우리 쪽 릴레이 · 자료 수신(묶음이면 모든 칸이 그것) · 하트비트로 시작한 턴만.
    사람이 시킨 턴(답은 턴이 끝나야 나가므로 그 사람의 답이 늦어진다), 다른 유저의 에이전트 글(`[외부 relay`)로 시작한 턴,
    멈춤 확인(`[stall-check`) · 매니저 턴에는 넣지 않는다."""
    if not is_automatic(msg):
        return False
    if is_bundle(msg):
        heads = bundle_part_heads(msg)
        return bool(heads) and all(h.startswith(LIVE_AUTO_PREFIXES) for h in heads)
    return body_text(msg).startswith(LIVE_AUTO_PREFIXES + ("[heartbeat]",))


def supersede_key(msg: dict) -> str | None:
    """릴레이 metadata.supersede — 같은 담당·같은 키의 옛 대기 메시지를 대체한다."""
    if is_bundle(msg):
        return None   # 묶음은 첫 칸의 metadata 를 물려받는다 — 그 키로 묶음 전체(다른 칸까지)가 빠지거나 남을 빼면 안 된다
    meta = msg.get("metadata")
    if not isinstance(meta, dict):
        return None
    key = meta.get("supersede")
    return key.strip() if isinstance(key, str) and key.strip() else None


def turn_message_ids(msg: dict) -> list:
    """이 턴이 소비하는 메시지 id 전부 — 묶음이면 merged_ids, 아니면 [id]."""
    ids = msg.get("merged_ids")
    return list(ids) if ids else [msg.get("id")]


def _fmt_kst(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_KST).strftime("%m/%d %H:%M")
    except ValueError:
        return str(iso)[:16]


def merge_messages(msgs: list[dict]) -> dict:
    """도착순 자동 메시지 2건 이상을 한 턴용 메시지 하나로 합친다.
    id·project 등은 첫 메시지의 것을 쓰고, merged_ids 에 전부를 둔다(워커가 처리완료·reply_to 에 쓴다)."""
    n = len(msgs)
    parts = [
        f"[자동 메시지 {n}건 묶음] 같은 담당에게 쌓인 자동 메시지(릴레이·알림)를 도착순으로 한 턴에 넣었습니다. "
        f"뒤의 것이 앞의 것을 바꾸거나 거둘 수 있으니 {n}건을 전부 읽은 뒤 처리하고, 답은 한 번에 합니다."
    ]
    for i, m in enumerate(msgs, 1):
        when = _fmt_kst(m.get("created_at"))
        head = f"━━━ {i}/{n} · #{m.get('id')}" + (f" · {when}" if when else "") + " ━━━"
        parts.append(f"{head}\n{(m.get('text') or '').strip()}")
    merged = dict(msgs[0])
    merged["text"] = "\n\n".join(parts)
    merged["merged_ids"] = [m.get("id") for m in msgs]
    merged["merged_count"] = n
    # 칸별 원본 필드 — 합친 메시지는 첫 칸의 subtype·from_username 을 물려받으므로, 「누가 보낸 글인가」는 여기서 읽는다
    # (external_notice.turn_parts). 본문은 외부 relay 칸만 남긴다(안내에 넣을 앞부분용).
    merged["merged_parts"] = [
        {"id": m.get("id"), "subtype": m.get("subtype"), "from_username": m.get("from_username"),
         "text": m.get("text") if m.get("subtype") == "external" else None}
        for m in msgs
    ]
    return merged


def system_uptime_sec() -> float | None:
    """기계가 켜진 뒤 지난 초. 모르면 None (호출 쪽이 보수적으로 다룬다)."""
    try:
        import os
        import subprocess
        import sys
        if sys.platform == "darwin":
            r = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=3)
            m = re.search(r"sec\s*=\s*(\d+)", r.stdout)
            if m:
                return max(0.0, time.time() - int(m.group(1)))
        elif os.path.exists("/proc/uptime"):
            with open("/proc/uptime") as f:
                return float(f.read().split()[0])
    except Exception:
        pass
    return None


class _Item:
    __slots__ = ("seq", "msg", "project", "auto", "prio", "enqueued_at")

    def __init__(self, seq, msg, project, auto, prio=False):
        self.seq = seq
        self.msg = msg
        self.project = project
        self.auto = auto
        self.prio = bool(prio and auto)   # 급한 자동 (사람 메시지는 이미 맨 앞이라 해당 없음)
        self.enqueued_at = time.monotonic()


class TurnDispatcher:
    def __init__(self, max_workers: int, reserve: int, run_turn, submit, logger=None, shutdown_event=None,
                 merge_enabled: bool = True, merge_max: int = MERGE_MAX_DEFAULT, on_superseded=None,
                 boot_grace_sec: float = 0, boot_auto_lanes: int = BOOT_AUTO_LANES_DEFAULT,
                 boot_grace_uptime_sec: float = BOOT_GRACE_UPTIME_SEC_DEFAULT, uptime_fn=None,
                 priority_patterns=None, priority_extra_lanes: int = 0):
        self.max_workers = max(1, int(max_workers))
        # 자동 턴 칸은 최소 1개는 남긴다 (reserve 가 커도 하트비트·릴레이가 영영 안 도는 일은 없게)
        self.reserve = max(0, min(int(reserve or 0), self.max_workers - 1))
        self._run_turn = run_turn      # 턴 본체 (worker._process_message_safe)
        self._submit = submit          # 실행기 submit (ThreadPoolExecutor.submit)
        self._log = logger
        self._shutdown = shutdown_event or threading.Event()
        self.merge_enabled = bool(merge_enabled)
        self.merge_max = max(1, int(merge_max or MERGE_MAX_DEFAULT))
        self._on_superseded = on_superseded   # (old_msg, new_msg) — 워커가 처리완료 마킹
        self._cv = threading.Condition()
        self._pending: list[_Item] = []
        self._running_projects: set[str] = set()
        self._running = 0
        self._auto_running = 0
        self._seq = itertools.count()
        self._front_seq = itertools.count(-10**12)   # 되돌려 놓는 메시지용 — 늘 보통 순번보다 앞, 자기들끼리는 넣은 순서
        self._thread: threading.Thread | None = None
        self._merged_turns = 0
        self._merged_msgs = 0
        self._superseded = 0
        # 부팅 완충 — start() 에서 기계 uptime 을 보고 _boot_until 을 정한다 (0 이면 없음)
        self.boot_grace_sec = max(0.0, float(boot_grace_sec or 0))
        self.boot_auto_lanes = max(1, int(boot_auto_lanes or BOOT_AUTO_LANES_DEFAULT))
        self.boot_grace_uptime_sec = max(0.0, float(boot_grace_uptime_sec or 0))
        self._uptime_fn = uptime_fn or system_uptime_sec
        self._boot_until = 0.0
        # 급한 자동 메시지 (2026-11-25) — 패턴이 없으면 전부 꺼진 것과 같다
        self._prio_patterns = compile_priority_patterns(priority_patterns, logger)
        try:
            _extra = int(priority_extra_lanes or 0)
        except (TypeError, ValueError):
            _extra = 0
        # 빌리는 칸은 사람 예비 칸을 최소 1개 남긴다 — 급한 턴이 예비 칸을 다 쓰면 사람 메시지가 긴 자동 턴 뒤에 선다
        self.priority_extra = max(0, min(_extra, self.reserve - 1)) if self._prio_patterns else 0
        # 급한 대우(앞줄·빌리기)를 받으며 동시에 도는 턴 상한 = 자동 칸의 절반. 넘으면 급한 메시지도 보통 자동처럼 도착순으로 선다
        # — 패턴이 넓거나 알림이 몰려도 하트비트·릴레이가 자동 칸의 절반은 쓴다(포화가 급한 쪽으로 옮겨 가지 않게).
        self.priority_max_running = max(1, (self.max_workers - self.reserve) // 2)
        self._prio_running = 0
        self._prio_started = 0

    # ── 바깥 API ──
    def enqueue(self, msg: dict, project: str | None = None, front: bool = False):
        """front=True 는 「이미 받았던 메시지를 되돌려 놓는」 경우(실행 중 전달에서 못 읽힌 것 · 태우려다 못 태운 릴레이) —
        그 사이에 새로 온 메시지보다 앞에 선다(같은 등급 안에서. 사람 → 급한 자동 → 자동 순서는 그대로)."""
        project = project or msg.get("project") or "general"
        auto = is_automatic(msg)
        item = _Item(next(self._front_seq if front else self._seq), msg, project, auto,
                     prio=auto and is_priority_auto(msg, self._prio_patterns))
        key = supersede_key(msg) if item.auto else None
        dropped: list[_Item] = []
        newer: _Item | None = None
        with self._cv:
            if key and front:
                # 되돌려 놓는 메시지는 지금 줄에 있는 같은 키 메시지보다 먼저 온 것이다 — 줄의 것을 빼면 대체가 거꾸로 된다
                # (옛 글이 새 글을 지운다). 같은 키가 줄에 있으면 되돌리는 쪽을 대체된 것으로 닫고 줄에 넣지 않는다.
                newer = next((it for it in self._pending
                              if it.project == project and it.auto and supersede_key(it.msg) == key), None)
                if newer is not None:
                    self._superseded += 1
            elif key:
                # 같은 담당 대기열의 같은 키 옛 메시지는 빼낸다 (이미 도는 턴은 못 막는다)
                for it in list(self._pending):
                    if it.project == project and it.auto and supersede_key(it.msg) == key:
                        self._pending.remove(it)
                        dropped.append(it)
                self._superseded += len(dropped)
                # 급한 옛 메시지를 대체한 새 메시지는 급한 등급을 물려받는다 (같은 방의 바로잡는 글이 줄 맨 뒤로 가지 않게)
                if any(it.prio for it in dropped):
                    item.prio = True
            if newer is None:
                self._pending.append(item)
                self._cv.notify()
        if newer is not None:
            if self._log:
                self._log.info(f"[queue] msg #{msg.get('id')} → {project} not put back: superseded by "
                               f"#{newer.msg.get('id')} (key {key}) while it was out of the queue")
            if self._on_superseded:
                try:
                    self._on_superseded(msg, newer.msg)
                except Exception as e:  # 콜백 실패가 대기열을 멈추면 안 된다
                    if self._log:
                        self._log.error(f"[queue] on_superseded failed for #{msg.get('id')}: {e}")
            return
        for it in dropped:
            if self._log:
                self._log.info(f"[queue] msg #{it.msg.get('id')} → {project} dropped: superseded by "
                               f"#{msg.get('id')} (key {key})")
            if self._on_superseded:
                try:
                    self._on_superseded(it.msg, msg)
                except Exception as e:  # 콜백 실패가 대기열을 멈추면 안 된다
                    if self._log:
                        self._log.error(f"[queue] on_superseded failed for #{it.msg.get('id')}: {e}")

    # ── 실행 중 전달(2026-11-30, daemon/live_turns.py)이 쓰는 대기열 조회 ──
    def waiting_human(self, project: str) -> bool:
        """그 담당에 줄 선 사람 메시지가 있는가 — 있으면 새 사람 메시지를 실행 중인 턴에 먼저 넣지 않는다(순서 보존)."""
        with self._cv:
            return any(it.project == project and not it.auto for it in self._pending)

    def take_waiting_auto(self, project: str, limit: int | None = None, max_chars: int = MERGE_MAX_CHARS,
                          accept=None) -> list[dict]:
        """그 담당에 줄 선 「묶을 수 있는 자동 메시지」를 대기열에서 꺼낸다 — 사람 메시지를 실행 중인 턴에 넣을 때 같이 태운다.
        꺼낸 메시지는 호출자가 책임진다(못 넣었으면 enqueue 로 되돌린다). 하트비트 · 첨부 있는 것 등은 그대로 줄에 남는다.
        accept(msg) 를 주면 그것도 통과한 것만 꺼낸다(자동 메시지만 넣을 때 — is_live_auto)."""
        limit = self.merge_max if limit is None else limit
        out, size = [], 0
        with self._cv:
            if not self.merge_enabled:
                return out
            for it in sorted(self._pending, key=lambda x: x.seq):
                if len(out) >= limit:
                    break
                if it.project != project or not it.auto or not is_mergeable(it.msg) or is_bundle(it.msg):
                    continue
                if accept is not None and not accept(it.msg):
                    continue
                n = len(body_text(it.msg))
                if out and size + n > max_chars:
                    break
                self._pending.remove(it)
                out.append(it.msg)
                size += n
        return out

    def start(self):
        if self._thread is None:
            if self._log and self._prio_patterns:
                _cap = self.max_workers - self.reserve
                self._log.info(f"[queue] priority auto: {len(self._prio_patterns)} pattern(s), "
                               f"auto cap {_cap} → priority cap {_cap + self.priority_extra} of {self.max_workers}, "
                               f"at most {self.priority_max_running} priority turns at once")
            self._arm_boot_grace()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="dispatch")
            self._thread.start()

    def _arm_boot_grace(self):
        """기계가 막 켜졌을 때만 자동 턴 완충을 건다. uptime 을 모르면 보수적으로 건다."""
        if self.boot_grace_sec <= 0:
            return
        try:
            up = self._uptime_fn()
        except Exception:
            up = None
        if up is not None and up >= self.boot_grace_uptime_sec:
            return
        self._boot_until = time.monotonic() + self.boot_grace_sec
        if self._log:
            self._log.info(f"[queue] boot grace: machine up {('%.0fs' % up) if up is not None else 'unknown'} → "
                           f"auto turns capped at {self.boot_auto_lanes} for {self.boot_grace_sec:.0f}s "
                           f"(human turns unaffected)")

    def boot_grace_left(self) -> float:
        return max(0.0, self._boot_until - time.monotonic())

    def stop(self):
        with self._cv:
            self._cv.notify_all()

    def stats(self) -> dict:
        with self._cv:
            return {
                "running": self._running,
                "auto_running": self._auto_running,
                "pending": len(self._pending),
                "pending_projects": len({it.project for it in self._pending}),
                "max_workers": self.max_workers,
                "reserve": self.reserve,
                "merged_turns": self._merged_turns,
                "merged_msgs": self._merged_msgs,
                "superseded": self._superseded,
                "boot_grace_left": round(self.boot_grace_left(), 1),
                "priority_patterns": len(self._prio_patterns),
                "priority_extra": self.priority_extra,
                "priority_running": self._prio_running,
                "priority_started": self._prio_started,
            }

    # ── 내부 ──
    def _pick(self):
        """cv 를 쥔 채 호출. 지금 시작할 수 있는 것 중 (사람 → 급한 자동 → 나머지 자동, 그 다음 도착 순) 하나를 고른다."""
        if self._running >= self.max_workers:
            return None
        auto_cap = self.max_workers - self.reserve
        prio_cap = auto_cap + self.priority_extra     # 급한 자동은 사람 예비 칸을 priority_extra 개까지 빌린다
        if self._boot_until and time.monotonic() < self._boot_until:
            auto_cap = prio_cap = min(auto_cap, self.boot_auto_lanes)   # 부팅 완충 중에는 빌리지 않는다
        best = None
        prio_open = self._prio_running < self.priority_max_running   # 급한 대우 자리가 남았나
        for it in self._pending:
            if it.project in self._running_projects:
                continue
            fast = it.prio and prio_open
            if it.auto and self._auto_running >= (prio_cap if fast else auto_cap):
                continue
            key = ((1 if fast else 2) if it.auto else 0, it.seq)
            if best is None or key < best[0]:
                best = (key, it)
        return best[1] if best else None

    def _collect_merge(self, item: _Item) -> list[_Item]:
        """cv 를 쥔 채 호출. item(자동·합침 가능)과 같은 담당의 합칠 수 있는 대기 메시지를 도착순으로 뽑아 대기열에서 뺀다.
        _pick 이 자동 메시지를 골랐다는 것은 그 담당에 대기 중인 사람 메시지가 없다는 뜻이라(사람 먼저), 사람을 앞지르지 않는다."""
        if not (self.merge_enabled and item.auto and is_mergeable(item.msg)):
            return []
        picked: list[_Item] = []
        total = len(item.msg.get("text") or "")
        for it in sorted(self._pending, key=lambda x: x.seq):
            if len(picked) + 1 >= self.merge_max:
                break
            if it.project != item.project or not it.auto or not is_mergeable(it.msg):
                continue
            total += len(it.msg.get("text") or "")
            if total > MERGE_MAX_CHARS:
                break
            picked.append(it)
        for it in picked:
            self._pending.remove(it)
        return picked

    def _loop(self):
        while not self._shutdown.is_set():
            with self._cv:
                item = self._pick()
                if item is None:
                    self._cv.wait(timeout=1.0)
                    continue
                self._pending.remove(item)
                # 급한 대우(앞줄·빌리기)로 시작하는가 — _pick 과 같은 조건. 끝날 때 _release 가 같은 표식으로 뺀다
                item.prio = bool(item.prio and self._prio_running < self.priority_max_running)
                prio_id = item.msg.get("id")
                extra = self._collect_merge(item)
                if extra:
                    # 급한 메시지가 턴을 열면 먼저 와 있던 릴레이가 extra 에 있을 수 있다 — 묶음은 늘 도착순
                    group = sorted([item] + extra, key=lambda x: x.seq)
                    item.msg = merge_messages([it.msg for it in group])
                    self._merged_turns += 1
                    self._merged_msgs += 1 + len(extra)
                if item.prio:
                    self._prio_running += 1
                    self._prio_started += 1
                self._running_projects.add(item.project)
                self._running += 1
                if item.auto:
                    self._auto_running += 1
                running, auto_running, pending = self._running, self._auto_running, len(self._pending)
            waited = time.monotonic() - item.enqueued_at
            if self._log and extra:
                ids = ",".join(f"#{i}" for i in item.msg.get("merged_ids") or [])
                self._log.info(f"[queue] merged {1 + len(extra)} auto msgs → {item.project}: {ids} "
                               f"(one turn; pending {pending})")
            if self._log and (waited > 5 or item.prio):
                self._log.info(
                    f"[queue] msg #{item.msg.get('id')} → {item.project} started after {waited:.0f}s wait "
                    f"(running {running}/{self.max_workers}, auto {auto_running}, pending {pending})"
                    + (f" [priority #{prio_id}]" if item.prio else ""))
            try:
                self._submit(self._run, item)
            except RuntimeError:
                # 실행기가 이미 닫힘(종료 중) — 메시지는 서버에 미처리로 남아 재시작 뒤 다시 온다
                self._release(item)
                break

    def _run(self, item: _Item):
        try:
            self._run_turn(item.msg)
        finally:
            self._release(item)

    def _release(self, item: _Item):
        with self._cv:
            self._running_projects.discard(item.project)
            self._running -= 1
            if item.auto:
                self._auto_running -= 1
            if item.prio:
                self._prio_running -= 1
            self._cv.notify()
