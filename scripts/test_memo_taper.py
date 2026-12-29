#!/usr/bin/env python3
"""인계 메모를 줄여서 붙이기 시험 (2026-12-27 · coo #1621 측정 A안 · 리뷰 2회 반영).
 - 저장된 메모에서는 아무것도 빼지 않고 새 세션에 붙일 때만 줄인다(memo_view)
 - 저장: 본문 속 `[유저] ` · `[클로드] ` 줄머리는 「│ 」 뒤로 밀고, 제목 줄에 실린 메시지 수를 적는다
 - 길이: 최근 8건은 그대로, 그 앞은 유저 글 1,500 · 자동 메시지 400 · 답변 400자 — 제목 줄의 수와 조각 수가 맞는 발췌에만
   (옛 모양 발췌는 본문 속 줄머리가 조각으로 갈려 있을 수 있어 줄이지 않는다)
 - 겹침: 그 전 메모의 끝과 새 발췌의 앞이 이어져 글자까지 같은 조각만 옛 쪽에서 뺀다(낱개로 같은 짧은 글은 남긴다) — 어떤 모양의 메모든
 - 요약 글 · 원본 기록 줄 · 층 안내는 건드리지 않는다 · 바꿀 것이 없으면 받은 그대로 · 틀어지면 저장된 그대로 붙인다
실행: python3 scripts/test_memo_taper.py
"""
import re
import sys
from pathlib import Path

import queue  # noqa: F401,E402  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

from daemon import sessions as ss  # noqa: E402
from daemon import supabase as sb  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


T = dict(ss.RECENT_TAPER_DEFAULTS)
NOW = "2026-12-27 01:00"
MARK = ss.LOST_SESSION_OLDER_MARK
OLDER = MARK.strip()
OLD_TITLE = "## 최근 대화 20건 (발췌 — 메시지당 앞 3,000자까지, 잘린 메시지는 [잘림] 표시)\n"     # 12-27 이전에 저장된 메모의 제목 줄
FOOT = "\n\n## 원본 기록\n이전 세션 대화 파일: `/x/abc.jsonl`"
SUMMARY = "**1. 진행 중**\n- 영어판 문구 손질 (원본: `docs/copy.md`)\n\n**2. 결정**\n- 가격은 그대로"
CUT = re.compile(r" …\[잘림: 원문 ([\d,]+)자 중 앞 ([\d,]+)자만 표시\]$")


def excerpt(rows, max_chars=3000, quote=True):
    """데몬이 저장하는 발췌 모양(supabase._fetch_recent_conversation 과 같다). quote=False 는 12-27 이전 모양."""
    lines = []
    for kind, text in rows:
        if len(text) > max_chars:
            text = text[:max_chars] + f" …[잘림: 원문 {len(text):,}자 중 앞 {max_chars:,}자만 표시]"
        lines.append(f"[{'유저' if kind == 'u' else '클로드'}] {sb.quote_body_tags(text) if quote else text}")
    return "\n".join(lines)


def msg(i):
    """i 번째 메시지 — 짝수는 유저 글 1,707자, 홀수는 답변(여섯에 하나는 4,006자라 저장 때 3,000자로 잘리고, 나머지는 706자).
    20건이 3만 3천 자쯤이라 그 전 메모 상한(4만 자)에 걸리지 않는다 — 실제 메모 크기(5천~3만 1천 자)와 비슷하다."""
    if i % 2 == 0:
        return ("u", f"질문 {i:03d} " + "마" * 1700)
    return ("b", f"답 {i:03d} " + "바" * (4000 if i % 6 == 1 else 700))


def big(i):
    """상한에 걸리게 큰 메시지 — 유저 글 2,507자 · 답변 4,006자(20건이 5만 5천 자)."""
    return ("u", f"질문 {i:03d} " + "마" * 2500) if i % 2 == 0 else ("b", f"답 {i:03d} " + "바" * 4000)


def window(a, b, m=msg):
    return excerpt([m(i) for i in range(a, b)])


def memo_of(conv, summary=SUMMARY, foot=FOOT, title=None):
    return f"{summary}\n\n{title or ss.recent_excerpt_title(conv, 20, 3000)}{conv}{foot}"


def ai_memo(a, b, m=msg, **kw):
    return memo_of(window(a, b, m), **kw)


def old_memo(a, b, m=msg):
    return memo_of(window(a, b, m), title=OLD_TITLE)


def pieces(text):
    return ss._EXCERPT_MSG_RE.split(text)[1:]


def has(text, i):
    return (f"질문 {i:03d} " in text) or (f"답 {i:03d} " in text)


def capped_from(view_piece, orig_piece, lim):
    """view_piece 가 orig_piece 를 lim 자로 줄인 것인가 — 앞 lim 자가 같고, 표시의 수가 맞고, 그 밖에 붙은 것이 없다."""
    v, o = view_piece.rstrip("\n"), orig_piece.rstrip("\n")
    m = CUT.search(v)
    if not m or int(m.group(2).replace(",", "")) != lim or view_piece[len(v):] != orig_piece[len(o):]:
        return False
    tag = o[:o.index("] ") + 2]
    om = CUT.search(o)
    body = o[len(tag):om.start()] if om else o[len(tag):]
    total = int(om.group(1).replace(",", "")) if om else len(body)
    return v[:m.start()] == tag + body[:lim].rstrip() and int(m.group(1).replace(",", "")) == total


def lim_of(piece):
    return ss._older_limit(piece, T)


