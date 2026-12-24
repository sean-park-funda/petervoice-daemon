#!/usr/bin/env python3
"""모델 「종류 → 실제 버전」 시험 (2026-12-25) — 표 받기 · 못 받을 때 · 이 맥에서 못 쓰는 모델 · Codex 계정 목록.
실행: python3 scripts/test_model_families.py
"""
import json
import sys
import tempfile
from pathlib import Path

import queue  # noqa: F401,E402  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

import model_families as mf  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


B = mf.BUILTIN
NEW = {"claude": {"opus": "claude-opus-5-7", "fable": "claude-fable-5-2", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"},
       "codex": {"astra": "gpt-6.4-astra", "sol": "gpt-6.2-sol", "terra": "gpt-6.1-terra", "luna": "gpt-6-luna"}, "default": "opus"}

# ── 종류 읽기
for value, want in [("opus", "opus"), ("Fable", "fable"), ("claude-opus-5-5", "opus"), ("claude-opus-4-7", "opus"), ("claude-opus-5", "opus"),
                    ("claude-fable-5-1", "fable"), ("claude-sonnet-5-6", "sonnet"), ("claude-haiku-4-5-20251001", "haiku"),
                    ("gpt-6.3-astra", "astra"), ("gpt-6-luna", "luna"), ("gpt-5.6-terra", "terra"), ("sol", "sol"),
                    ("gpt-5.5", None), ("gpt-5.4-mini", None), ("muse", None), ("gemini-4-argon", None), ("", None), (None, None),
                    ("claude-opus-5-5; rm -rf", None), ("opus-plan", None)]:
    check(f"family_of({value!r}) = {want!r}", mf.family_of(value) == want, mf.family_of(value))
check("is_codex_code", mf.is_codex_code("gpt-6-sol") and mf.is_codex_code("astra") and not mf.is_codex_code("opus") and not mf.is_codex_code(None))
check("is_claude_code", mf.is_claude_code("claude-x") and mf.is_claude_code("fable") and not mf.is_claude_code("astra") and not mf.is_claude_code("muse"))

# ── 표를 한 번도 못 받은 맥: 내장값
mf._reset_for_test()
check("설정 전: 종류 → 내장 ID", mf.resolve_claude("opus") == B["claude"]["opus"] and mf.resolve_claude("haiku") == B["claude"]["haiku"])
check("빈칸 → 기본 종류", mf.resolve_claude(None) == B["claude"]["opus"] and mf.resolve_claude("") == B["claude"]["opus"])
check("빈칸 · default=False → None", mf.resolve_claude(None, default=False) is None)
check("정식 ID 는 그대로", mf.resolve_claude("claude-opus-5-5") == "claude-opus-5-5" and mf.resolve_claude("claude-opus-4-7") == "claude-opus-4-7")
check("모르는 이름은 그대로", mf.resolve_claude("opus-plan") == "opus-plan")
check("Codex 값이 남아 있으면 기본으로", mf.resolve_claude("gpt-6.3-astra") == B["claude"]["opus"] and mf.resolve_claude("astra") == B["claude"]["opus"])
check("Codex 값 · default=False → None", mf.resolve_claude("gpt-6-sol", default=False) is None)

# ── 표 받기 · 캐시 · 디스크
with tempfile.TemporaryDirectory() as td:
    disk = Path(td) / "model-current.json"
    calls = []

    def fetch_ok(url):
        calls.append(url)
        return NEW

    mf._reset_for_test()
    mf.configure("https://web.example/", disk, fetch=fetch_ok)
    check("받은 표가 내장값을 이긴다", mf.resolve_claude("opus") == "claude-opus-5-7", mf.resolve_claude("opus"))
    check("주소 끝 / 를 떼고 부른다", calls == ["https://web.example"], calls)
    mf.resolve_claude("sonnet"); mf.resolve_claude(None); mf.resolve_codex("astra", None)
    check("10분 안에는 다시 묻지 않는다", len(calls) == 1, len(calls))
    check("받은 표를 디스크에 남긴다", json.loads(disk.read_text()) == NEW)

    # 다시 뜬 데몬 · 웹이 죽어 있음 → 디스크의 마지막 표
    def fetch_fail(url):
        calls.append("fail")
        raise TimeoutError("down")

    mf._reset_for_test()
    mf.configure("https://web.example", disk, fetch=fetch_fail)
    n0 = len(calls)
    check("못 받으면 디스크의 마지막 표", mf.resolve_claude("opus") == "claude-opus-5-7", mf.resolve_claude("opus"))
    mf.resolve_claude("opus"); mf.resolve_claude("opus")
    check("실패 뒤 1분은 다시 묻지 않는다", len(calls) - n0 == 1, len(calls) - n0)
    mf._state["next_try"] = 0
    mf.resolve_claude("opus")
    check("1분 뒤에는 다시 묻는다", len(calls) - n0 == 2, len(calls) - n0)

    # 받던 표가 있는데 다음 응답이 이상함 → 받던 표 유지
    seq = [NEW, {"claude": {"opus": "claude-sonnet-5-6"}, "default": "opus"}, "garbage", None,
           {**NEW, "claude": {**NEW["claude"], "opus": "rm -rf /"}}, {**NEW, "default": "astra"}]

    def fetch_seq(url):
        return seq.pop(0)

    mf._reset_for_test()
    mf.configure("https://web.example", disk, fetch=fetch_seq)
    check("첫 표", mf.resolve_claude("opus") == "claude-opus-5-7")
    for label in ("종류와 ID 가 어긋난 표", "글자열", "빈 응답", "이상한 글자의 ID", "기본 종류가 Claude 종류가 아님"):
        mf._state["at"] = 0; mf._state["next_try"] = 0
        check(f"이상한 응답({label}) → 받던 표 유지", mf.resolve_claude("opus") == "claude-opus-5-7" and mf.table() == NEW, mf.table())

    # Codex 줄이 없는 표 → Claude 는 받은 값, Codex 는 내장값
    mf._reset_for_test()
    mf.configure("https://web.example", Path(td) / "other.json", fetch=lambda url: {"claude": NEW["claude"], "default": "sonnet"})
    check("Codex 줄 없는 표: Claude 는 받은 값", mf.resolve_claude("opus") == "claude-opus-5-7")
    check("Codex 줄 없는 표: Codex 는 내장값", mf.table()["codex"] == B["codex"])
    check("기본 종류도 표를 따른다", mf.resolve_claude(None) == "claude-sonnet-5-6")

    # 디스크 파일이 깨져 있음 → 내장값
    bad = Path(td) / "bad.json"; bad.write_text("{broken")
    mf._reset_for_test()
    mf.configure("https://web.example", bad, fetch=fetch_fail)
    check("디스크가 깨졌고 못 받으면 내장값", mf.resolve_claude("opus") == B["claude"]["opus"])

# ── 이 맥에서 못 쓰는 모델
REAL_ERR = "There's an issue with the selected model (claude-opus-9-9). It may not exist or you may not have access to it. Run --model to pick a different model."
check("실측 오류 글을 잡는다", mf.is_model_unavailable_error(REAL_ERR))
check("API 404 꼴도 잡는다", mf.is_model_unavailable_error('{"type":"not_found_error","message":"model: claude-opus-9-9 does not exist"}'))
for other in ["You've hit your limit · resets 3pm", "Opus weekly limit reached ∙ resets Dec 27", "API Error: 529 Overloaded", "prompt is too long: 195529 tokens",
              "Invalid API key · Please run /login", "could not process image", "", None]:
    check(f"다른 오류는 안 잡는다: {str(other)[:30]!r}", not mf.is_model_unavailable_error(other))

mf._reset_for_test()
opus = B["claude"]["opus"]
mf.mark_unavailable(opus)
check("못 쓰는 ID: 종류 → 종류 이름(CLI 별칭)", mf.resolve_claude("opus") == "opus", mf.resolve_claude("opus"))
check("못 쓰는 ID: 빈칸(기본)도 종류 이름", mf.resolve_claude(None) == "opus")
check("못 쓰는 ID: 그 ID 가 박혀 있어도 종류 이름", mf.resolve_claude(opus) == "opus")
check("다른 종류는 그대로", mf.resolve_claude("sonnet") == B["claude"]["sonnet"])
mf.mark_unavailable("claude-opus-4-7")
check("은퇴한 옛 ID 가 박혀 있으면 종류 이름", mf.resolve_claude("claude-opus-4-7") == "opus")
mf._unavailable[opus] = 1.0  # 기한이 지남
check("한 시간 뒤에는 다시 표의 ID", mf.resolve_claude("opus") == opus)
mf.mark_unavailable("")
check("빈 값 표시는 무시", "" not in mf._unavailable)

# ── Codex: 그 계정의 서버 목록
REAL = {"fetched_at": "2026-12-24T14:56:38Z", "client_version": "0.180.0", "models": [
    {"slug": "gpt-6.2-astra", "priority": 2, "visibility": "list"}, {"slug": "gpt-6.3-astra", "priority": 1, "visibility": "list"},
    {"slug": "gpt-6.2-sol", "priority": 3, "visibility": "list"}, {"slug": "gpt-reserve", "priority": 4, "visibility": "hide"},
    {"slug": "gpt-6.1-terra", "priority": 5, "visibility": "list"}, {"slug": "gpt-6.1-sol", "priority": 6, "visibility": "list"},
    {"slug": "gpt-6-astra", "priority": 7, "visibility": "list"}, {"slug": "gpt-6-luna", "priority": 9, "visibility": "list"},
    {"slug": "gpt-5.6-sol", "priority": 10, "visibility": "hide"}, {"slug": "gpt-5.6-luna", "priority": 12, "visibility": "list"},
    {"slug": 7, "priority": 0, "visibility": "list"}, {"slug": "no-priority", "visibility": "list"}, "junk"]}
FREE = {"models": [{"slug": "gpt-6-luna", "priority": 9, "visibility": "list"}, {"slug": "gpt-5.6-terra", "priority": 11, "visibility": "list"},
                   {"slug": "gpt-5.6-luna", "priority": 12, "visibility": "list"}]}
OLDER = {"models": [{"slug": "gpt-6.2-astra", "priority": 1, "visibility": "list"}, {"slug": "gpt-6.2-sol", "priority": 2, "visibility": "list"}]}


def home_with(cache=None, toml=None):
    d = Path(tempfile.mkdtemp(prefix="codex-home-"))
    if cache is not None:
        (d / "models_cache.json").write_text(cache if isinstance(cache, str) else json.dumps(cache))
    if toml is not None:
        (d / "config.toml").write_text(toml)
    return str(d)


mf._reset_for_test()
pro, free, older = home_with(REAL, 'model = "gpt-6-astra"\n'), home_with(FREE), home_with(OLDER)
local = home_with(REAL, 'model = "muse"\nmodel_provider = "local"\n')
empty, broken = home_with(), home_with("{broken")
check("목록: 우선순위 순 · 숨김 · 이상한 줄 제외", mf.codex_account_models(pro) == ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna", "gpt-5.6-luna"], mf.codex_account_models(pro))
check("다른 공급자 좌석은 목록이 있어도 None", mf.codex_account_models(local) is None)
check("목록 파일 없음 · 깨짐 · 폴더 없음 → None", mf.codex_account_models(empty) is None and mf.codex_account_models(broken) is None and mf.codex_account_models(None) is None and mf.codex_account_models("/nonexistent/x") is None)
check("목록이 비면 None", mf.codex_account_models(home_with({"models": []})) is None)

R = mf.resolve_codex
check("종류 → 표의 버전(그 계정에 있음)", R("astra", pro) == ("gpt-6.3-astra", "table"), R("astra", pro))
check("종류 4개 전부", [R(f, pro)[0] for f in ("astra", "sol", "terra", "luna")] == ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"])
check("표의 버전이 그 계정에 없으면 같은 종류의 1순위", R("astra", older) == ("gpt-6.2-astra", "account-family"), R("astra", older))
check("무료 계정 · terra → 그 계정의 terra", R("terra", free) == ("gpt-5.6-terra", "account-family"), R("terra", free))
check("그 종류가 아예 없으면 그 계정의 1순위", R("astra", free) == ("gpt-6-luna", "account-top"), R("astra", free))
check("목록을 못 읽으면 표의 값", R("sol", empty) == ("gpt-6.2-sol", "table-nolist") and R("sol", None) == ("gpt-6.2-sol", "table-nolist"))
check("빈칸 → 그 계정의 1순위", R(None, pro) == ("gpt-6.3-astra", "account-top") and R("", free) == ("gpt-6-luna", "account-top"))
check("빈칸 · 목록 없음 → None", R(None, empty) == (None, "none"))
check("Claude 값이 남아 있으면 빈칸으로 본다", R("claude-opus-5-5", pro) == ("gpt-6.3-astra", "account-top") and R("fable", empty) == (None, "none"))
check("정식 ID 는 그대로", R("gpt-6.2-sol", pro) == ("gpt-6.2-sol", "explicit") and R("gpt-5.5", free) == ("gpt-5.5", "explicit"))
check("다른 공급자의 이름은 그대로", R("muse", local) == ("muse", "explicit"))
check("다른 공급자 좌석 · 빈칸 → None(OpenAI 이름을 넘기지 않는다)", R(None, local) == (None, "other-provider"), R(None, local))
check("다른 공급자 좌석 · 종류 → None(표의 OpenAI 이름을 넘기지 않는다)", R("sol", local) == (None, "other-provider"), R("sol", local))
check("주석 줄의 model_provider 는 다른 공급자가 아니다", not mf.codex_other_provider(home_with(REAL, '# model_provider = "local"\nmodel = "gpt-6-astra"\n')))
check("[섹션] 안의 model_provider 는 다른 공급자가 아니다", R("astra", home_with(REAL, 'model = "gpt-6-astra"\n[profiles.x]\nmodel_provider = "local"\n')) == ("gpt-6.3-astra", "table"))
check("config.toml 없음 · 폴더 없음 → 다른 공급자 아님", not mf.codex_other_provider(empty) and not mf.codex_other_provider(None) and not mf.codex_other_provider("/nonexistent/x"))
check("대문자 종류도 읽는다", R("Astra", pro)[0] == "gpt-6.3-astra" and mf.resolve_claude("Opus") == B["claude"]["opus"])

# ── 데몬에 묶인 자리: 한도 폴백 · 소스 확인
from daemon import claude_runner as cr  # noqa: E402

mf._reset_for_test()
cr.config.pop("limit_fallback_model", None)
cr.config.pop("api_url", None)
F = cr._fallback_model
check("Fable 한도 → 지금의 Opus", F("claude-fable-5-2") == B["claude"]["opus"], F("claude-fable-5-2"))
check("Opus 한도 → 지금의 Sonnet", F(B["claude"]["opus"]) == B["claude"]["sonnet"] and F("claude-opus-5") == B["claude"]["sonnet"] and F("opus") == B["claude"]["sonnet"])
check("Sonnet · Haiku 는 더 내리지 않는다", F(B["claude"]["sonnet"]) is None and F("haiku") is None and F("") is None)
cr.config["limit_fallback_model"] = "haiku"
check("config 의 종류 이름도 표로 바뀐다", F("claude-opus-5-6") == B["claude"]["haiku"], F("claude-opus-5-6"))
cr.config["limit_fallback_model"] = B["claude"]["sonnet"]
check("config 값이 지금 모델과 같으면 사슬로", F(B["claude"]["sonnet"]) is None and F("claude-fable-5-2") == B["claude"]["sonnet"])
cr.config.pop("limit_fallback_model", None)

src = "\n".join((ROOT / p).read_text(encoding="utf-8") for p in
                ("daemon/claude_runner.py", "daemon/kanban.py", "daemon/summon.py", "daemon/bp.py", "daemon/scout.py", "cloud_daemon.py"))
import re  # noqa: E402
pinned = sorted(set(re.findall(r"""["'](claude-(?:opus|fable|sonnet|haiku)-[0-9][0-9a-z.\-]*)["']""", src)))
check("실행 경로에 박힌 Claude 버전이 없다", pinned == [], pinned)
check("본 실행이 resolve_claude 를 거친다", "model = resolve_claude(_model_raw or config.get(\"claude_model\"))" in src)
check("Codex 실행이 resolve_codex 를 거친다", "resolve_codex(" in src and "codex_home or _codex_home()" in src)
check("다른 공급자 좌석에는 config 기본 모델도 넘기지 않는다", 'if not model and _model_how != "other-provider":' in src)
check("못 쓰는 모델 재시도는 맥락을 붙이기 전의 원문으로", "return run_claude(_orig_prompt, project, _retry_count, 0,\n                            session_key_override=session_key_override, prompt_override=prompt_override,\n                            stream_to_chat=stream_to_chat, segments_out=segments_out,\n                            model_override=model_override, _limit_retry=_limit_retry)" in src)
check("못 쓰는 모델 재시도가 표시를 남긴 뒤 다시 띄운다", src.index("model_families.mark_unavailable(model)") < src.index("unavailable on this machine"))

print("\n%d FAILED" % fails if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
