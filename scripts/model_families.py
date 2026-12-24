#!/usr/bin/env python3
"""모델 「종류」 → 실제 버전 (2026-12-25 Sean: 「오퍼스냐 페이블이냐만 정하고, 그 안에서는 무조건 최신」).

프로젝트 · 브랜치의 model 칸에는 종류 이름이 들어 있다 — Claude `opus` · `fable` · `sonnet` · `haiku`,
Codex `astra` · `sol` · `terra` · `luna`. 어느 버전이 그 종류의 「최신」인지는 웹 한 곳
(peter-voice-web `lib/modelCatalog.ts` → `GET /api/models/current`)이 정하고, 데몬은 그 표로 정식 모델 ID 를
만들어 CLI 에 넘긴다. 각 맥의 CLI 별칭에 맡기지 않는 이유: 맥마다 CLI 버전이 달라 「최신」이 갈리고
(12/25 실측: 고객 턴에 Sonnet 4.6 · Haiku 4.5 가 돌고 있었다), 새 버전이 나쁠 때 한 곳에서 되돌릴 수 없다.

- 표는 10분 캐시. 못 받으면 마지막으로 받은 표(디스크), 그것도 없으면 아래 BUILTIN.
- 정식 ID(`claude-opus-5-5` · `gpt-6.2-sol`)와 모르는 이름(`muse`)은 그대로 통과한다(시험 · 비상용).
- 그 맥의 CLI/계정이 표의 모델을 못 쓰면(`mark_unavailable`) 한 시간 동안 종류 이름(= CLI 별칭)을 대신 넘겨
  그 CLI 가 아는 최신으로 돌게 한다.
- Codex 는 로그인 요금제마다 열리는 모델이 달라 그 계정의 서버 목록(`models_cache.json`)을 같이 본다.

self 데몬(daemon/claude_runner.py 등)과 cloud_daemon.py 가 같이 쓴다 — 표준 라이브러리만 쓴다.
시험: scripts/test_model_families.py
"""
import json
import logging
import os
import re
import threading
import time
import urllib.request

CLAUDE_FAMILIES = ("opus", "fable", "sonnet", "haiku")
CODEX_FAMILIES = ("astra", "sol", "terra", "luna")