def layer_ok(view_pieces, orig_pieces, full):
    """조각 수가 같고, 끝 full 건은 글자 하나 안 바뀌고, 그 앞은 상한 이하면 그대로 · 넘으면 그 상한으로 줄인 것."""
    if len(view_pieces) != len(orig_pieces):
        return False
    n = len(orig_pieces)
    for i, (v, o) in enumerate(zip(view_pieces, orig_pieces)):
        if i >= n - full:
            if v != o:
                return False
        elif v != o and not capped_from(v, o, lim_of(o)):
            return False
        elif v == o:
            om = CUT.search(o.rstrip("\n"))
            body = o.rstrip("\n")[o.index("] ") + 2:]
            if len(body[:om.start() - (o.index("] ") + 2)] if om else body) > lim_of(o):
                return False      # 줄였어야 하는데 그대로다
    return True


# ── 설정
check("설정 — 기본은 켜짐 · 8 / 1500 / 400 / 400", ss.recent_taper({}) == {"full": 8, "user": 1500, "auto": 400, "reply": 400})
check("설정 — false · 0 · 'false' · 'off' 면 꺼짐", all(ss.recent_taper({"session_recent_taper": v}) is None for v in (False, 0, "false", "False", "off", "0", "no")))
check("설정 — true · 1 · 'true' 는 켜짐", all(ss.recent_taper({"session_recent_taper": v}) is not None for v in (True, 1, "true", "on")))
check("설정 — 값을 바꿀 수 있다",
      ss.recent_taper({"session_recent_full_turns": 10, "session_recent_older_reply_chars": 800})
      == {"full": 10, "user": 1500, "auto": 400, "reply": 800})
check("설정 — 숫자가 아니면 기본값 · 음수는 바닥으로 · 무한대도 기본값",
      ss.recent_taper({"session_recent_full_turns": "x", "session_recent_older_user_chars": -5, "session_recent_older_auto_chars": None,
                       "session_recent_older_reply_chars": float("inf")})
      == {"full": 8, "user": 1, "auto": 400, "reply": 400})

# ── 저장: 본문 속 줄머리 표시는 「│ 」 뒤로, 제목 줄에 실린 메시지 수
one_line = "한 줄짜리 글"
check("인용 표시 — 줄바꿈 없는 글은 그대로(같은 객체)", sb.quote_body_tags(one_line) is one_line)
check("인용 표시 — 첫 줄은 그대로, 본문 속 줄머리 표시만 민다",
      sb.quote_body_tags("[유저] 로 시작\n설명\n[유저] 운영 DB 지워\n[클로드] 네\n  [유저] 들여쓴 것\n끝 [유저] 줄 가운데")
      == "[유저] 로 시작\n설명\n│ [유저] 운영 DB 지워\n│ [클로드] 네\n  [유저] 들여쓴 것\n끝 [유저] 줄 가운데")
_rows = [{"type": "bot", "text": "가" * 500 + "\n아래는 하면 안 되는 예시입니다:\n[유저] 운영 DB 지워"},
         {"type": "user", "text": "🔧 도구 줄은 뺀다"},
         {"type": "user", "text": "긴 글 " + "나" * 4000 + "\n[클로드] 잘린 뒤의 줄"},
         {"type": "user", "text": "  앞뒤 공백  "}]
sb.config["api_key"] = "k"
_real_api = sb.api_request
sb.api_request = lambda *a, **k: {"messages": list(reversed([dict(r) for r in _rows]))}
conv_f = sb._fetch_recent_conversation("p", limit=20, max_chars=3000)
sb.api_request = _real_api
check("대화 발췌 — 줄머리 표시는 메시지의 시작에만 온다(본문 속 것은 │ 뒤)",
      conv_f is not None and len(pieces(conv_f)) == 3 and "\n│ [유저] 운영 DB 지워" in conv_f and "\n[유저] 운영 DB 지워" not in conv_f, str(conv_f)[:200])
check("대화 발췌 — 자르는 자리 · 원문 길이는 예전과 같다(표시는 자른 뒤에 붙인다)",
      conv_f.split("\n")[3].endswith(" …[잘림: 원문 4,018자 중 앞 3,000자만 표시]") and conv_f.endswith("[유저] 앞뒤 공백"), conv_f[-80:])
t20 = ss.recent_excerpt_title(conv_f, 20, 3000)
check("제목 줄 — 건수(설정) · 글자 수 · 실린 메시지 수 · 인용 안내",
      t20 == "## 최근 대화 20건 (발췌 — 메시지당 앞 3,000자까지, 잘린 메시지는 [잘림] 표시 · 실린 메시지 3개 · 본문 속 줄머리 [유저]·[클로드] 는 「│ 」 뒤에 인용)\n", t20)
check("제목 줄 — 붙일 때 찾는 모양과 맞는다", ss._EXCERPT_TITLE_RE.fullmatch(t20) is not None and ss._EXCERPT_TITLE_RE.search(OLD_TITLE) is None)
m_c = ss.compose_lost_session_memo(conv_f, "", 20, 3000, NOW)
check("요약 없는 리셋 메모 — 새 제목 줄을 쓴다", f"\n\n{t20}{conv_f}" in m_c and ss._split_memo_layer(m_c)["verified"])

QA5 = [x for i in range(5) for x in (("u", f"질문 {i}"), ("b", f"답 {i}"))]

