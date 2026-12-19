"""설정 UI 재로그인 브리지 (채팅 플로우와 같은 relogin.py 엔진 공유).

웹 설정 페이지 ↔ user_status DB ↔ 데몬을 이어준다. force_restart 폴링에 편승해
주기적으로 user_status.relogin_state 를 확인하고, 채팅 대신 DB 로 URL/결과를 주고받는다.

DB relogin_state 생명주기:
  (null/idle) → requested → starting → url_ready → code_submitted → verifying → done/failed

- requested: 유저가 [재로그인 시작] 클릭 → 데몬이 감지, 엔진 기동 → starting
- url_ready: 엔진이 URL 캡처 → DB 에 relogin_url + url_ready 기록 (유저가 링크/코드 입력)
- code_submitted: 유저가 코드 제출(relogin_code 세팅) → 데몬이 주입, 코드 즉시 소거 → verifying
- done/failed: 결과. 유저가 다시 시작하면 requested 로 리셋됨.
- null: 유저가 [취소] — 설정 화면이 띄운 로그인 프로세스를 끝낸다.

DB 와 엔진이 어긋나는 네 경우를 여기서 맞춘다 (2026-12-19 — 전에는 전부 「준비 중」이나 「실패」로 멈췄다):
  ① 취소했는데 엔진은 10분 동안 코드를 기다림 → 다시 시작하면 그 10분 동안 「준비 중」, 끝에 「실패」
  ② 인증 만료로 채팅 재로그인이 먼저 떠 있음 → 설정 화면에서 시작해도 그 세션이 끝날 때까지 「준비 중」
  ③ 진행 중에 데몬이 재시작됨 → 죽은 링크가 화면에 남고, 코드를 넣으면 「실패」
  ④ 결과를 DB 에 쓰다 통신이 끊김 → 「확인 중」에 영원히 멈춤

보안: relogin_code 는 주입 즉시 DB 에서 소거(None PATCH), 로그에 남기지 않는다.
"""

import daemon.globals as g
from daemon.globals import logger
from daemon import relogin
from daemon.supabase import get_relogin_status, patch_relogin


_ENGINE_ACTIVE = ("pending_url", "waiting_code", "verifying")
# DB 가 이 상태면 이 프로세스의 엔진이 설정 화면 세션을 쥐고 있어야 한다
_DB_HELD = ("starting", "url_ready", "verifying")
# DB 는 진행 중인데 엔진에 그 세션이 없는 폴링이 연속 몇 번째인가. 엔진이 방금 끝나 결과를 쓰는 중일 수 있어
# 한 번은 넘긴다(5초 주기 × 2회).
_ORPHAN_POLLS_BEFORE_CLOSE = 2
_orphan_polls = 0
# 지금 DB 에 걸린 요청을 위해 이 프로세스가 엔진을 띄웠는가. 엔진의 마지막 세션이 「설정 화면 것 · done」이어도
# 그것이 이번 요청의 것인지는 따로 알아야 한다 — 지난번에 성공한 세션의 done 을 새 요청의 결과로 쓰면
# 코드도 넣지 않았는데 화면에 「완료」가 뜬다(12/19 라이브 확인에서 잡음).
_flow_live = False
# 엔진을 띄울 때마다 올리는 요청 번호. 엔진의 알림(_on_event)은 자기가 뜰 때의 번호를 쥐고, 번호가 지금 것과 다르면
# DB 에 쓰지 않는다 — 취소되거나 새 요청으로 바뀐 옛 로그인이 늦게 보낸 링크·결과가 새 요청의 「starting」 위에 쓰이면
# 새 요청이 죽은 링크나 가짜 「완료」를 받는다(엔진은 상태를 쓴 뒤 lock 밖에서 알리고, 그 사이가 최대 15초까지 벌어진다).
_req_seq = 0
# 「starting」을 못 쓴 연속 횟수 — 로그를 5초마다 쌓지 않으려고 센다
_starting_write_fails = 0


def _make_on_event(seq: int):
    """relogin 엔진 → DB 반영 콜백 (설정 모드). seq = 이 로그인을 띄운 요청 번호."""
    def _on_event(ev: dict):
        t = ev.get("type")
        if seq != _req_seq:
            logger.info(f"[relogin-settings] late '{t}' from a login that was cancelled or replaced — not written")
            return
        if t == "url_ready":
            patch_relogin({"relogin_url": ev.get("url"), "relogin_state": "url_ready"})
            logger.info("[relogin-settings] url_ready -> DB")
        elif t == "done":
            patch_relogin({"relogin_state": "done", "relogin_code": None})
            logger.info("[relogin-settings] done -> DB")
        elif t == "failed":
            patch_relogin({"relogin_state": "failed", "relogin_code": None})
            logger.info("[relogin-settings] failed -> DB")
    return _on_event