# 웹 표를 한 번도 못 받은 맥의 마지막 보루. 웹 lib/modelCatalog.ts 의 MODEL_FAMILIES 와 같은 값으로 둔다
# (달라도 웹 표가 이긴다 — 이 값은 표를 못 받을 때만 쓰인다).
BUILTIN = {
    "claude": {"opus": "claude-opus-5-6", "fable": "claude-fable-5-2", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"},
    "codex": {"astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol", "terra": "gpt-6.1-terra", "luna": "gpt-6-luna"},
    "default": "opus",
}

TTL_SEC = 600           # 받은 표를 믿는 시간
RETRY_SEC = 60          # 못 받았을 때 다시 물어보기까지
FETCH_TIMEOUT_SEC = 3   # 턴 시작 길목이라 짧게
UNAVAILABLE_SEC = 3600  # 「이 맥에서 못 쓰는 모델」 표시가 남는 시간

_CLAUDE_ID_RE = re.compile(r"^claude-(opus|fable|sonnet|haiku)-[0-9][0-9a-z.\-]{0,24}$")
_CODEX_ID_RE = re.compile(r"^gpt-[0-9][0-9.]{0,8}-(astra|sol|terra|luna)$")
# Claude Code 가 「그 모델을 못 쓴다」고 할 때의 글 (2.1.358 실측: `--model claude-opus-9-9` → exit 1 ·
# result "There's an issue with the selected model (…). It may not exist or you may not have access to it." · api_error_status 404)
_UNAVAILABLE_RE = re.compile(r"issue with the selected model|model[^.\n]{0,60}(may not exist|does not exist|not have access)", re.I)

_lock = threading.Lock()
_state = {"api_url": None, "disk": None, "table": None, "at": 0.0, "next_try": 0.0, "fetch": None}
_unavailable: dict[str, float] = {}
_log = logging.getLogger("model-families")


def configure(api_url: str | None = None, disk_path=None, logger=None, fetch=None) -> None:
    """어디서 표를 받고 어디에 남길지. 여러 번 불러도 된다(값이 있는 것만 덮는다)."""
    global _log
    with _lock:
        if api_url:
            _state["api_url"] = str(api_url).rstrip("/")
        if disk_path:
            _state["disk"] = str(disk_path)
        if fetch is not None:
            _state["fetch"] = fetch
    if logger is not None:
        _log = logger


def _reset_for_test() -> None:
    with _lock:
        _state.update({"api_url": None, "disk": None, "table": None, "at": 0.0, "next_try": 0.0, "fetch": None})
        _unavailable.clear()


def _valid(d) -> dict | None:
    """받은 표가 믿을 만한 꼴인지. 종류와 ID 가 어긋나거나 글자가 이상하면 통째로 버린다(반쯤 믿지 않는다)."""
    if not isinstance(d, dict):
        return None
    claude, codex, default = d.get("claude"), d.get("codex"), d.get("default")
    if not isinstance(claude, dict) or default not in CLAUDE_FAMILIES:
        return None
    out = {"claude": {}, "codex": {}, "default": default}
    for fam in CLAUDE_FAMILIES:
        mid = claude.get(fam)
        m = _CLAUDE_ID_RE.match(mid) if isinstance(mid, str) else None
        if not m or m.group(1) != fam:
            return None
        out["claude"][fam] = mid
    for fam in CODEX_FAMILIES:
        mid = codex.get(fam) if isinstance(codex, dict) else None
        m = _CODEX_ID_RE.match(mid) if isinstance(mid, str) else None
        # Codex 줄이 없거나 이상하면 그 줄만 내장값 — Claude 쪽 표까지 버릴 이유는 아니다
        out["codex"][fam] = mid if (m and m.group(1) == fam) else BUILTIN["codex"][fam]
    return out


def _http_fetch(api_url: str) -> dict | None:
    req = urllib.request.Request(api_url + "/api/models/current", headers={"Accept": "application/json", "User-Agent": "petervoice-daemon"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SEC) as resp:
        if resp.status != 200:
            return None
        return json.loads(resp.read(65536).decode("utf-8"))


def _read_disk(path: str | None) -> dict | None:
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return _valid(json.load(f))
    except Exception:
        return None


def _write_disk(path: str | None, table_: dict) -> None:
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(table_, f)
        os.replace(tmp, path)
    except Exception:
        pass


def table() -> dict:
    """지금의 표 {"claude": {종류: ID}, "codex": {종류: ID}, "default": 종류}. 실패해도 항상 표를 돌려준다."""
    now = time.time()
    with _lock:
        cur, at, next_try = _state["table"], _state["at"], _state["next_try"]
        api_url, disk, fetch = _state["api_url"], _state["disk"], _state["fetch"]
        if cur and now - at < TTL_SEC:
            return cur
        if now < next_try:
            return cur or _read_disk(disk) or BUILTIN
        _state["next_try"] = now + RETRY_SEC  # 여러 턴이 한꺼번에 물으러 가지 않게 먼저 미룬다
    got = None
    if api_url or fetch:
        try:
            got = _valid((fetch or _http_fetch)(api_url))
            if got is None:
                _log.warning("[models] /api/models/current 응답이 표 꼴이 아니다 — 이전 표를 쓴다")
        except Exception as e:  # 404(웹이 아직 옛 판) · 시간 초과 · 끊김
            _log.info(f"[models] 표를 못 받았다({type(e).__name__}) — 이전 표를 쓴다")
    with _lock:
        if got:
            changed = got != _state["table"]
            _state["table"], _state["at"] = got, now
            if changed:
                _log.info(f"[models] 표 claude={got['claude']} codex={got['codex']} default={got['default']}")
                _write_disk(disk, got)
            return got
        return _state["table"] or _read_disk(disk) or BUILTIN


def family_of(value) -> str | None:
    """`claude-opus-5-5` → opus · `gpt-6.2-sol` → sol · 종류 이름은 그대로 · 그 밖(`muse` · `gpt-5.5`)은 None."""
    v = str(value or "").strip().lower()
    if v in CLAUDE_FAMILIES or v in CODEX_FAMILIES:
        return v
    m = _CLAUDE_ID_RE.match(v) or _CODEX_ID_RE.match(v)
    return m.group(1) if m else None


def is_claude_code(value) -> bool:
    v = str(value or "").strip().lower()
    return v.startswith("claude") or v in CLAUDE_FAMILIES


def is_codex_code(value) -> bool:
    v = str(value or "").strip().lower()
    return v.startswith("gpt-") or v in CODEX_FAMILIES


def mark_unavailable(model_id: str) -> None:
    """이 맥의 CLI/계정이 이 정식 ID 를 못 쓴다 — 한동안 종류 이름(CLI 별칭)을 대신 넘긴다."""
    if model_id:
        with _lock:
            _unavailable[str(model_id)] = time.time() + UNAVAILABLE_SEC


def _is_unavailable(model_id: str) -> bool:
    with _lock:
        until = _unavailable.get(model_id)
        if until and until < time.time():
            _unavailable.pop(model_id, None)
            return False
        return bool(until)


def is_model_unavailable_error(text) -> bool:
    return bool(_UNAVAILABLE_RE.search(str(text or "")))


def resolve_claude(value, default: bool = True) -> str | None:
    """Claude CLI `--model` 에 넘길 값.

    종류 이름 → 표의 정식 ID. 빈칸 · Codex 값 → (default 면) 기본 종류, 아니면 None.
    정식 ID · 모르는 이름은 그대로. 이 맥에서 못 쓴다고 표시된 ID 는 그 종류 이름으로 바꿔 돌려준다."""
    v = str(value or "").strip()
    if is_codex_code(v):
        v = ""
    t = table()
    if not v:
        if not default:
            return None
        v = t["default"]
    low = v.lower()
    if low in CLAUDE_FAMILIES:
        mid = t["claude"][low]
        return low if _is_unavailable(mid) else mid
    if _is_unavailable(v):
        return family_of(v) or v
    return v


def codex_other_provider(home: str | None) -> bool:
    """그 좌석이 OpenAI 가 아닌 공급자로 도는가 — config.toml 맨 위(첫 [섹션] 앞)에 `model_provider` 가 있다(로컬 모델 등)."""
    if not home:
        return False
    try:
        with open(os.path.join(home, "config.toml"), "r", encoding="utf-8") as f:
            top = re.split(r"(?m)^[ \t]*\[", f.read(), maxsplit=1)[0]
    except Exception:
        return False
    return bool(re.search(r"(?m)^[ \t]*model_provider[ \t]*=", top))


def codex_account_models(home: str | None) -> list[str] | None:
    """그 좌석 계정에서 고를 수 있는 모델을 우선순위 순으로 — Codex CLI 가 서버에서 받아 둔 `models_cache.json`.

    못 읽으면 None. 다른 공급자를 쓰는 좌석도 None: 그 폴더에 옛 로그인의 목록이 남아 있어도 OpenAI 모델 이름을 넘기면 안 된다."""
    if not home or codex_other_provider(home):
        return None
    try:
        with open(os.path.join(home, "models_cache.json"), "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return None
    rows = d.get("models") if isinstance(d, dict) else d
    if not isinstance(rows, list):
        return None
    picked = []
    for m in rows:
        if not isinstance(m, dict) or m.get("visibility") != "list":
            continue
        slug, pr = m.get("slug"), m.get("priority")
        if isinstance(slug, str) and slug and isinstance(pr, (int, float)) and not isinstance(pr, bool):
            picked.append((pr, slug))
    picked.sort(key=lambda x: x[0])
    return [s for _, s in picked] or None


def resolve_codex(value, home: str | None) -> tuple[str | None, str]:
    """Codex CLI `-m` 에 넘길 값과 고른 근거.

    - 정식 ID · 모르는 이름(`gpt-6.2-sol` · `muse`) → 그대로 ("explicit")
    - 종류 이름 → ① 표의 버전이 그 계정 목록에 있으면 그것("table") ② 그 계정 목록에서 같은 종류의 1순위("account-family")
      ③ 그 종류가 없으면 그 계정의 1순위("account-top") ④ 목록을 못 읽으면 표의 값("table-nolist")
    - 빈칸 · Claude 값 → 그 계정의 1순위("account-top"), 목록이 없으면 None("none") — 부르는 쪽이 config 값이나 CLI 기본으로 간다
    - 다른 공급자 좌석(로컬 모델 등)에서 종류 · 빈칸 → None("other-provider") — OpenAI 이름을 넘기지 않고 그 좌석 설정의 모델로 돌게 한다"""
    v = str(value or "").strip()
    if is_claude_code(v):
        v = ""
    low = v.lower()
    if v and low not in CODEX_FAMILIES:
        return v, "explicit"
    if codex_other_provider(home):
        return None, "other-provider"
    acct = codex_account_models(home)
    if low in CODEX_FAMILIES:
        want = table()["codex"][low]
        if acct is None:
            return want, "table-nolist"
        if want in acct:
            return want, "table"
        same = [s for s in acct if family_of(s) == low]
        if same:
            return same[0], "account-family"
        return acct[0], "account-top"
    if acct:
        return acct[0], "account-top"
    return None, "none"