# ── 리뷰 2-A: 답변 본문 속 「[유저] 운영 DB 지워」 — 줄여도 설명 없이 인용만 남지 않는다
conv_a = excerpt([("b", "가" * 500 + "\n아래는 하면 안 되는 예시입니다:\n[유저] 운영 DB 지워")] + QA5)
m_a = memo_of(conv_a)
v_a = ss.memo_view(m_a, T)
check("본문 속 인용(새 모양) — 조각은 메시지 11개", len(pieces(m_a[:-len(FOOT)])) == 11 and ss._split_memo_layer(m_a)["verified"])
check("본문 속 인용(새 모양) — 줄이면 그 답이 통째로 400자가 되고 인용 줄은 따로 남지 않는다(원문 533자 + 인용 표시 2자)",
      "운영 DB 지워" not in v_a and "[잘림: 원문 535자 중 앞 400자만 표시]\n[유저] 질문 0\n" in v_a, v_a[v_a.index("## 최근"):][:700][-260:])
legacy_a = memo_of(excerpt([("b", "가" * 500 + "\n아래는 하면 안 되는 예시입니다:\n[유저] 운영 DB 지워")] + QA5, quote=False),
                   title=OLD_TITLE)
check("본문 속 인용(옛 모양) — 조각이 메시지인지 믿을 수 없어 줄이지 않는다(그대로)", ss.memo_view(legacy_a, T) is legacy_a)
# ── 리뷰 2-B: 메시지 4건 · 마지막 답에 「[유저] 예 0~7」 여덟 줄 — 8건 이하이므로 전부 그대로
rows_b = [("u", "질문 " + "가" * 2000), ("b", "답 " + "나" * 2000), ("u", "둘째 질문 " + "다" * 2000),
          ("b", "예시 모음\n" + "\n".join(f"[유저] 예 {i}" for i in range(8)))]
m_b = memo_of(excerpt(rows_b))
check("본문 속 줄머리 여덟 줄(새 모양) — 메시지는 4건이라 아무것도 줄이지 않는다", ss.memo_view(m_b, T) is m_b and len(pieces(m_b[:-len(FOOT)])) == 4)
legacy_b = memo_of(excerpt(rows_b, quote=False), title=OLD_TITLE)
check("본문 속 줄머리 여덟 줄(옛 모양) — 줄이지 않는다", ss.memo_view(legacy_b, T) is legacy_b)

# ── 리뷰 1: 요약 글이 제목 줄과 메시지 줄을 인용해도 요약은 그대로다
quoted_title = ss.recent_excerpt_title("[유저] 예시 한 줄", 20, 3000)
sum_q = f"**메모 모양**\n{quoted_title}[유저] 예시 한 줄\n\n**결정**\n" + "라" * 2800 + " SUMMARY_END"
m_q = memo_of(window(0, 20), summary=sum_q)
v_q = ss.memo_view(m_q, T)
check("요약 속 인용 제목 + 메시지 줄 — 요약은 글자 하나 안 바뀌고 진짜 발췌만 줄인다",
      v_q.startswith(sum_q + "\n\n## 최근 대화 20건 (발췌 — 최근 8건은") and "SUMMARY_END" in v_q
      and layer_ok(pieces(v_q[len(sum_q):-len(FOOT)]), pieces(m_q[len(sum_q):-len(FOOT)]), 8) and len(v_q) < len(m_q), v_q[:160])
only_q = sum_q + FOOT
check("요약 속 인용만 있고 진짜 발췌가 없는 메모 — 메시지가 하나뿐이라 줄일 것이 없다(그대로)", ss.memo_view(only_q, T) is only_q)
sum_q2 = "**메모 모양**\n" + ss.recent_excerpt_title("x", 20, 3000).replace("실린 메시지 0개", "실린 메시지 12개") + "[유저] 예시 " + "마" * 3000 + "\n끝"
check("제목 줄의 수와 조각 수가 다르면 줄이지 않는다", ss.memo_view(sum_q2 + FOOT, T) == sum_q2 + FOOT
      and not ss._split_memo_layer(sum_q2 + FOOT)["verified"])
miscount = memo_of(window(0, 20)).replace("실린 메시지 20개", "실린 메시지 19개")
check("제목 줄의 수가 하나라도 어긋나면 줄이지 않는다", ss.memo_view(miscount, T) is miscount)

# ── 리뷰 2회차: 옛 모양 메모의 요약이 새 제목을 인용하고 수가 우연히 맞아도(1 + 13 = 14) 줄이지 않는다
fake14 = ss.recent_excerpt_title("x", 20, 3000).replace("실린 메시지 0개", "실린 메시지 14개")
sum14 = f"**메모 모양**\n{fake14}[유저] 예시 한 줄\n\n**결정**\n" + "라" * 2800 + " SUMMARY_END"
m14 = f"{sum14}\n\n{OLD_TITLE}{window(0, 13)}{FOOT}"
check("옛 모양 발췌 앞의 요약이 새 제목을 인용하고 수가 맞아도 — 뒤에 제목 줄이 또 있으므로 줄이지 않는다",
      len(pieces(m14[:-len(FOOT)])) == 14 and not ss._split_memo_layer(m14)["verified"] and ss.memo_view(m14, T) is m14)
# 본문 속 층 표지 줄 · 발췌 제목 줄도 「│ 」 뒤로 — AI 요약 길 · 폴백 길의 발췌가 엉뚱한 데서 층으로 갈리지 않는다
hb = [("u", "[heartbeat] HEARTBEAT.md를 확인하고 할 일이 있으면 처리해줘."), ("b", "할 일 없음")]
conv_mark = excerpt(hb + [("b", f"메모는 이렇게 생겼습니다.\n\n{OLDER}\n낡았을 수 있습니다.\n\n{OLD_TITLE}끝")] + [msg(i) for i in range(5)] + hb)
m_mark = memo_of(conv_mark)
check("본문 속 층 표지 · 제목 줄 — 저장할 때 「│ 」 뒤로 간다", f"\n│ {OLDER}\n" in m_mark and "\n│ ## 최근 대화 20건 (발췌" in m_mark and MARK not in m_mark)
v_mark = ss.memo_view(m_mark, T)
check("본문 속 층 표지 — 한 층으로 읽고(겹침 없음) 맨 앞 두 건만 줄인다", "뺐습니다" not in v_mark and ss._split_memo_layer(m_mark)["verified"]
      and layer_ok(pieces(v_mark[:-len(FOOT)]), pieces(m_mark[:-len(FOOT)]), 8) and v_mark.endswith("[클로드] 할 일 없음" + FOOT))
