"""Worker thread: message polling and processing."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import daemon.globals as g
from daemon.globals import (
    config, processed_ids, shutdown_event,
    active_projects, active_projects_lock,
    project_locks, project_locks_lock,
    SECRETS_ENV_PATH, MANAGER_STATE_PATH,
    logger,
)
from daemon.api import api_request, mark_message_processed
from daemon.supabase import (
    resolve_user_id, get_project_dir, fetch_prompt_from_supabase,
    _fetch_recent_conversation, clear_stop_requested,
    sync_null_directories,
)
from daemon.sessions import (
    get_session_id, session_key, reset_session, save_session_context,
)
from daemon.tasks import (
    get_current_task, get_task_description, set_current_task, list_tasks,
)
from daemon.prompts import get_prompt_file, build_system_prompt
from daemon.claude_runner import run_claude, run_codex, run_gemini, rewrite_for_voice, SHUTDOWN_INTERRUPTED
from daemon import codex_seats
from daemon.queue import enqueue_message, dequeue_message
from daemon.dispatch import (TurnDispatcher, turn_message_ids, BOOT_GRACE_SEC_DEFAULT, BOOT_AUTO_LANES_DEFAULT,
                             BOOT_GRACE_UPTIME_SEC_DEFAULT, body_text, is_automatic, is_live_auto, is_live_base,
                             merge_messages)
from daemon import live_turns
from daemon import engine_handoff, owner_turn
from daemon import scout
from daemon.utils import resolve_files, cleanup_downloads, _split_text_chunks, _read_json, _write_json, with_sender
from daemon.encryption import decrypt_message, get_encryptor
import external_notice  # scripts/ 바로 아래 (usage_api 와 같은 자리)
# kanban messages now flow through messages table — no separate kanban import needed


def _with_reply_context(msg: dict, text: str) -> str:
    """댓글 기능 — 원본 메시지 맥락을 프롬프트에 포함."""
    reply_context = msg.get("reply_context")
    if not reply_context:
        return text
    orig_type = "봇" if reply_context.get("type") == "bot" else "유저"
    orig_text = reply_context.get("text", "")[:500]
    return f"[이전 메시지에 대한 댓글입니다]\n> 원본 ({orig_type}): {orig_text}\n\n댓글: {text}"


def _with_file_lines(text: str, downloaded_paths: list) -> str:
    """첨부 파일 경로를 프롬프트 끝에 붙인다."""
    if not downloaded_paths:
        return text
    file_lines = "\n".join(f"- {p}" for p in downloaded_paths)
    image_exts = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
    has_images = any(p.suffix.lower() in image_exts for p in downloaded_paths)
    has_docs = any(p.suffix.lower() not in image_exts for p in downloaded_paths)
    if has_images and has_docs:
        hint = "이미지는 Read 도구로, 문서(xlsx/docx/pdf 등)는 Bash에서 python으로 읽으세요"
    elif has_docs:
        hint = "Bash에서 python으로 파일 내용을 읽으세요 (예: openpyxl, python-docx, PyPDF2 등)"
    else:
        hint = "Read 도구로 확인하세요"
    return f"{text}\n\n[첨부 파일 ({hint})]\n{file_lines}"


def _plain_chat_text(text: str) -> bool:
    """실행 중인 턴에 넣어도 되는 평범한 글인가 — 데몬이 가로채 처리하는 것(명령 · 재로그인 · BP 지시 · 검진 키워드)은 평소 경로로 보낸다."""
    if text.startswith("/"):
        return False
    from daemon import relogin, bp
    from daemon.checkup_trigger import is_checkup_trigger
    if relogin.is_login_trigger(text) or (
            relogin.is_pending() and (relogin.looks_like_code(text) or relogin.is_vague_login_word(text))):
        return False
    return not (bp.is_bp_task(text) or is_checkup_trigger(text))


class Worker(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="worker")
        self.api_key = config["api_key"]
        self.bot_name = config.get("bot_name", "bot")
        max_workers = config.get("max_concurrent", 3)
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="msg")
        # 라이브회의 서기 단락 전용 줄 (2026-10-28) — 회의 중 서기 턴은 짧지만(실측 10초) 늦으면
        # 회의를 못 따라간다. 일반 줄(max_concurrent)이 다른 담당들로 차 있으면 단락이 그 뒤에
        # 줄을 선다(실측: 12칸 포화로 97초 대기). 칸 2개면 동시 회의 2개까지 바로 처리.
        self._live_executor = ThreadPoolExecutor(
            max_workers=config.get("live_meeting_lanes", 2), thread_name_prefix="live")
        # 턴 디스패처 (2026-11-03) — 칸(max_concurrent)은 실제로 도는 턴만 쓴다. 같은 담당에게 몰린 메시지는
        # 스레드를 쥐지 않고 디스패처 대기열에 남고, 사람 메시지가 자동 메시지(릴레이·하트비트)보다 먼저 간다.
        # 실측 11/03 12:14: 실제 실행 3개인데 잠금 대기 9개(한 담당에 몰린 자동 릴레이 6개)가 칸을 쥐어 사람 메시지가 16분 대기.
        # human_reserved_lanes = 사람 메시지 예비 칸 (기본 max_concurrent//4, 최대 2 · 0이면 예비 없음, 우선순위만)
        _reserve_default = min(2, max_workers // 4)
        # 쌓인 자동 메시지 합치기·대체 (2026-11-12): 같은 담당에 대기 중인 릴레이·알림은 다음 자동 턴에 한 통으로
        # 묶이고, metadata.supersede 키가 같은 옛 대기 메시지는 새 메시지가 오면 빠진다 (dispatch.py 모듈 설명).
        self._dispatcher = TurnDispatcher(
            max_workers, config.get("human_reserved_lanes", _reserve_default),
            run_turn=self._process_message_safe, submit=self._executor.submit,
            logger=logger, shutdown_event=shutdown_event,
            merge_enabled=config.get("merge_auto_messages", True),
            merge_max=config.get("merge_auto_max", 10),
            on_superseded=self._on_superseded,
            # 부팅 완충 (2026-11-16): 기계가 막 켜졌으면 데몬 시작 뒤 boot_grace_sec 동안 자동 턴을 boot_auto_lanes 개로 제한
            boot_grace_sec=config.get("boot_grace_sec", BOOT_GRACE_SEC_DEFAULT),
            boot_auto_lanes=config.get("boot_auto_lanes", BOOT_AUTO_LANES_DEFAULT),
            boot_grace_uptime_sec=config.get("boot_grace_uptime_sec", BOOT_GRACE_UPTIME_SEC_DEFAULT),
            # 급한 자동 메시지 먼저 (2026-11-25, revenue-lab 카드 981): auto_priority_patterns(정규식 목록, 기본 없음)에 본문 머리가
            # 맞는 자동 메시지는 사람 다음·나머지 자동 앞에 서고, auto_priority_extra_lanes(기본 0)만큼 사람 예비 칸을 빌린다
            priority_patterns=config.get("auto_priority_patterns"),
            priority_extra_lanes=config.get("auto_priority_extra_lanes", 0))
        self._spawned_ids: set[int] = set()
        self._spawned_lock = threading.Lock()
        # 실행 중 전달 창구 (2026-11-30, daemon/live_turns.py · config stream_input) — 작업 중인 담당에게 온 사람 메시지를
        # 그 턴에 넣는 일(복호화 · 첨부 내려받기 · 처리완료 표시)은 폴링 스레드가 아니라 이 한 줄짜리 실행기가 도착순으로 한다.
        # _lane_pending = 담당별로 창구에 들어가 있는 메시지 수 — 0 이 아니면 뒤에 온 사람 메시지도 창구를 거쳐 순서를 지킨다.
        self._inject_lane = ThreadPoolExecutor(max_workers=1, thread_name_prefix="live-inject")
        self._lane_pending: dict[str, int] = {}
        self._lane_lock = threading.Lock()
        # 실제 처리 중인 턴 수 — 종료 드레인 시 main()이 0이 될 때까지 대기
        self._inflight = 0
        self._inflight_lock = threading.Lock()

    def _on_superseded(self, old_msg: dict, new_msg: dict):
        """대기열에서 빠진(대체된) 메시지 — 서버에 처리완료로 표시해 재폴링·좀비를 막는다.
        서버(/api/relay/message)도 같은 표시를 하지만, 이미 받아 온 메시지는 여기서 닫아야 한다.
        _spawned_ids 에는 그대로 둔다 — 이 프로세스가 그 메시지를 다시 돌리는 일은 없어야 한다."""
        old_id = old_msg.get("id")
        processed_ids.add(old_id)
        mark_message_processed(old_id)
        # 실행 중인 턴에 넣었다가 못 읽혀 되돌아온 것(_live_requeue)이 대체되면 디스크 큐 기록만 남는다 — 재시작 때 되살아나지 않게 거둔다
        if old_msg.get("_live_requeue"):
            dequeue_message(old_id)
        logger.info(f"[{self.bot_name}] msg #{old_id} superseded by #{new_msg.get('id')} — marked processed, not run")

    def poll(self) -> list | None:
        result = api_request(self.api_key, "GET", "/api/bot/poll", timeout=30)
        if result is None:
            return None
        return result.get("pending", [])

    def reply(self, text: str, reply_to=None, project="general", is_final=True, subtype=None,
              member_id=None, member_name=None, member_icon=None, to_member_name=None):
        payload = {"text": text, "reply_to": reply_to, "project": project, "is_final": is_final}
        if subtype:
            payload["subtype"] = subtype
        if member_id:
            payload["member_id"] = member_id
        if member_name:
            payload["member_name"] = member_name
        if member_icon:
            payload["member_icon"] = member_icon
        if to_member_name:
            payload["to_member_name"] = to_member_name
        api_request(self.api_key, "POST", "/api/bot/reply", payload)

    def _notify_external_dead_end(self, parts: list, from_project: str, project: str, kind: str):
        """외부 relay 로 온 글이 실제 답 없이 끝났을 때 보낸 핸들에게 안내 한 통 (사유는 밝히지 않는다).
        from_project 는 루트 프로젝트 — /api/relay/external 은 브랜치 키(branch:N)를 발신 프로젝트로 받지 않는다."""
        try:
            def _send(handle: str, notice: str) -> bool:
                return api_request(self.api_key, "POST", "/api/relay/external", {
                    "to_handle": f"@{handle}", "from_project": from_project,
                    "kind": "message", "text": notice,
                }, timeout=15) is not None
            for handle, ok in external_notice.notify_dead_end(parts, "self", _send):
                logger.info(f"[{self.bot_name}] external relay ended without a real answer ({kind}) in {project} "
                            f"→ notice to @{handle}: {'sent' if ok else 'FAILED'}")
        except Exception as e:
            logger.error(f"[{self.bot_name}] external dead-end notice failed ({project}): {e}")

    def heartbeat(self, is_working=False, current_task=None, project=None):
        with active_projects_lock:
            projects_list = sorted(active_projects)
        payload = {
            "is_working": is_working or len(projects_list) > 0,
            "current_task": current_task,
            "timestamp": datetime.now().isoformat(),
            "active_projects": projects_list,
            "version": g.DAEMON_VERSION,   # 데몬 git HEAD — stale 고객 식별용
            # 웹 헤더 Codex 선택지 활성화 여부. 기본 ~/.codex 에 로그인이 없어도 좌석 지도에 로그인된 좌석이 있으면 돈다(2026-11-27)
            "codex_available": not g.MEMBER_SPACE and g.detect_codex_available(seat_login=codex_seats.any_logged_in),
            "gemini_available": not g.MEMBER_SPACE and g.detect_gemini_available(),  # 제3 엔진(Gemini CLI) 설치+키 여부 (2026-10-14)
            # 실행 중인 턴에 메시지를 받는 데몬인가 — 웹이 음성 「지금 말하기」 문구를 이 값으로 가른다 (2026-11-30)
            "mid_turn_input": live_turns.enabled(config, g.IS_WINDOWS),
        }
        if project:
            payload["project"] = project
        api_request(self.api_key, "POST", "/api/bot/heartbeat", payload)

    def process_message(self, msg: dict):
        msg = decrypt_message(msg)
        msg_id = msg.get("id")
        # 묶음 턴(디스패처가 합친 자동 메시지)이면 이 턴이 소비하는 id 전부 — 처리완료·reply_to 에 쓴다
        turn_ids = turn_message_ids(msg)
        text = msg.get("text", "").strip()
        # 이 턴이 소비하는 메시지들의 서버 필드(subtype·from_username) — 외부 relay 무응답 안내의 「보낸 사람」 판별용
        _turn_parts = external_notice.turn_parts(msg)
        project = msg.get("project", "general") or "general"

        # 실행 중인 턴에 넣었는데 에이전트가 못 읽고 턴이 끝난 메시지 — 처리완료 표시는 넣을 때 이미 했고, 이제 자기 턴으로 돈다
        _requeued = bool(msg.get("_live_requeue"))
        if msg_id in processed_ids and not _requeued:
            # 이미 처리한 메시지가 폴에 다시 나타남 = DB 처리완료 마킹이 유실된 좀비.
            # 재마킹하지 않으면 매 폴마다 계속 반환되어 핫루프가 지속된다 (2026-07-06 비용 폭증 원인).
            mark_message_processed(msg_id)
            return
        # 실행 중인 턴에 넣었던 글이 자기 턴으로 돈다 — 못 읽혀 되돌아왔거나(_live_requeue), 재시작으로 디스크 기록에서
        # 되살아났다(_live_injected). 서버에는 「대기 중」으로 남아 있으니 표시를 내리고, 그 사이 유저가 지웠으면 돌리지 않는다.
        if (_requeued or msg.get("_live_injected")) and not is_automatic(msg):
            if live_turns.cancel_requests([msg_id]):
                # 「대기 중」일 때 유저가 지웠는데 CLI 에서 거두기 전에 턴이 끝난 글 — 자기 턴으로 돌리지 않는다
                dequeue_message(msg_id)
                live_turns.post_state([msg_id], "cancelled", project)   # 서버가 그 메시지를 지운다
                logger.info(f"[{self.bot_name}] msg #{msg_id} was deleted by the user while it waited — not run ({project})")
                return
            live_turns.post_state([msg_id], "read", project)   # 웹의 「대기 중」 표시를 내린다
        processed_ids.update(turn_ids)
        if len(processed_ids) > 1000:
            processed_ids.clear()
            processed_ids.update(turn_ids)

        is_synthetic = msg.get("_is_timeout_followup", False)
        if not is_synthetic:
            enqueue_message(msg)
            for _tid in turn_ids:
                mark_message_processed(_tid)

        files = msg.get("files", [])
        # downloaded_paths = 프롬프트에 넘길 전체 경로, _ephemeral_paths = 처리 후 삭제할 임시 다운로드만
        # (local_path 파일은 유저 docs/uploaded 원본이라 삭제 금지)
        from daemon import member_gate, read_guard
        downloaded_paths, _ephemeral_paths = resolve_files(files, member_gate.strict_files(msg, project)) if files else ([], [])

        if not text and not downloaded_paths:
            return

        _bundle = f" (묶음 {len(turn_ids)}건: {','.join('#' + str(i) for i in turn_ids)})" if len(turn_ids) > 1 else ""
        logger.info(f"[{self.bot_name}] msg #{msg_id}{_bundle}: project={project}, text={f'({len(text)}자)' if g.MEMBER_SPACE else text[:80]}, files={len(downloaded_paths)}")

        with active_projects_lock:
            active_projects.add(project)
        self.heartbeat(is_working=True, current_task=f"{text[:50]}", project=project)

        # ── 기업용 회사의 직원이 보낸 글 (2026-12-28) — 데몬 명령은 관리자만, 방에는 읽기 막이 ──
        _company_member = member_gate.is_company_member(msg)
        _guest = not _company_member and member_gate.is_guest(msg, project)   # 비밀값까지 닫은 방에 초대된 사람
        _notice = (member_gate.own_space_notice(text) if g.MEMBER_SPACE else member_gate.blocked_notice(text) if _company_member
                   else member_gate.guest_notice(text) if _guest else None)
        if _notice:
            logger.info(f"[{self.bot_name}] {'invited user' if _guest else 'company member'} {msg.get('from_user_id')} tried a daemon command in {project} — refused")
            self.reply(_notice, reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            return
        if _company_member:
            member_gate.note_staff()
        try:
            if _company_member and read_guard.note_member(project):
                logger.info(f"[read-guard] {project} is guarded from now on (a company member wrote here)")
            # 직원 글에 적힌 local_path 는 이 방에 열어 주지 않는다 — 데몬이 방금 내려받은 것만
            read_guard.note_files(project, _ephemeral_paths if _company_member or _guest else downloaded_paths, get_project_dir(project), _company_member or _guest)
            if read_guard.guarded(project):
                read_guard.prepare(project, get_project_dir(project))
            # 주인이 직접 쓴 글의 턴은 막이 없이 도는 방이면, 세션부터 그쪽 것으로 바꿔 놓는다(/reset · /status 도 글쓴이 쪽 세션을 본다)
            _side = owner_turn.take_side(project, msg)
        except (read_guard.ReadGuardError, OSError) as e:
            logger.error(f"[read-guard] turn refused in {project}: {e}")
            self.reply(f"개인정보 폴더를 막지 못해 비서를 돌리지 않았습니다. 관리자에게 알려 주세요.\n({e})", reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            return

        # ── Claude 재로그인 셀프서비스 (macOS) ──
        # (a) 재로그인 진행 중 + 유저가 코드를 붙여넣음 → Claude 로 보내지 않고 로그인 프로세스에 주입
        from daemon import relogin
        if relogin.is_pending() and relogin.looks_like_code(text) and not _company_member and not _guest:
            res = relogin.submit_code(text)
            if res.get("ok"):
                self.reply("코드를 확인하고 있어요...", reply_to=[msg_id], project=project)
            else:
                reason = res.get("reason", "")
                if reason == "state_mismatch":
                    self.reply("이 로그인 요청과 코드가 일치하지 않아요. 링크에서 나온 코드를 다시 붙여넣어 주세요.", reply_to=[msg_id], project=project)
                elif reason == "bad_format":
                    self.reply("코드 형식이 올바르지 않아요. 로그인 후 표시된 코드를 그대로 붙여넣어 주세요.", reply_to=[msg_id], project=project)
                else:
                    self.reply("재로그인 세션이 만료됐어요. '재로그인' 이라고 입력해 다시 시작해 주세요.", reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            return
        # (b) 명시적 트리거: "재로그인"/"클로드 로그인" 등 (401 발생 전 선제 갱신용). "로그인"·"연결"·"인증" 한 단어는
        # 이 방에서 재로그인이 진행 중일 때만 여기로 오고, 아니면 아래에서 평소 대화로 간다 (relogin._VAGUE_LOGIN_WORDS)
        _vague_login = relogin.is_vague_login_word(text)
        if relogin.is_login_trigger(text) or (
                _vague_login and relogin.in_progress(project) and not _company_member and not _guest):
            from daemon.claude_runner import resolve_account_config_dir
            from daemon.limits import account_policy
            _cd = resolve_account_config_dir(project)
            _pol = account_policy(_cd)
            if _pol and _pol.get("relogin") == "terminal":
                # 카드 823(2026-11-18): 팀원 폴더(터미널 전용)는 채팅 재로그인을 띄우지 않고 터미널 안내만 — 엔진을 부르지 않는다
                logger.info(f"[{self.bot_name}] login trigger in terminal-only account {_pol['label']} ({project}) — notice only, no pty")
                self.reply(relogin.terminal_login_notice(_pol, expired=False), reply_to=[msg_id], project=project)
                dequeue_message(msg_id)
                return
            relogin.start(project, config_dir=_cd, expired=False)
            self.reply("클로드 로그인을 시작합니다. 잠시 후 안내 링크를 보내드릴게요...", reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            return
        if _vague_login:
            text = relogin.with_login_hint(text)

        # ── BP Runner: 설정>Best Practice의 [검사]/[적용] 지시 가로채기 ──
        # 일반 세션(유저별 프롬프트/모델)에 보내지 않고 표준화된 일회성 실행으로 처리.
        from daemon import bp
        if bp.handle_bp_task(self, msg_id, text, project):
            dequeue_message(msg_id)
            return

        # /advisor [모델|off] — CLI 로 보내면 ~/.claude/settings.json 에 저장돼 이 기기의 모든 세션에
        # 퍼진다. 데몬이 받아 이 담당의 값으로만 두고 턴마다 --advisor 플래그로 넘긴다(daemon/advisor.py).
        from daemon import advisor as _advisor
        _adv = _advisor.parse_advisor_command(text)
        if _adv:
            from daemon.claude_runner import resolve_account_config_dir as _racd
            _dev = _advisor.device_advisor_model(_racd(project))
            if _adv[0] == "off" and _dev:
                # 이 장치 전에 CLI 가 기기 설정에 저장해 둔 값이 있다. 그것은 CLI 만 지울 수 있으므로
                # 담당 값을 지우고 이번 `/advisor off` 만 CLI 로 흘려보낸다(끄는 쪽이라 퍼져도 해가 없다).
                _advisor.clear_advisor(project, "user /advisor off")
                logger.info(f"[{self.bot_name}] /advisor off → device-level advisorModel={_dev} found, passing through to CLI ({project})")
            else:
                self.reply(_advisor.handle_command(_adv[0], _adv[1], project, device_model=_dev),
                           reply_to=[msg_id], project=project)
                dequeue_message(msg_id)
                return

        # Special commands
        if text.startswith("/restart"):
            g.restart_requested = True
            self.reply("데몬을 재시작합니다... (약 10초 소요)", reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            from daemon.utils import _write_json
            _write_json(g.RESTART_TRIGGER_PATH, {"project": project, "timestamp": datetime.now().isoformat()})
            logger.info(f"[{self.bot_name}] Restart requested via /restart command")
            shutdown_event.set()
            return

        if text.startswith("/reset") or text.startswith("/새세션"):
            current_task_name = get_current_task(project)
            self.reply("세션 맥락을 저장 중...", reply_to=[msg_id], project=project, is_final=False)
            save_session_context(project)
            reset_session(project)
            # Also reset Codex session if exists
            from daemon.sessions import reset_codex_session, reset_gemini_session
            reset_codex_session(project)
            reset_gemini_session(project)
            self.reply(f"세션을 초기화했습니다. 이전 맥락이 저장되었습니다. (작업: {current_task_name})", reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            return

        if text.startswith("/rewriter"):
            current = config.get("rewriter_enabled", False)
            config["rewriter_enabled"] = not current
            state = "ON" if config["rewriter_enabled"] else "OFF"
            self.reply(f"리라이터 {state}", reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            return

        if text.startswith("/remember"):
            self.reply("⚠️ /remember는 더 이상 사용되지 않습니다. 기억이 필요하면 대화에서 직접 '기억해줘'라고 말하세요 (Claude 자동 메모리에 저장됩니다).", reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            return

        if text.startswith("/status"):
            current_task_name = get_current_task(project)
            key = session_key(project)
            sess = g.sessions.get(key, {})
            self.reply(
                f"Bot: {self.bot_name}\nProject: {project}\n"
                f"Task: {current_task_name}\n"
                f"Dir: {get_project_dir(project)}\n"
                f"Session: {sess.get('session_id', 'none')}\n"
                f"Messages: {sess.get('message_count', 0)}\n"
                f"Rewriter: {'ON' if config.get('rewriter_enabled') else 'OFF'}\n"
                f"Model: {config.get('claude_model', 'default')}\n"
                f"Effort: {config.get('claude_effort', 'default')}",
                reply_to=[msg_id], project=project,
            )
            dequeue_message(msg_id)
            return

        if text.startswith("/prompt"):
            current_task_name = get_current_task(project)
            task_desc = get_task_description(project, current_task_name)
            sys_prompt = build_system_prompt(project, current_task_name, task_desc)
            common_prompt = read_guard.guest_common(project, fetch_prompt_from_supabase("_common") or "")
            if common_prompt and "{동적으로 키 목록 삽입}" in common_prompt:
                secret_keys = []
                if SECRETS_ENV_PATH.exists():
                    for line in SECRETS_ENV_PATH.read_text(encoding="utf-8").splitlines():
                        if "=" in line:
                            secret_keys.append(line.split("=", 1)[0])
                key_list = "\n".join(f"- {k}" for k in secret_keys) if secret_keys else "(없음)"
                common_prompt = common_prompt.replace("{동적으로 키 목록 삽입}", key_list)
            prompt_file = get_prompt_file(project)
            prompt_content = prompt_file.read_text(encoding="utf-8") if prompt_file and prompt_file.exists() else ""
            content = "\n\n".join(p for p in [sys_prompt, common_prompt, prompt_content] if p)
            self.reply(
                f"프롬프트 (combined):\n---\n{content[:3000]}",
                reply_to=[msg_id], project=project,
            )
            dequeue_message(msg_id)
            return

        if text.startswith("/manager"):
            from daemon.globals import manager_wake_event
            parts = text.split(None, 1)
            sub = parts[1] if len(parts) > 1 else ""
            state = _read_json(MANAGER_STATE_PATH, {})
            if sub == "run":
                state["last_run"] = None
                _write_json(MANAGER_STATE_PATH, state)
                manager_wake_event.set()
                self.reply("매니저 사이클을 즉시 시작합니다.", reply_to=[msg_id], project=project)
            else:
                phase = state.get("current_phase", "idle")
                last_run = state.get("last_run", "없음")
                run_count = state.get("run_count", 0)
                awaiting = state.get("awaiting_feedback", False)
                convs = state.get("project_conversations", {})
                conv_info = ", ".join(f"{k}({v.get('turns', 0)}턴)" for k, v in convs.items()) or "없음"
                self.reply(
                    f"매니저 상태:\n"
                    f"Phase: {phase}\n"
                    f"Last run: {last_run}\n"
                    f"Cycles: {run_count}\n"
                    f"Awaiting feedback: {awaiting}\n"
                    f"Recent conversations: {conv_info}",
                    reply_to=[msg_id], project=project,
                )
            dequeue_message(msg_id)
            return

        if text.startswith("/do "):
            task_text = text[4:].strip()
            if not task_text:
                self.reply("사용법: /do <작업 지시> 또는 /do <턴수> <작업 지시>", reply_to=[msg_id], project=project)
                dequeue_message(msg_id)
                return
            if g._manager_instance is None:
                self.reply("매니저가 비활성화 상태입니다.", reply_to=[msg_id], project=project)
                dequeue_message(msg_id)
                return
            max_turns = 50
            parts = task_text.split(None, 1)
            if parts and parts[0].isdigit():
                max_turns = int(parts[0])
                task_text = parts[1] if len(parts) > 1 else ""
                if not task_text:
                    self.reply("사용법: /do <턴수> <작업 지시>", reply_to=[msg_id], project=project)
                    dequeue_message(msg_id)
                    return
            context = _fetch_recent_conversation(project, limit=10)
            g._manager_instance.enqueue_deep_task(project, task_text, context=context, max_turns=max_turns)
            self.reply(f"매니저에 작업을 등록했습니다 (최대 {max_turns}턴). 완료되면 알려드릴게요.\n→ {task_text[:100]}", reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            return

        if text.startswith("/task"):
            parts = text.split(None, 2)
            if len(parts) == 1:
                current_task_name = get_current_task(project)
                desc = get_task_description(project, current_task_name)
                reply_text = f"현재 작업: {current_task_name}"
                if desc:
                    reply_text += f" — {desc}"
                self.reply(reply_text, reply_to=[msg_id], project=project)
            elif parts[1] == "list":
                all_tasks = list_tasks(project)
                current_task_name = get_current_task(project)
                lines = []
                for name, info in all_tasks.items():
                    marker = "→ " if name == current_task_name else "  "
                    desc = info.get("description", "")
                    line = f"{marker}{name}"
                    if desc:
                        line += f" — {desc}"
                    lines.append(line)
                self.reply("작업 목록:\n" + "\n".join(lines), reply_to=[msg_id], project=project)
            else:
                task_name = parts[1]
                description = parts[2] if len(parts) > 2 else ""
                set_current_task(project, task_name, description)
                logger.info(f"[{self.bot_name}] Task switched: {project} → {task_name}")
                self.reply(f"작업 전환: {task_name}", reply_to=[msg_id], project=project)
            dequeue_message(msg_id)
            return

        # Reply context: 댓글 기능 — 원본 메시지 맥락을 프롬프트에 포함
        text = _with_reply_context(msg, text)

        # 팀원이 보낸 메시지면 맨 위에 발신자 표시 (명령어 처리 뒤라 /명령 매칭을 깨지 않고,
        # 댓글 블록 뒤라 머리말이 "댓글:" 안에 파묻히지 않는다). codex·team 경로도 이 text 를 쓴다.
        # 검진 키워드(「검진 시작」·/검진 등)는 데몬이 고정 지시로 바꾼다 — 모델의 스킬 선택에 맡기지 않는다 (2026-10-07)
        from daemon.checkup_trigger import expand_checkup_trigger
        text = expand_checkup_trigger(text) or text
        text = with_sender(msg, text)

        # Append file paths to prompt
        prompt_text = _with_file_lines(text, downloaded_paths)

        # 직전 턴이 강제 킬로 끝난 프로젝트면 상태확인 가드를 1회 주입 (계획서 D6)
        from daemon.utils import pop_interrupted_flag
        if pop_interrupted_flag(project):
            prompt_text = (
                "[안내: 직전 턴이 사용자에 의해 강제 중단되었습니다. 파일/작업이 반쪽 상태일 수 있으니 "
                "git status 와 관련 파일 상태를 먼저 확인한 뒤 진행하세요.]\n\n" + prompt_text
            )

        uid = resolve_user_id()
        if uid:
            clear_stop_requested(uid)

        # Engine selection: branch own setting → parent project → "claude"
        from daemon.supabase import _fetch_project_settings
        _proj = project
        _branch_engine = None
        if project.startswith("branch:"):
            from daemon.branches import fetch_branch
            _bd = fetch_branch(int(project.split(":")[1]))
            _proj = _bd.get("project_id", "general") if _bd else "general"
            _branch_engine = (_bd or {}).get("engine")
        elif project.startswith("kanban:"):
            from daemon.kanban import _fetch_kanban_card
            _kc = _fetch_kanban_card(int(project.split(":")[1]))
            _proj = _kc.get("project_id", "general") if _kc else "general"
        _engine = _branch_engine or _fetch_project_settings(_proj).get("engine") or "claude"
        if g.MEMBER_SPACE:
            _engine = "claude"   # 막이 · 열쇠가 클로드에 맞춰져 있고, 회사의 다른 엔진 로그인은 닫혀 있다

        # D10/D8: team branch with lazy import fallback
        try:
            from daemon.team import is_team_project, process_team_message
        except ImportError:
            is_team_project = lambda _: False
            process_team_message = None

        _check_project = _proj
        _branch_id = int(project.split(":")[1]) if project.startswith("branch:") else None
        _is_team = not g.MEMBER_SPACE and is_team_project(_check_project)

        is_timeout_followup = msg.get("_is_timeout_followup", False)

        # 팀 분기는 timed_out 을 반환하지 않으므로 기본값을 먼저 둔다
        # (없으면 아래 `if timed_out ...` 이 UnboundLocalError 로 팀 프로젝트를 크래시시킴)
        timed_out = False
        _segments: list[str] = []
        _live_out: list[dict] = []   # 이 턴이 도는 동안 넣은 메시지들(daemon/live_turns.py) — read 가 False 면 못 읽힌 것
        external_notice.reset_dead_end()   # 이 스레드의 앞선 턴이 남긴 표시를 지운다

        # 엔진 전환 인계(2026-12-15): 이 담당의 직전 턴과 엔진이 다르면 — 세션이 남은 엔진은 이어받고 떠나 있던 구간의 대화를
        # 이번 메시지 앞에 붙이고, 세션이 없는 엔진은 인계 메모를 새로 저장해 새 세션으로 연다(daemon/engine_handoff.py).
        _handoff = None
        _turn_started = time.time()
        if not (_is_team and process_team_message):
            try:
                _handoff = engine_handoff.prepare(
                    project, _engine, engine_handoff.msg_epoch(msg),
                    notify=lambda _t: self.reply(_t, reply_to=[msg_id], project=project, is_final=False))
                if _handoff.get("block"):
                    prompt_text = _handoff["block"] + prompt_text
            except Exception as e:  # noqa: BLE001 — 인계 준비가 실패해도 턴은 돈다
                logger.error(f"[{self.bot_name}] engine handoff prepare failed for {project}: {e}", exc_info=True)
                _handoff = None
            if _side and _engine == "claude":
                prompt_text = owner_turn.catch_up(project, msg) + prompt_text
            _turn_started = time.time()

        g.turn_tl.msg_id = msg_id if type(msg_id) is int else None   # 이 턴의 사용량이 누구의 글에서 나왔는지 서버가 찾는다
        if _is_team and process_team_message:
            response, tool_lines = process_team_message(
                prompt_text, project, self, msg_id, _branch_id,
                team_project=_check_project,
            )
        elif _engine == "codex":
            response, sid, tool_lines, timed_out = run_codex(prompt_text, project)
        elif _engine == "gemini":
            response, sid, tool_lines, timed_out = run_gemini(prompt_text, project)
        else:
            # 한 턴에 시각이 다른 발화가 여러 개 나올 수 있다(백그라운드 작업 완료로 턴 재개).
            # 각 발화를 따로 받아 개별 메시지로 보내면 각자의 타임스탬프가 찍힌다.
            with owner_turn.running(project, _side):
                response, sid, tool_lines, timed_out = run_claude(prompt_text, project, segments_out=_segments,
                                                                  live_out=_live_out,
                                                                  live_base_auto=is_live_base(msg) and not is_timeout_followup)

        # 실행 중에 넣은 메시지 정리 — 읽힌 것은 이 턴이 소비했다(답의 reply_to 에 넣고 디스크 큐에서 뺀다).
        # 유저가 지워 CLI 대기열에서 거둔 통(cancelled)은 어느 쪽도 아니다 — 사람 글은 러너가 이미 정리했고(디스크 · 서버),
        # 같이 탔던 자동 메시지만 아래에서 대기열로 되돌린다.
        _live_cancelled = [e for e in _live_out if e.get("cancelled")]
        _live_read = [e for e in _live_out if e.get("read") and not e.get("cancelled")]
        _live_unread = [e for e in _live_out if not e.get("read") and not e.get("cancelled")]
        _live_read_ids = [i for e in _live_read for i in live_turns.entry_ids(e)]
        msg["_live_ids"] = [i for e in _live_out for i in live_turns.entry_ids(e)]   # _process_message_safe 가 _spawned_ids 에서 뺀다
        for _e in _live_out:
            if _e.get("ephemeral"):
                cleanup_downloads(_e["ephemeral"])

        # 종료 드레인 상한 초과로 턴이 kill됨 — 응답 전송/dequeue 없이 종료해
        # 메시지를 큐에 남긴다. 재시작 후 _recover_after_restart가 --resume으로 재처리.
        # 실행 중에 넣은 메시지도(읽힌 것까지) 디스크 큐에 그대로 둔다 — 답이 나가지 않았으니 재시작 뒤 자기 턴으로 다시 돈다
        # (읽힌 것은 세션에 한 번 더 들어갈 수 있지만, 잃는 것보다 낫다).
        if response == SHUTDOWN_INTERRUPTED:
            logger.info(f"[{self.bot_name}] msg #{msg_id} interrupted by shutdown — left in queue for auto-resume")
            if _handoff:
                try:
                    engine_handoff.abort(_handoff)   # 새 세션으로 열려고 비운 옛 세션을 되돌린다 — 재시작 뒤 다시 준비한다
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[{self.bot_name}] engine handoff abort failed for {project}: {e}")
            return

        # 이 엔진이 이번 턴에 세션을 남기고 답까지 냈을 때만 「지금 엔진」으로 적는다(아니면 다음 턴이 인계를 다시 준비한다)
        if _handoff:
            try:
                engine_handoff.commit(_handoff, _turn_started, ok=not engine_handoff.turn_failed(response, timed_out))
            except Exception as e:  # noqa: BLE001
                logger.error(f"[{self.bot_name}] engine handoff commit failed for {project}: {e}")
        if _engine == "claude" and not _is_team:
            owner_turn.done(project, _side, ok=not engine_handoff.turn_failed(response, timed_out))

        for _lid in _live_read_ids:
            dequeue_message(_lid)
        # 못 읽힌 메시지는 평소 대기열로 돌려보낸다 — 그 사이에 온 메시지보다 앞줄에 서서 자기 턴으로 돈다.
        # 디스크 큐에서는 빼지 않는다: 넣을 때 서버에 처리완료로 적었으므로 디스크 기록이 유일한 복구 근거다
        # (그 턴이 끝날 때 process_message 가 뺀다).
        for _e in _live_unread:
            for _m in _e.get("msgs") or []:
                logger.info(f"[{self.bot_name}] mid-turn msg #{_m.get('id')} was not read before the turn ended ({project}) — requeued as its own turn")
                self._dispatcher.enqueue({**_m, "_live_requeue": True}, front=True)
        for _e in _live_cancelled:
            for _m in (_e.get("msgs") or [])[1:]:   # 맨 앞은 유저가 지운 사람 글이다 — 그 글에 같이 탔던 릴레이 · 알림은 잃지 않는다
                logger.info(f"[{self.bot_name}] auto msg #{_m.get('id')} rode on a deleted waiting message ({project}) — requeued as its own turn")
                self._dispatcher.enqueue({**_m, "_live_requeue": True}, front=True)
        if _live_read_ids:
            _extra = [i for i in _live_read_ids if i not in turn_ids]
            # 자동 턴(하트비트 · 릴레이)에 사람 메시지가 끼어들어 읽혔으면 사람 메시지를 reply_to 맨 앞에 둔다 — 서버의
            # 「조용한 하트비트」 판정이 reply_to[0] 을 보므로, 사람에게 한 답이 접혀 숨는 일이 없게.
            _human_first = [i for e in _live_read for m in (e.get("msgs") or []) if not is_automatic(m)
                            for i in [m.get("id")] if i in _extra]
            if is_automatic(msg) and _human_first:
                turn_ids = _human_first + turn_ids + [i for i in _extra if i not in _human_first]
            elif body_text(msg).startswith("[heartbeat]"):
                # 하트비트 턴에 릴레이가 들어와 읽혔으면 릴레이를 맨 앞에 — 그 일을 한 답이 「할 일 없음」으로 접혀 숨지 않게
                turn_ids = _extra + turn_ids
            else:
                turn_ids = turn_ids + _extra

        # 이 턴이 고정 문구(로그인 만료·계정 한도)로 끝났는가 — 러너가 남긴 표시를 꺼내 둔다(안내는 답장·dequeue 뒤에 보낸다)
        _dead_end = external_notice.take_dead_end()

        # Timeout auto-followup: 타임아웃 시 자동으로 1회 후속 질문
        from daemon.globals import SESSION_MANAGER_PROJECT
        _is_manager_project = (_check_project == SESSION_MANAGER_PROJECT or project == SESSION_MANAGER_PROJECT)
        if timed_out and not is_timeout_followup and not _is_team and not _is_manager_project:
            logger.info(f"[{self.bot_name}] Timeout detected for {project}, scheduling auto-followup")

        # D8: skip post-processing for team projects (already handled inside process_team_message)
        if not _is_team:
            # Rewriter — skip for manager-injected messages
            from daemon.manager.thread import ManagerThread
            is_manager_msg = text.startswith(ManagerThread.MANAGER_PREFIX)
            _do_rewrite = not text.startswith("/") and not is_manager_msg and not read_guard.guarded(project)   # 다시 쓰는 클로드는 막이 밖에서 돈다

            # 발화가 여러 개면 각각 별도 메시지로 → 각자 자기 시각이 찍혀 맥락 파악이 쉬워진다.
            # 하나뿐이면(대부분) 기존과 동일하게 합본 하나만 보낸다.
            _outgoing = _segments if len(_segments) > 1 else [response]
            for _msg_text in _outgoing:
                if _do_rewrite:
                    _msg_text = rewrite_for_voice(_msg_text)
                for chunk in _split_text_chunks(_msg_text):
                    self.reply(chunk, reply_to=turn_ids, project=project, is_final=True)

            # 도구 로그는 본문 뒤에 보낸다 — 스트리밍 중 레이아웃(버블 위·도구 아래)과 완료 후 배치를 맞춤
            if tool_lines:
                self.reply("\n".join(tool_lines), reply_to=turn_ids, project=project, is_final=True, subtype="tool_log")

        self.reply("", reply_to=None, project=project, is_final=False)

        if _ephemeral_paths:
            cleanup_downloads(_ephemeral_paths)

        dequeue_message(msg_id)

        # 정찰이 깨운 하트비트가 「할 일 없음」으로 끝났는지 센다 — 많은 담당에게만 「정찰 점검 명령」 안내를 붙인다(daemon/scout.py)
        # 시간 초과 · 엔진 오류 · 고정 문구(로그인 만료 · 계정 한도)로 끝난 턴은 판정이 아니므로 빼고 센다
        if not _dead_end and not engine_handoff.turn_failed(response, timed_out):
            scout.note_wake_result(project, body_text(msg), response)

        logger.info(f"[{self.bot_name}] Replied msg #{msg_id}: {len(response)} chars, team={_is_team}")

        # 외부 relay 로 온 글이 고정 문구로 끝났으면 보낸 쪽에 알린다 — 그 문구는 이 채팅에만 남아 보낸 쪽 담당은 답을
        # 계속 기다린다 (2026-11-23, external_notice.py). 팀 프로젝트는 한 턴에 엔진을 여러 번 불러 표시만으로는
        # 「답이 나갔는지」를 알 수 없어 뺀다(멀쩡한데 「답할 수 없는 상태」라고 알리는 오탐 방지).
        if _dead_end and not _is_team:
            self._notify_external_dead_end(_turn_parts, _proj, project, _dead_end)

        # Timeout auto-followup: 타임아웃 후 자동 1회 후속 질문 실행 (종료 중엔 새 턴 시작 금지)
        if timed_out and not is_timeout_followup and not _is_team and not _is_manager_project and not shutdown_event.is_set():
            logger.info(f"[{self.bot_name}] Executing timeout auto-followup for {project}")
            followup_msg = {
                "id": f"timeout_followup_{msg_id}",
                "text": "타임아웃이 발생했습니다. 이전 작업이 어디까지 진행됐는지 확인하고 보고해주세요.",
                "project": project,
                "metadata": {owner_turn.MARK: True} if _side == owner_turn.OWNER else None,   # 주인의 글을 잇는 턴이다
                "_is_timeout_followup": True,
            }
            try:
                self.process_message(followup_msg)
            except Exception as e:
                logger.error(f"[{self.bot_name}] Timeout followup failed: {e}")
            # 후속 턴이 도는 동안 넣은 메시지의 id 도 이 턴이 쥔 것으로 돌려준다(_spawned_ids 정리용)
            msg["_live_ids"] = list(msg.get("_live_ids") or []) + list(followup_msg.get("_live_ids") or [])

    @staticmethod
    def _is_live_meeting_paragraph(msg: dict) -> bool:
        """웹 회의 화면이 서기 브랜치에 보내는 단락 메시지 (평문 머리말로 판별)."""
        text = msg.get("text") or ""
        return (str(msg.get("project") or "").startswith("branch:")
                and text.startswith(("[라이브회의 단락 ", "[라이브회의 종료]")))

    def submit(self, msg: dict):
        """메시지를 처리 줄에 넣는다 — 라이브회의 단락은 전용 줄(즉시 스레드), 나머지는 디스패처 대기열.

        디스패처는 담당마다 한 턴만 스레드에 올리고(줄 선 메시지는 칸을 쥐지 않음), 사람 메시지를 먼저 보낸다.
        작업 중인 담당에게 온 사람 메시지는 그 턴에 바로 넣어 본다(실행 중 전달) — 못 넣으면 대기열로 간다."""
        if self._is_live_meeting_paragraph(msg):
            self._live_executor.submit(self._process_message_safe, msg)
            return
        if self._inject_candidate(msg):
            project = msg.get("project", "general") or "general"
            with self._lane_lock:
                self._lane_pending[project] = self._lane_pending.get(project, 0) + 1
            self._inject_lane.submit(self._inject_or_enqueue, msg)
            return
        self._dispatcher.enqueue(msg)
        # 릴레이 · 알림도 그 담당이 자동 턴을 돌고 있으면 그 턴에 넣는다(config stream_input_auto). 대기열을 먼저 거쳐
        # 대체 키(supersede) · 도착순이 그대로 적용되고, 창구가 줄 선 것을 도착순으로 꺼내 넣는다.
        if self._auto_inject_candidate(msg):
            self._inject_lane.submit(self._drain_auto_safe, msg.get("project", "general") or "general")

    # ── 실행 중 전달 (2026-11-30 · 계획서 peter-voice docs/plans/2026-11-30-mid-turn-messages.md) ──
    def _inject_candidate(self, msg: dict) -> bool:
        """이 메시지를 실행 중 전달 창구로 보낼까 — 값싼 판정만 한다(폴링 스레드에서 돈다)."""
        if not live_turns.enabled(config, g.IS_WINDOWS) or is_automatic(msg) or msg.get("_is_timeout_followup"):
            return False
        project = msg.get("project", "general") or "general"
        with self._lane_lock:
            if self._lane_pending.get(project):
                return True    # 앞선 메시지가 창구에 있다 — 순서를 지키려고 같이 창구를 거친다
        return live_turns.accepting(project)

    def _inject_or_enqueue(self, msg: dict):
        project = msg.get("project", "general") or "general"
        try:
            try:
                ok = self._inject(msg)
            except Exception as e:  # noqa: BLE001 — 창구가 실패해도 메시지는 평소 경로로 간다
                logger.error(f"[{self.bot_name}] mid-turn inject failed for msg {msg.get('id')}: {e}", exc_info=True)
                ok = False
            if not ok:
                self._dispatcher.enqueue(msg)
        finally:
            with self._lane_lock:
                n = self._lane_pending.get(project, 0) - 1
                if n > 0:
                    self._lane_pending[project] = n
                else:
                    self._lane_pending.pop(project, None)

    def _inject(self, msg: dict) -> bool:
        """사람 메시지를 그 담당의 실행 중인 턴에 넣는다. 넣었으면 True(대기열에 넣지 않는다)."""
        project = msg.get("project", "general") or "general"
        msg_id = msg.get("id")
        live = live_turns.get(project)
        if live is None or not live.accepting or shutdown_event.is_set():
            return False
        if msg_id in processed_ids or self._dispatcher.waiting_human(project):
            return False   # 좀비 재폴은 평소 경로가 재마킹한다 · 줄 선 사람 메시지가 있으면 그 뒤에 선다(순서 보존)
        m = decrypt_message(dict(msg))   # 복사본 — 못 넣으면 원본이 평소 경로로 간다
        text = (m.get("text") or "").strip()
        if not _plain_chat_text(text):
            return False
        from daemon import member_gate, read_guard
        if member_gate.is_company_member(m):
            if member_gate.blocked_notice(text):
                return False   # 막힌 명령은 평소 경로가 안내한다
            member_gate.note_staff()
            try:
                read_guard.note_member(project)
                closed = read_guard.guarded(project)
            except (read_guard.ReadGuardError, OSError):
                return False   # 평소 경로가 이유를 알린다
            if closed and not getattr(live, "guarded", False):
                return False   # 막이 없이 돌고 있는 턴에 직원의 글을 넣지 않는다 — 다음 턴부터 막이 안에서 돈다
        elif member_gate.is_guest(m, project):
            if member_gate.guest_notice(text) or not getattr(live, "guarded", False):
                return False   # 막힌 명령은 평소 경로가 안내하고, 막이를 켜기 전부터 돌던 턴에는 넣지 않는다
        if not owner_turn.may_join(m, project, bool(getattr(live, "guarded", False))):
            return False   # 주인의 글은 막이 없는 턴에서, 그 밖의 글은 막힌 턴에서 — 자기 쪽 턴을 기다린다
        files = m.get("files", [])
        if files and getattr(live, "guarded", False):
            return False   # 돌고 있는 턴의 막이는 이 첨부를 모른다 — 다음 턴에서 연다
        paths, ephemeral = resolve_files(files, member_gate.strict_files(m, project)) if files else ([], [])
        if not text and not paths:
            return False
        body = _with_file_lines(with_sender(m, _with_reply_context(m, text)), paths)
        # 같은 담당에 줄 서 있던 릴레이 · 알림은 같이 태운다 — 사람 글과 섞어서 보게 (하트비트는 줄에 남는다)
        # 이미 처리한 메시지가 폴에 다시 잡힌 것(좀비)은 태우지 않는다 — 줄에 남아 평소 경로가 처리완료를 다시 적는다
        # 막이 없이 도는 주인의 턴에는 자동 메시지를 태우지 않는다(그 줄의 것은 누구의 글도 아니라 may_join 이 막힌 턴에만 넣으라고 한다)
        riders = self._dispatcher.take_waiting_auto(
            project, accept=lambda m: bool(m.get("_live_requeue")) or m.get("id") not in processed_ids
        ) if owner_turn.may_join({}, project, bool(getattr(live, "guarded", False))) else []
        uid = None
        try:
            rider_text = ""
            if riders:
                rider_text = merge_messages(riders)["text"] if len(riders) > 1 else (riders[0].get("text") or "").strip()
            # 디스크 큐에 먼저 적는다(재시작 복구용 · 턴이 끝나면 뺀다) — 넣은 직후 죽어도 기록이 남고,
            # 턴 끝의 빼기가 먼저 돌아 이미 소비된 메시지가 디스크에 되살아나는 일도 없다
            # 사람 글의 기록에는 「실행 중인 턴에 넣었던 글」 표시를 남긴다 — 재시작으로 이 기록에서 되살아난 글은 서버에
            # 「대기 중」으로 남아 있으므로, 자기 턴을 시작할 때 표시를 내리고 그 사이 유저가 지웠는지 본다(process_message)
            enqueue_message({**msg, "_live_injected": True})
            for one in riders:
                enqueue_message(one)
            uid = live.inject(live_turns.mid_turn_text(body, rider_text), [msg] + riders, ephemeral=ephemeral)
        finally:
            if not uid:
                self._undo_live_inject(riders, also_dequeue=[msg])
                if ephemeral:
                    cleanup_downloads(ephemeral)
        if not uid:
            return False
        ids = [msg_id] + [r.get("id") for r in riders]
        processed_ids.update(ids)

        def _mark():   # 서버 표시는 창구(전 담당 공용 1칸)를 막지 않게 따로 — 재폴은 _spawned_ids 가 걸러 준다
            for i in ids:
                mark_message_processed(i)
            live_turns.post_state([msg_id], "queued", project, cancellable=live_turns.cancel_supported())
        threading.Thread(target=_mark, daemon=True, name="live-mark").start()
        logger.info(f"[{self.bot_name}] msg #{msg_id}: delivered into the running turn of {project}"
                    + (f" (+{len(riders)} waiting auto: {','.join('#' + str(r.get('id')) for r in riders)})" if riders else "")
                    + f", text={text[:80]}")
        return True

    # ── 자동 메시지를 실행 중인 턴에 넣기 (2026-12-01 · config stream_input_auto) ──
    def _auto_inject_candidate(self, msg: dict) -> bool:
        """값싼 판정(폴링 스레드) — 켜져 있고, 넣을 수 있는 종류이고, 그 담당의 턴에 자리가 있는가."""
        if not live_turns.auto_enabled(config, g.IS_WINDOWS) or msg.get("_is_timeout_followup"):
            return False
        if not is_live_auto(msg):
            return False
        return live_turns.auto_room(msg.get("project", "general") or "general", config) > 0

    def _drain_auto_safe(self, project: str):
        try:
            self._drain_auto_into_live(project)
        except Exception as e:  # noqa: BLE001 — 창구가 실패해도 메시지는 대기열에 있다(평소처럼 다음 턴)
            logger.error(f"[{self.bot_name}] mid-turn auto inject failed for {project}: {e}", exc_info=True)

    def _undo_live_inject(self, riders: list, also_dequeue: list | None = None):
        """실행 중인 턴에 못 넣었다(턴이 막 끝났거나 예외) — 꺼냈던 릴레이를 줄 앞에 되돌리는 것이 먼저다(잃지 않게).
        디스크 기록은 그 다음에 하나씩 거둔다(하나가 실패해도 나머지는 계속). 못 읽혀 되돌아왔던 것(_live_requeue)의 기록은
        둔다 — 서버에는 이미 처리완료라 그 기록이 유일한 복구 근거다(그 메시지의 턴이 끝날 때 process_message 가 뺀다)."""
        for r in riders:
            try:
                self._dispatcher.enqueue(r, front=True)
            except Exception as e:  # noqa: BLE001
                logger.error(f"[{self.bot_name}] could not put msg #{r.get('id')} back in the queue: {e}", exc_info=True)
        for one in list(also_dequeue or []) + [r for r in riders if not r.get("_live_requeue")]:
            try:
                dequeue_message(one.get("id"))
            except Exception as e:  # noqa: BLE001 — 기록이 남아도 그 메시지의 턴이 끝날 때 다시 뺀다
                logger.warning(f"[{self.bot_name}] could not clear the disk record of msg #{one.get('id')}: {e}")

    def _drain_auto_into_live(self, project: str) -> int:
        """그 담당에 줄 선 릴레이 · 알림을 도착순으로 꺼내 실행 중인 자동 턴에 한 통으로 넣는다. 넣은 통 수를 돌려준다.

        넣지 않는 경우(→ 대기열에 그대로, 평소처럼 다음 턴): 사람이 시킨 턴이거나 실행 중에 사람 글이 들어온 턴(그 답이
        릴레이 일만큼 늦어진다) · 줄 선 사람 메시지가 있을 때(그 사람의 턴이 늦어진다) · 상한(통 수 · 시간 창)을 넘은 턴 · 종료 중."""
        live = live_turns.get(project)
        if live is None or shutdown_event.is_set():
            return 0
        if self._dispatcher.waiting_human(project):
            return 0
        limit, window = live_turns.auto_limits(config)
        room = live.auto_room(limit, window)
        if room <= 0 or not owner_turn.may_join({}, project, bool(getattr(live, "guarded", False))):
            return 0

        def _fresh(m: dict) -> bool:
            # 이미 처리한 메시지가 폴에 다시 잡힌 것(좀비)은 꺼내지 않는다 — 줄에 남아 평소 경로가 처리완료를 다시 적는다.
            # 넣었다가 못 읽혀 되돌아온 것(_live_requeue)은 돈 적이 없으므로 넣는다.
            return is_live_auto(m) and (bool(m.get("_live_requeue")) or m.get("id") not in processed_ids)

        uid = None
        riders: list = []
        try:
            riders = self._dispatcher.take_waiting_auto(project, limit=room, accept=_fresh)
            if not riders:
                return 0
            body = merge_messages(riders)["text"] if len(riders) > 1 else (riders[0].get("text") or "").strip()
            for one in riders:   # 디스크 큐에 먼저 적는다(재시작 복구용 · 턴이 끝나면 뺀다) — _inject 와 같은 순서
                enqueue_message(one)
            uid = live.inject(live_turns.auto_mid_turn_text(body), riders, auto_only=True)
        finally:
            if not uid and riders:
                self._undo_live_inject(riders)
        if not uid:
            return 0
        ids = [r.get("id") for r in riders]
        processed_ids.update(ids)

        def _mark():
            for i in ids:
                mark_message_processed(i)
        threading.Thread(target=_mark, daemon=True, name="live-mark").start()
        logger.info(f"[{self.bot_name}] auto msg {','.join('#' + str(i) for i in ids)}: delivered into the running turn of "
                    f"{project} ({live.auto_injected}/{limit} this turn)")
        return len(riders)

    def queue_stats(self) -> dict:
        return self._dispatcher.stats()

    def shutdown_executors(self):
        self._dispatcher.stop()
        self._inject_lane.shutdown(wait=False, cancel_futures=True)
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._live_executor.shutdown(wait=False, cancel_futures=True)

    def _get_project_lock(self, project: str) -> threading.Lock:
        with project_locks_lock:
            if project not in project_locks:
                project_locks[project] = threading.Lock()
            return project_locks[project]

    def _process_message_safe(self, msg: dict):
        msg_id = msg.get("id")
        project = msg.get("project", "general") or "general"
        lock = self._get_project_lock(project)
        with self._inflight_lock:
            self._inflight += 1
        with g.turns_inflight_lock:   # 업데이터가 'CLI 교체는 턴이 없을 때' 를 판단하는 데 쓴다 (2026-11-16)
            g.turns_inflight += 1
        try:
            with lock:
                if shutdown_event.is_set():
                    # 종료 중 새 턴 시작 금지 — 메시지는 서버에 미처리로 남아
                    # (또는 큐에 남아) 재시작 후 재전달/재처리된다.
                    logger.info(f"[{self.bot_name}] msg {msg_id} skipped (shutting down) — will be reprocessed after restart")
                    return
                try:
                    self.process_message(msg)
                except Exception as e:
                    logger.error(f"[{self.bot_name}] Error msg {msg_id}: {e}", exc_info=True)
                    try:
                        self.reply(f"(처리 오류: {e})", reply_to=[msg_id], project=project)
                    except Exception:
                        pass
        finally:
            g.turn_tl.msg_id = None   # 이 스레드가 다음에 하는 일(칸반 등)의 사용량이 이 글의 것으로 세이지 않게
            with active_projects_lock:
                active_projects.discard(project)
            with self._spawned_lock:
                for _tid in turn_message_ids(msg) + list(msg.get("_live_ids") or []):
                    self._spawned_ids.discard(_tid)
            with self._inflight_lock:
                self._inflight -= 1
            with g.turns_inflight_lock:
                g.turns_inflight = max(0, g.turns_inflight - 1)
            self.heartbeat(is_working=False)

    def inflight_count(self) -> int:
        with self._inflight_lock:
            return self._inflight

    def run(self):
        import time
        logger.info(f"[{self.bot_name}] Worker started")
        self._dispatcher.start()
        _qs = self._dispatcher.stats()
        logger.info(f"[queue] dispatcher on: lanes {_qs['max_workers']}, human reserve {_qs['reserve']} "
                    f"(queued messages hold no lane; human first)")
        consecutive_errors = 0
        last_heartbeat = 0
        poll_interval = config.get("poll_interval_sec", 3)

        while not shutdown_event.is_set():
            try:
                now = time.time()
                if now - last_heartbeat > 30:
                    self.heartbeat(is_working=False)
                    sync_null_directories()
                    last_heartbeat = now

                messages = self.poll()

                if messages is None:
                    consecutive_errors += 1
                    wait = min(30, 2 ** consecutive_errors)
                    logger.warning(f"[{self.bot_name}] Poll error #{consecutive_errors}, wait {wait}s")
                    shutdown_event.wait(wait)
                    continue

                consecutive_errors = 0

                spawned_any = False
                for msg in messages:
                    if shutdown_event.is_set():
                        break
                    msg_id = msg.get("id")
                    with self._spawned_lock:
                        if msg_id in self._spawned_ids:
                            continue
                        self._spawned_ids.add(msg_id)
                    spawned_any = True
                    self.submit(msg)

                # kanban messages now flow through messages table (project="kanban:{card_id}")
                # No separate kanban_messages polling needed

                # 새로 시작한 처리가 없으면 반드시 대기한다. 폴 응답에 이미 처리중/좀비
                # 메시지만 있을 때 대기 없이 재폴링하면 핫루프가 된다.
                if not spawned_any:
                    shutdown_event.wait(poll_interval)

            except BaseException as e:
                if isinstance(e, (SystemExit, KeyboardInterrupt)):
                    logger.info(f"[{self.bot_name}] Worker received {type(e).__name__}, stopping")
                    shutdown_event.set()
                    break
                consecutive_errors += 1
                wait = min(30, 2 ** consecutive_errors)
                logger.error(f"[{self.bot_name}] Loop error: {e}", exc_info=True)
                shutdown_event.wait(wait)

        logger.info(f"[{self.bot_name}] Worker stopped")
