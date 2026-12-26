#!/usr/bin/env python3
"""조상 브랜치 프롬프트 상속 — 상한에서 빠질 때 로그를 남긴다 (2026-12-04, evolution 이관 「조상 브랜치 프롬프트가 8,000자 상한에서 소리 없이 통째로 빠진다」).
 - 상속 블록은 고치기 전과 글자 하나까지 같다(동작은 그대로, 로그만 더했다)
 - 빠질 때 탈락 정보(빠진 조상 · 남은 예산 · 필요한 길이)가 나온다
 - 같은 브랜치의 같은 탈락은 한 번만 로그에 남고, 풀렸다가 다시 끊기면 다시 남는다
실행: python3 scripts/test_branch_inherit_drop.py
"""
import logging
import sys
from pathlib import Path

import queue  # noqa: F401,E402  (scripts/daemon/queue.py 가림 방지)
import logging.handlers  # noqa: F401,E402
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "daemon"))

from daemon import branches as br  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS" if ok else "FAIL"), name, detail if not ok else "")
    fails += 0 if ok else 1


def old_inherited_parts(ancestors):
    """2026-12-04 이전의 코드 그대로 — 새 함수의 출력이 이것과 같아야 한다."""
    inherited_parts = []
    budget = 8000
    for anc in reversed(ancestors):
        ap = (anc.get("prompt") or "").strip()
        if not ap:
            continue
        if len(ap) > budget:
            inherited_parts.insert(0, f"## (상속) 브랜치 #{anc.get('branch_number')} {anc.get('title','')} 프롬프트\n[…생략 — 조상 프롬프트 합산 상한(8000자) 초과]")
            break
        inherited_parts.insert(0, f"## (상속) 브랜치 #{anc.get('branch_number')} {anc.get('title','')} 프롬프트\n{ap}")
        budget -= len(ap)
    return inherited_parts


def anc(num, n, title=None):
    return {"id": num, "branch_number": num, "title": title or f"b{num}", "prompt": ("가" * n) if n else None}


# 루트 → 부모 순 (fetch_branch_ancestors 가 주는 순서)
CASES = {
    "조상 없음": [],
    "다 들어감": [anc(1, 3000), anc(2, 4000)],
    "딱 상한": [anc(1, 4000), anc(2, 4000)],
    "먼 조상이 빠짐(총괄 7548 · 부모 985)": [anc(10, 500), anc(946, 7548), anc(985, 985)],
    "부모 혼자 넘침": [anc(708, 100), anc(743, 21096)],
    "빈 프롬프트 건너뜀": [anc(1, 9000), anc(2, 0), anc(3, 10)],
    "앞뒤 공백은 길이에서 빠짐": [{"id": 5, "branch_number": 5, "title": "t", "prompt": "  " + "가" * 8000 + "\n\n"}],
}
for name, chain in CASES.items():
    parts, drop = br.inherit_ancestor_prompts(chain)
    check(f"출력 동일 — {name}", parts == old_inherited_parts(chain))

parts, drop = br.inherit_ancestor_prompts(CASES["다 들어감"])
check("다 들어가면 탈락 정보 없음", drop is None)
parts, drop = br.inherit_ancestor_prompts(CASES["딱 상한"])
check("딱 상한이면 탈락 없음", drop is None)
parts, drop = br.inherit_ancestor_prompts(CASES["먼 조상이 빠짐(총괄 7548 · 부모 985)"])
check("먼 조상 탈락 정보", drop == {"dropped": [946, 10], "budget_left": 8000 - 985, "needed": 7548}, str(drop))
parts, drop = br.inherit_ancestor_prompts(CASES["부모 혼자 넘침"])
check("부모 혼자 넘치면 부모부터 전부", drop == {"dropped": [743, 708], "budget_left": 8000, "needed": 21096}, str(drop))
parts, drop = br.inherit_ancestor_prompts(CASES["빈 프롬프트 건너뜀"])
check("빈 조상은 탈락 목록에 없음", drop == {"dropped": [1], "budget_left": 8000 - 10, "needed": 9000}, str(drop))


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


cap = Capture()
br.logger.addHandler(cap)
br._inherit_drop_logged.clear()
d1 = {"dropped": [946, 10], "budget_left": 7015, "needed": 7548}
br._log_inherit_drop(1104, d1)
br._log_inherit_drop(1104, dict(d1))
check("같은 탈락은 한 번만 로그", len(cap.lines) == 1, str(cap.lines))
check("로그 형식", cap.lines[:1] == ["Inherited prompt dropped for branch 1104: ancestors [946, 10] (budget left 7015, needed 7548)"], str(cap.lines))
br._log_inherit_drop(1104, {"dropped": [946, 10], "budget_left": 7000, "needed": 7548})
check("탈락 내용이 바뀌면 다시 로그", len(cap.lines) == 2)
br._log_inherit_drop(1105, d1)
check("다른 브랜치는 따로", len(cap.lines) == 3)
br._log_inherit_drop(1104, None)
br._log_inherit_drop(1104, d1)
check("풀렸다가 다시 끊기면 다시 로그", len(cap.lines) == 4)
br._log_inherit_drop(None, {"엉뚱한": 1})
check("깨진 입력에도 예외 없음", True)
br.logger.removeHandler(cap)

print("\n" + ("전부 통과" if not fails else f"실패 {fails}건"))
sys.exit(1 if fails else 0)