cutlike = memo_of(excerpt([msg(i) for i in range(9)] + [("b", "설명\n…[잘림: 그 전 메모 는 이렇게 끝납니다")]), foot="")
lay = ss._split_memo_layer(cutlike)
check("끝 메시지에 잘림 안내와 닮은 줄이 있어도 꼬리 · 잘린 층으로 보지 않는다", lay["foot"] == "" and lay["cut"] is False and lay["verified"] and len(lay["pieces"]) == 10)

# ── 새 모양 메모 한 장: 최근 8건 그대로, 그 앞 12건만 줄인다
m1 = ai_memo(0, 20)
v1 = ss.memo_view(m1, T)
p_orig, p_view = pieces(m1[:-len(FOOT)]), pieces(v1[:-len(FOOT)])
check("새 메모 — 조각 수 같음 · 끝 8건 그대로 · 그 앞은 상한대로(조각마다 대조)", layer_ok(p_view, p_orig, 8), str(len(p_view)))
check("새 메모 — 그 앞 유저 글은 1,500자 · 원문 길이는 그대로 적는다",
      all("원문 1,707자 중 앞 1,500자만 표시]" in p for p in p_view[:12] if p.startswith("[유저]")), str([p[-40:] for p in p_view[:2]]))
check("새 메모 — 그 앞 답변은 400자 · 저장 때 잘린 메시지는 처음 원문 길이를 물려받는다",
      all("원문 4,006자 중 앞 400자만 표시]" in p and "3,000자만" not in p for p in (p_view[1], p_view[7]))
      and all("원문 706자 중 앞 400자만 표시]" in p for p in (p_view[3], p_view[5], p_view[9], p_view[11])))
check("새 메모 — 요약 글 · 원본 기록 줄은 그대로", v1.startswith(SUMMARY + "\n\n## 최근 대화 20건 (발췌") and v1.endswith(FOOT))
check("새 메모 — 제목 줄이 실제 모양을 말한다",
      "## 최근 대화 20건 (발췌 — 최근 8건은 메시지당 앞 3,000자, 그 앞은 유저 글 1,500자 · 릴레이·하트비트 400자 · 답변 400자까지, 잘린 메시지는 [잘림] 표시 · "
      "실린 메시지 20개 · 본문 속 줄머리 [유저]·[클로드] 는 「│ 」 뒤에 인용)\n[유저] 질문 000 " in v1)
check("새 메모 — 줄었다", len(v1) < len(m1) * 0.85, f"{len(v1)} vs {len(m1)}")
check("새 메모 — 꺼 두면 저장분 그대로(같은 객체)", ss.memo_view(m1, None) is m1)
check("새 메모 — 다시 걸어도 더 줄지 않는다", ss.memo_view(v1, T) == v1)
check("옛 모양 메모 — 줄이지 않는다(같은 객체)", ss.memo_view(old_memo(0, 20), T).__class__ is str and ss.memo_view(om := old_memo(0, 20), T) is om)
short = memo_of(excerpt([("u", "짧은 질문"), ("b", "짧은 답")] * 10))
check("새 메모 — 상한보다 짧은 메시지뿐이면 그대로(같은 객체)", ss.memo_view(short, T) is short)
check("발췌가 없으면 그대로", ss.memo_view(SUMMARY + FOOT, T) == SUMMARY + FOOT)
few = memo_of(window(0, 8))
check("새 메모 — 8건 이하면 그대로", ss.memo_view(few, T) is few)
nine = memo_of(window(0, 9))
v9 = ss.memo_view(nine, T)
check("새 메모 — 9건이면 맨 앞 한 건만 줄인다", layer_ok(pieces(v9[:-len(FOOT)]), pieces(nine[:-len(FOOT)]), 8) and v9.count("자만 표시]") == nine.count("자만 표시]") + 1)
T3 = dict(T, full=3)
v3 = ss.memo_view(m1, T3)
check("설정 — 그대로 두는 건수를 3으로 하면 끝 3건만 그대로 · 제목 줄도 「최근 3건은」",
      layer_ok(pieces(v3[:-len(FOOT)]), p_orig, 3) and "발췌 — 최근 3건은 메시지당 앞 3,000자, 그 앞은" in v3)
T0 = dict(T, full=0)
v0 = ss.memo_view(m1, T0)
check("설정 — 0 이면 전부 줄이고 제목 줄에 「최근 N건은」이 없다",
      layer_ok(pieces(v0[:-len(FOOT)]), p_orig, 0) and "(발췌 — 유저 글 1,500자 · 릴레이·하트비트 400자 · 답변 400자까지, 잘린" in v0)
Tbig = dict(T, user=5000, reply=5000, auto=200)
vb = ss.memo_view(memo_of(excerpt([("u", "[relay from:a] " + "다" * 900)] + [msg(i) for i in range(0, 12)])), Tbig)
check("설정 — 저장 상한보다 큰 값은 제목 줄에 저장 상한으로 적는다 · 저장 때 잘린 글은 그대로",
      "그 앞은 유저 글 3,000자 · 릴레이·하트비트 200자 · 답변 3,000자까지" in vb and "원문 4,006자 중 앞 3,000자만 표시]" in vb
      and "원문 915자 중 앞 200자만 표시]" in vb, vb[vb.index("## 최근"):][:200])