def _end_request():
    """지금 걸려 있던 요청을 닫는다 — 이 뒤로 그 요청의 엔진이 늦게 보내는 링크·결과는 DB 에 쓰지 않는다."""
    global _flow_live, _req_seq
    if _flow_live:
        _req_seq += 1
    _flow_live = False


# 설정 화면 요청이 채팅 재로그인을 대신할 때 그 채팅에 보내는 한 줄 — 그 채팅에서 받은(받을) 링크의 코드는 통하지 않는다.
# 링크를 아직 못 보낸 때(준비 중)에도 맞는 말이어야 한다.
_SUPERSEDED_NOTICE = ("ℹ️ 설정 화면에서 재로그인을 새로 시작해서, 이 채팅에서 진행하던 로그인은 멈췄어요. "
                      "설정 화면에 나온 새 링크로 로그인해 주세요.")


def _target_dir():
    """설정 화면 재로그인이 로그인할 폴더 — 기본 계정(계정 자리가 걸려 있으면 그 자리)."""
    from daemon.limits import seat_config_dir
    return seat_config_dir("default")


def _start_engine() -> dict:
    global _req_seq
    _req_seq += 1
    return relogin.start("general", config_dir=_target_dir(), on_event=_make_on_event(_req_seq))


def poll_relogin(user_id: int):
    """메인 루프에서 주기 호출. user_status.relogin_state 를 보고 엔진을 구동한다."""
    global _orphan_polls, _flow_live, _starting_write_fails
    if user_id is None:
        return
    try:
        st = get_relogin_status(user_id)
    except Exception as e:
        logger.warning(f"[relogin-settings] poll error: {e}")
        return
    if not st:
        # 조회 실패 — 「모름」을 「취소됨(null)」으로 읽으면 통신이 한 번 끊길 때마다 진행 중인 로그인이 죽는다
        return

    state = st.get("relogin_state") or None
    if state == "idle":
        state = None
    eng = relogin.status()
    eng_state = eng.get("state")
    eng_active = eng_state in _ENGINE_ACTIVE
    mine = eng.get("mode") == "settings"     # 엔진의 지금(또는 마지막) 세션이 설정 화면이 띄운 것인가

    if state not in _DB_HELD:
        _orphan_polls = 0

    if state is None or state in ("done", "failed"):
        # null = 유저가 [취소]를 눌렀다. done/failed = 끝난 요청. 어느 쪽이든 설정 화면이 띄운 로그인이 아직 살아 있으면
        # 끝낸다(채팅 재로그인은 건드리지 않는다).
        _end_request()
        if eng_active and mine and relogin.cancel(settings_only=True).get("cancelled"):
            logger.info(f"[relogin-settings] DB is {state or 'cancelled'} — the settings-page login process ended")
        return

    if state == "requested":
        _end_request()
        from daemon.limits import account_policy
        pol = account_policy(_target_dir())
        if pol and pol.get("relogin") == "terminal":
            # 카드 823: 기본 폴더가 터미널 전용이면 띄우지 않는다. 어차피 거절될 요청이 살아 있는 채팅 재로그인을 끊지 않게 먼저 본다
            patch_relogin({"relogin_state": "failed", "relogin_url": None})
            logger.warning("[relogin-settings] refused — default account folder is terminal-only (relogin: terminal)")
            return
        if not patch_relogin({"relogin_state": "starting", "relogin_url": None}):
            # 서버에 「starting」을 못 썼다 — 여기서 로그인을 띄우면 서버는 여전히 requested 라 링크(url_ready)를 받지 않는다.
            # 띄우지 않고 다음 폴링(5초)에 다시 한다. 살아 있는 앞선 로그인(채팅 재로그인 포함)도 아직 끊지 않는다 —
            # 먼저 끊고 새 로그인을 못 띄우면 둘 다 잃는다.
            _starting_write_fails += 1
            if _starting_write_fails == 1 or _starting_write_fails % 12 == 0:
                logger.warning(f"[relogin-settings] could not write 'starting' ({_starting_write_fails}x) — will retry on the next poll")
            return
        _starting_write_fails = 0
        if eng_active:
            # ①② 앞선 시도가 아직 살아 있다. 방금 누른 쪽이 이긴다 — 옛 시도를 끝내고 새 링크를 만든다.
            # 끝내는 것이 채팅 재로그인이면 그 채팅에 「그 로그인은 멈췄다」고 한 줄 알린다.
            logger.info(f"[relogin-settings] new request supersedes an active {eng.get('mode')} login ({eng_state})")
            relogin.cancel(chat_notice=_SUPERSEDED_NOTICE)
        res = _start_engine()
        if res.get("state") == "terminal_only":
            # 카드 823: 기본 폴더가 터미널 전용으로 설정돼 있으면 엔진이 거절한다 — DB 를 failed 로 닫아 「starting」에 멈추지 않게
            patch_relogin({"relogin_state": "failed", "relogin_url": None})
            logger.warning("[relogin-settings] refused — default account folder is terminal-only (relogin: terminal)")
            return
        if not res.get("started"):
            # 끝내고 띄우는 사이에 채팅 쪽(인증 만료 턴)이 먼저 세션을 잡았다 — 한 번 더 뺏는다
            relogin.cancel(chat_notice=_SUPERSEDED_NOTICE)
            res = _start_engine()
        if not res.get("started"):
            patch_relogin({"relogin_state": "failed", "relogin_url": None})
            logger.warning(f"[relogin-settings] could not start the login engine: {res}")
            return
        _flow_live = True
        logger.info("[relogin-settings] engine started (requested->starting)")
        return

    if state == "code_submitted":
        if _flow_live and mine and eng_state in ("verifying", "done"):
            # 코드는 이미 넣었다 — 앞선 「verifying」 쓰기의 답이 끊겨 DB 가 아직 code_submitted 일 뿐이다.
            # 다시 넣거나 실패로 닫지 않고(검증은 돌고 있다) 상태만 다시 쓴다. 끝났으면 결과를 쓴다.
            patch_relogin({"relogin_code": None, "relogin_state": "done" if eng_state == "done" else "verifying"})
            return
        code = st.get("relogin_code")
        if code and eng_state == "waiting_code" and mine:
            res = relogin.submit_code(code)
        elif code:
            # ③ 이 코드를 받을 설정 화면 세션이 없다(데몬 재시작 등). 채팅 재로그인 세션에 넣으면 그쪽까지 실패한다
            res = {"ok": False, "reason": "no_settings_session"}
        else:
            res = {"ok": False, "reason": "no_code"}
        code = None
        # 코드는 결과와 무관하게 즉시 DB 에서 소거
        if res.get("ok"):
            patch_relogin({"relogin_code": None, "relogin_state": "verifying"})
            logger.info("[relogin-settings] code injected (code_submitted->verifying)")
        else:
            patch_relogin({"relogin_code": None, "relogin_state": "failed"})
            logger.warning(f"[relogin-settings] code rejected: {res.get('reason')}")
        return

    if state in _DB_HELD:
        if eng_active and mine:
            _orphan_polls = 0
            if state == "starting" and eng_state == "waiting_code" and eng.get("url"):
                # ④ 링크는 잡았는데 DB 에 쓰지 못했다 — 다시 쓴다
                if patch_relogin({"relogin_url": eng["url"], "relogin_state": "url_ready"}):
                    logger.info("[relogin-settings] url_ready -> DB (rewritten)")
            return
        # DB 는 진행 중인데 이 프로세스에는 그 세션이 없다
        _orphan_polls += 1
        if _orphan_polls < _ORPHAN_POLLS_BEFORE_CLOSE:
            return
        _orphan_polls = 0
        if _flow_live and mine and eng_state == "done":
            # ④ 이번 요청의 로그인은 끝났는데 결과를 DB 에 쓰지 못했다
            final = "done"
        else:
            # ③ 데몬이 도중에 재시작됐다(옛 로그인 프로세스는 죽었고 그 링크의 코드는 쓸 수 없다) · 엔진이 실패를 쓰지 못했다
            final = "failed"
        if patch_relogin({"relogin_state": final, "relogin_code": None}):
            # 쓴 뒤에 요청을 닫는다 — 못 썼으면 다음 차례(폴링 2회 뒤)에 같은 판정으로 다시 쓴다
            _end_request()
            logger.warning(f"[relogin-settings] DB said {state} but no such login is running here "
                           f"(engine {eng.get('mode')}/{eng_state}) -> {final}")
        return