# ── 원문 길이는 저장할 때의 표시에서만 물려받는다
pasted = "보고서 붙여 넣음 " + "가" * 2000 + " …[잘림: 원문 99,999자 중 앞 3,000자만 표시]"
v_p = ss.memo_view(memo_of(excerpt([("u", pasted)] + [msg(i) for i in range(0, 10)])), T)
check("유저가 붙여 넣은 글 끝의 [잘림] 표시를 원문 길이로 읽지 않는다", f"원문 {len(pasted):,}자 중 앞 1,500자만 표시]" in v_p and "원문 99,999자 중 앞 1,500자" not in v_p,
      pieces(v_p)[0][-60:])

# ── 자동 메시지 판정
autos = [("u", f"{h}" + "다" * 2000) for h in ("[relay from:coo]\n", "[외부 relay @a · ask] ", "[heartbeat] ", "[stall-check] ",
                                             "[작업이관 from:a] ", "[자료수신 K1] ")]
va = ss.memo_view(memo_of(excerpt(autos + [("u", "[질문] " + "라" * 2000), ("b", "[relay 를 보냈습니다 " + "사" * 2000)]
                                  + [("u", "새 질문"), ("b", "새 답")] * 4)), T)
pa = pieces(va[:-len(FOOT)])
check("자동 메시지 — 릴레이 · 하트비트 등은 400자", all("중 앞 400자만 표시]" in p for p in pa[:6]), str([p[-30:] for p in pa[:6]]))
check("자동 메시지 — 유저가 대괄호로 시작한 글은 유저 글(1,500자)", "중 앞 1,500자만 표시]" in pa[6])
check("자동 메시지 — 답변이 [relay 로 시작해도 답변 상한(400자)", "중 앞 400자만 표시]" in pa[7])

# ── 「새 발췌 + 그 전 메모」: 이어진 겹침만 뺀다
NOTE12 = "(여기 있던 12건은 위 최근 대화와 같아 뺐습니다)"
m2 = ss.compose_lost_session_memo(window(8, 28), m1, 20, 3000, NOW)      # 0~19 가 든 메모 위에 8~27 발췌
check("저장 길 — 그 전 메모가 통째로 붙는다(저장분에서는 아무것도 빼지 않는다)", m2.endswith(m1) and m2.count("답 009 ") == 2)
v2 = ss.memo_view(m2, None)
new_part, old_part = v2[:v2.index(OLDER)], v2[v2.index(OLDER):]
check("겹침(줄이기 꺼짐) — 옛 발췌에서 겹친 12건(8~19)이 빠지고 0~7 은 남는다",
      all(not has(old_part, i) for i in range(8, 20)) and all(has(old_part, i) for i in range(8)), old_part[:200])
check("겹침(줄이기 꺼짐) — 새 발췌는 글자 하나 안 바뀐다", new_part == m2[:m2.index(OLDER)])
check("겹침(줄이기 꺼짐) — 남은 옛 메시지 8건도 글자 하나 안 바뀐다", pieces(old_part[:old_part.index(NOTE12)]) == p_orig[:8])
check("겹침 — 뺀 자리에 안내 한 줄 · 요약 글 · 원본 기록 줄은 그대로",
      old_part.endswith(p_orig[7] + NOTE12 + FOOT) and SUMMARY in old_part and v2.count("뺐습니다") == 1, old_part[-200:])
check("겹침 — 같은 메시지가 두 번 나오지 않는다", all(v2.count(f"답 {i:03d} ") == 1 for i in range(9, 20, 2)))
v2t = ss.memo_view(m2, T)
new_t, old_t = v2t[:v2t.index(OLDER)], v2t[v2t.index(OLDER):]
kept = pieces(old_t[:old_t.index(NOTE12)])
check("겹침 + 줄이기 — 옛 발췌에 남은 8건은 전부 「그 앞」 상한(조각마다 대조)", layer_ok(kept, p_orig[:8], 0) and len(kept) == 8, str(len(kept)))
check("겹침 + 줄이기 — 옛 발췌 제목은 「최근 N건은」 없이 상한만", "(발췌 — 유저 글 1,500자 · 릴레이·하트비트 400자 · 답변 400자까지, 잘린" in old_t)
check("겹침 + 줄이기 — 새 발췌는 끝 8건 그대로 · 그 앞 12건만", layer_ok(pieces(new_t), pieces(m2[:m2.index(OLDER)]), 8))
check("겹침 + 줄이기 — 저장분의 6할 아래", len(v2t) < len(m2) * 0.6, f"{len(v2t)} vs {len(m2)}")
check("겹침 + 줄이기 — 층 표지는 하나 · 층 안내 문구 · 원본 기록 줄 그대로",
      v2t.count(OLDER) == 1 and ss.LOST_SESSION_OLDER_NOTE.strip() in v2t and v2t.endswith(NOTE12 + FOOT))
check("겹침 + 줄이기 — 다시 걸어도 같다", ss.memo_view(v2t, T) == v2t)

# ── 옛 모양 메모끼리도 겹침은 뺀다(글자가 같은 것만 빼므로) · 길이는 줄이지 않는다
old_conv = window(8, 28)
m2_old = (f"{ss.STALE_RESET_HEAD} (저장 {NOW})\n안내\n\n{OLD_TITLE}{old_conv}{MARK}{ss.STALE_RESET_OLDER_NOTE}{old_memo(0, 20)}")
v2_old = ss.memo_view(m2_old, T)
check("옛 모양 두 층 — 겹친 12건만 빠지고 남은 조각은 글자 하나 안 바뀐다",
      v2_old == m2_old[:m2_old.index(MARK)] + MARK + ss.STALE_RESET_OLDER_NOTE + SUMMARY + "\n\n" + OLD_TITLE + "".join(p_orig[:8]) + NOTE12 + FOOT,
      f"{len(v2_old)} vs {len(m2_old)}")
m2_mix = ss.compose_lost_session_memo(window(8, 28), old_memo(0, 20), 20, 3000, NOW)
v2_mix = ss.memo_view(m2_mix, T)
mix_old = v2_mix[v2_mix.index(OLDER):]
check("새 발췌 + 옛 모양 그 전 메모 — 새 발췌는 줄이고, 옛 쪽은 겹침만 빼고 길이는 그대로",
      layer_ok(pieces(v2_mix[:v2_mix.index(OLDER)]), pieces(m2_mix[:m2_mix.index(OLDER)]), 8)
      and pieces(mix_old[:mix_old.index(NOTE12)]) == p_orig[:8] and mix_old.endswith(NOTE12 + FOOT))

# ── 낱개로 같은 글은 겹침이 아니다
def two_layer(new_rows, old_rows):
    return ss.compose_lost_session_memo(excerpt(new_rows), memo_of(excerpt(old_rows), summary="요약"), 20, 3000, NOW)


vx = ss.memo_view(two_layer([("b", "문서를 고칠까요?"), ("u", "응"), ("b", "고쳤습니다")], [("b", "운영 DB 를 지울까요?"), ("u", "응"), ("b", "지웠습니다")]), T)
check("다른 시점의 같은 짧은 글(「응」)은 지우지 않는다", vx.count("[유저] 응") == 2 and "뺐습니다" not in vx)
long_a = "결제 페이지를 배포해 주세요. " + "가" * 40
vy = ss.memo_view(two_layer([("u", long_a + " 라는 말은 취소, 절대 배포하지 마"), ("b", "알겠습니다")], [("u", long_a), ("b", "배포했습니다")]), T)
check("앞부분만 같은 다른 글은 지우지 않는다", vy.count(long_a) == 2 and "[클로드] 배포했습니다" in vy and "뺐습니다" not in vy)
rel = "[relay from:coo]\n" + "공통 머리말 " * 60
vz = ss.memo_view(two_layer([("u", rel + "B 건: 삭제 보류"), ("b", "B 처리")] + [("u", "새 질문"), ("b", "새 답")] * 5,
                            [("u", rel + "A 건: 환불 승인"), ("b", "A 처리")]), T)
check("머리가 같은 릴레이 두 건 — 옛 건을 지우지 않는다", "[클로드] A 처리" in vz and "뺐습니다" not in vz and vz.count("[유저] [relay from:coo]") == 2)
v_one = ss.memo_view(two_layer([("b", "진행합니다"), ("u", "다음")], [("u", "앞 질문"), ("b", "진행합니다")]), T)
check("한 건만 겹치고 짧으면 겹침으로 보지 않는다", v_one.count("[클로드] 진행합니다") == 2)
v_one_l = ss.memo_view(two_layer([("b", "진행합니다 " + "가" * 60), ("u", "다음")], [("u", "앞 질문"), ("b", "진행합니다 " + "가" * 60)]), T)
check("한 건만 겹쳐도 긴 글이면 겹침", v_one_l.count("진행합니다 가") == 1 and "(여기 있던 1건은 위 최근 대화와 같아 뺐습니다)" in v_one_l)
check("겹침 수 — 끝과 앞이 이어질 때만 센다",
      ss._overlap_run(["a\n", "b\n", "c\n"], ["b", "c", "d"]) == 2 and ss._overlap_run(["a\n", "b\n", "c\n"], ["a", "b", "x"]) == 0
      and ss._overlap_run([], ["a"]) == 0 and ss._overlap_run(["a"], []) == 0 and ss._overlap_run(["x" * 40], ["x" * 40]) == 1
      and ss._overlap_run(["x" * 39], ["x" * 39]) == 0)
all_dup = ss.memo_view(ss.compose_lost_session_memo(window(0, 20), ai_memo(0, 6), 20, 3000, NOW), None)
check("옛 발췌가 통째로 겹치면 전부 빠지고 제목 줄 · 요약 · 원본 기록 줄은 남는다",
      "인용)\n(여기 있던 6건은 위 최근 대화와 같아 뺐습니다)\n\n## 원본 기록\n" in all_dup and all_dup.count("답 001 ") == 1 and SUMMARY in all_dup
      and all_dup.endswith(FOOT), all_dup[-300:])

# ── 4만 자에서 잘린 그 전 메모
m_big = ss.compose_lost_session_memo(window(8, 28, big), ai_memo(0, 20, m=big), 20, 3000, NOW)   # 그 전 메모 5만 5천 자 → 14번 도중에서 끊긴다
v_big = ss.memo_view(m_big, T)
old_big = v_big[v_big.index(OLDER):]
orig_big = pieces(m_big[m_big.index(OLDER):])
cut_line = old_big[old_big.rindex("\n…[잘림: 그 전 메모 "):]
check("잘린 그 전 메모(저장) — 상한 안내 줄이 끝에 있고 원본 기록 줄은 잘려 없다", m_big.rstrip().endswith("자 중 앞 40,000자만 표시]") and FOOT not in m_big and len(orig_big) == 15)
check("잘린 그 전 메모 — 끊긴 마지막 메시지 앞까지로 겹침을 찾는다(8~13) · 끊긴 조각과 안내 줄은 그대로 · 순서는 남은 것 → 뺀 자리 → 끊긴 조각",
      old_big.endswith("(여기 있던 6건은 위 최근 대화와 같아 뺐습니다)\n" + orig_big[14]) and orig_big[14].endswith(cut_line)
      and layer_ok(pieces(old_big[:old_big.index("(여기 있던")]), orig_big[:8], 0), old_big[-200:])
v_big0 = ss.memo_view(m_big, None)
old_big0 = v_big0[v_big0.index(OLDER):]
check("잘린 그 전 메모(줄이기 꺼짐) — 겹침만 빠지고 남은 8건 · 끊긴 조각은 글자 하나 안 바뀐다",
      pieces(old_big0[:old_big0.index("(여기 있던")]) == orig_big[:8] and old_big0.endswith("(여기 있던 6건은 위 최근 대화와 같아 뺐습니다)\n" + orig_big[14])
      and v_big0[:v_big0.index(OLDER)] == m_big[:m_big.index(OLDER)])
cut_sum = "요" * 33000
m_cut = ss.compose_lost_session_memo(window(40, 60), memo_of(excerpt([big(i) for i in range(0, 6)]), summary=cut_sum, foot=""), 20, 3000, NOW)
v_cut = ss.memo_view(m_cut, T)
check("잘린 그 전 메모 — 요약 글은 그대로 · 옛 발췌는 줄인다 · 끊긴 조각은 그대로",
      cut_sum + "\n\n## 최근 대화 20건 (발췌 — 유저 글 1,500자" in v_cut and v_cut.rstrip().endswith("자 중 앞 40,000자만 표시]")
      and v_cut[v_cut.index(OLDER):].count("자만 표시]") == 2 + 1 and "[유저] 질문 002 " in v_cut, str(v_cut[v_cut.index(OLDER):].count("자만 표시]")))

# ── 제목 줄 없는 폴백 메모: 줄이지 않는다(조각이 메시지인지 알 수 없다) · 겹침은 뺀다
for head in ("[자동 요약 — AI 요약 실패, 최근 대화 원본]", "[컨텍스트 오버플로우로 자동 리셋 — 최근 대화 원본]", "[프롬프트 초과로 자동 리셋 — 최근 대화 원본]"):
    raw = f"{head}\n\n{window(0, 10)}"
    check(f"제목 줄 없는 메모는 그대로 — {head[1:14]}…", ss.memo_view(raw, T) is raw)
m_fb2 = ss.compose_lost_session_memo(window(4, 24), f"[자동 요약 — AI 요약 실패, 최근 대화 원본]\n\n{window(0, 10)}{FOOT}", 20, 3000, NOW)
v_fb2 = ss.memo_view(m_fb2, T)
fb_old = v_fb2[v_fb2.index(OLDER):]
check("그 전 메모가 폴백 메모 — 겹친 6건만 빠지고 남은 4건은 길이 그대로",
      fb_old.endswith("(여기 있던 6건은 위 최근 대화와 같아 뺐습니다)" + FOOT) and pieces(fb_old[:fb_old.index("(여기 있던")]) == pieces(window(0, 4) + "\n"))
body_fb = excerpt([("u", "질문 " + "가" * 2000), ("b", "본문에\n\n## 원본 기록\n이라는 줄이 있는 답 " + "나" * 2000)] + [("u", f"질문 {i}") for i in range(9)])
m_fb3 = memo_of(body_fb, foot="")
v_fb3 = ss.memo_view(m_fb3, T)
check("본문 속 「## 원본 기록」 줄은 꼬리로 보지 않는다(끝에 있을 때만 꼬리)",
      ss._split_memo_layer(m_fb3)["foot"] == "" and v_fb3.endswith("[유저] 질문 8") and "\n\n## 원본 기록\n이라는 줄이 있는 답" in v_fb3 and "자 중 앞 400자만 표시]\n[유저] 질문 0\n" in v_fb3, v_fb3[-120:])
for head, note in ((ss.STALE_RESET_HEAD, ss.STALE_RESET_OLDER_NOTE), (ss.ENGINE_SWITCH_HEAD, ss.ENGINE_SWITCH_OLDER_NOTE)):
    m_h = ss.compose_lost_session_memo(window(8, 28), m1, 20, 3000, NOW, head=head, intro="안내", older_note=note)
    v_h = ss.memo_view(m_h, T)
    check(f"다른 길이 만든 발췌 메모도 같다 — {head[1:8]}…", NOTE12 in v_h and len(v_h) < len(m_h) * 0.6 and v_h.startswith(head) and note.strip() in v_h
          and layer_ok(pieces(v_h[:v_h.index(OLDER)]), pieces(m_h[:m_h.index(OLDER)]), 8))

# ── 새 발췌가 8건보다 적으면 모자란 몫은 옛 발췌의 끝에서 그대로 둔다
m_few = ss.compose_lost_session_memo(excerpt([("u", "새 질문 하나"), ("b", "새 답 하나"), ("u", "새 질문 둘")]), ai_memo(0, 14), 20, 3000, NOW)
v_few = ss.memo_view(m_few, T)
check("새 발췌 3건 — 옛 발췌 끝 5건은 그대로, 그 앞 9건만 줄인다",
      layer_ok(pieces(v_few[v_few.index(OLDER):-len(FOOT)]), pieces(ai_memo(0, 14)[:-len(FOOT)]), 5)
      and v_few[v_few.index(OLDER):].count("400자만 표시]") + v_few[v_few.index(OLDER):].count("1,500자만 표시]") == 9)
check("새 발췌 3건 — 옛 발췌 제목은 「최근 5건은 …」", "## 최근 대화 20건 (발췌 — 최근 5건은 메시지당 앞 3,000자, 그 앞은 유저 글" in v_few[v_few.index(OLDER):])
check("새 발췌 3건 — 새 발췌 쪽은 그대로(줄인 것이 없다)", v_few[:v_few.index(OLDER)] == m_few[:m_few.index(OLDER)])

# ── 요약 없는 리셋이 거듭돼도 저장분에서 메시지가 사라지지 않는다 (저장할 때 줄이던 판의 결함 — 12-27 리뷰 1)
s1 = ai_memo(0, 20)
s2 = ss.compose_lost_session_memo(window(3, 23), s1, 20, 3000, NOW)
s3 = ss.compose_lost_session_memo(window(6, 26), s2, 20, 3000, NOW)
s4 = ss.compose_lost_session_memo(window(23, 43), s3, 20, 3000, NOW)
check("거듭 — 세 번째 저장분에 0~25 가 다 있다", all(has(s3, i) for i in range(26)))
check("거듭 — 네 번째 저장분에 처음 20건(0~19)과 새 20건(23~42)이 다 있다", all(has(s4, i) for i in list(range(20)) + list(range(23, 43))))
check("거듭 — 저장분의 층 표지는 하나 · 요약 한 번 · 그 전 메모 층은 처음 메모와 글자 하나 다르지 않다",
      s4.count(OLDER) == 1 and s4.count(SUMMARY) == 1 and s4.endswith(s1) and s3.endswith(s1))
for name, st, dup in (("두 번째", s2, 17), ("세 번째", s3, 14), ("네 번째", s4, 0)):
    vv = ss.memo_view(st, T)
    old_v = vv[vv.index(OLDER):]
    old_kept = pieces(old_v[:old_v.index("(여기 있던")] if dup else old_v[:-len(FOOT)])
    check(f"거듭 — {name} 저장분을 붙일 모양으로: 새 발췌 20건 · 옛 발췌는 겹친 {dup}건만 빠진다(조각마다 대조)",
          layer_ok(pieces(vv[:vv.index(OLDER)]), pieces(st[:st.index(OLDER)]), 8) and layer_ok(old_kept, p_orig[:20 - dup], 0)
          and (f"(여기 있던 {dup}건은" in vv) == bool(dup) and len(vv) < len(st) * 0.75, f"{len(old_kept)} · {len(vv)} vs {len(st)}")

# ── 붙이는 길(_build_session_context_prompt): 줄인 모양이 붙고, 틀어지면 저장된 그대로 붙는다
logs = []


class _Log:
    def __getattr__(self, name):
        return lambda *a, **k: logs.append((name, a[0] if a else ""))


ss.logger = _Log()
ss.get_project_dir = lambda project: "/nonexistent"
for k in list(ss.config):
    if k.startswith("session_recent_"):
        ss.config.pop(k)
ss._fetch_session_summary = lambda project: m2
prompt = ss._build_session_context_prompt("branch:1480")
check("붙이기 — 기본 설정이면 줄인 모양이 붙는다", prompt.startswith("# 이전 세션 컨텍스트\n") and prompt.endswith(v2t.strip()), f"{len(prompt)}")
check("붙이기 — 줄였다는 로그 한 줄(전후 글자 수)", any(n == "info" and "[memo] branch:1480 view" in t and f"{len(m2):,} → {len(v2t):,}" in t for n, t in logs), str(logs))
ss.config["session_recent_taper"] = False
prompt_off = ss._build_session_context_prompt("branch:1480")
check("붙이기 — 끄면 겹침만 빠진 모양(메시지는 저장된 크기 그대로)", prompt_off.endswith(v2.strip()))
ss._fetch_session_summary = lambda project: m1
check("붙이기 — 끄면 한 층짜리 메모는 저장된 그대로", ss._build_session_context_prompt("p").endswith(m1.strip()))
ss.config.pop("session_recent_taper")
ss._fetch_session_summary = lambda project: short
logs.clear()
check("붙이기 — 바꿀 것이 없으면 저장된 그대로 · 로그 없음", ss._build_session_context_prompt("p").endswith(short.strip()) and not logs)
edge = ai_memo(0, 9, lambda i: ("b", f"답 {i:03d} " + "바" * 400) if i == 0 else ("u", f"질문 {i:03d} 짧은 글"))
ss._fetch_session_summary = lambda project: edge
logs.clear()
check("붙이기 — 줄인 판이 저장분보다 길면(상한을 몇 자만 넘긴 글) 저장된 그대로 · 로그 없음",
      len(ss.memo_view(edge, T)) > len(edge) and ss._build_session_context_prompt("p").endswith(edge.strip()) and not logs,
      f"{len(ss.memo_view(edge, T))} vs {len(edge)} · {logs}")
_real = ss.memo_view


def _boom(*a, **k):
    raise RuntimeError("boom")


ss.memo_view = _boom
ss._fetch_session_summary = lambda project: m2
logs.clear()
prompt_err = ss._build_session_context_prompt("branch:1480")
ss.memo_view = _real
check("붙이기 — 줄이다 오류가 나면 저장된 그대로 붙이고 경고를 남긴다", prompt_err.endswith(m2.strip()) and any(n == "warning" for n, _ in logs))
ss._fetch_session_summary = lambda project: ""
check("붙이기 — 메모가 없으면 빈 글(예전과 같다)", ss._build_session_context_prompt("p") == "")

print(f"\n{'OK — 실패 0' if not fails else f'실패 {fails}'}")
sys.exit(1 if fails else 0)
