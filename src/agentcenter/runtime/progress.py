"""SV06-S1 진행 안내 — 실행 이벤트를 사용자에게 보여 줄 한 줄 문구로 바꾼다.

문구는 서버가 정한 고정 한국어이고 모델이 만들지 않는다(22번 SV06-S1 설계). 이벤트
payload 원문(도구 인자·결과)은 담지 않는다 — 도구 이름으로 문구만 고른다.
DB의 `commentary_text`(수집한 외부 대화의 안내문)와는 별개 개념이다.
"""

from __future__ import annotations

from typing import Any

# 도구 이름 접두 → 문구. 위에서부터 먼저 맞는 항목을 쓴다.
_TOOL_LABELS: tuple[tuple[str, str], ...] = (
    ("conversation_search", "대화를 검색하는 중"),
    ("conversation_read", "대화 원문을 확인하는 중"),
    ("monitor_sessions", "세션 기록을 조회하는 중"),
    ("monitor_session_detail", "세션 상세를 조회하는 중"),
    ("monitor_runs", "실행 기록을 조회하는 중"),
    ("monitor_usage", "사용량을 조회하는 중"),
    ("org_members", "조직 구성원을 조회하는 중"),
    ("skill_list", "Skill 목록을 조회하는 중"),
    ("skill_detail", "Skill 상세를 조회하는 중"),
    ("skill_compare", "설치본과 후보를 비교하는 중"),
    ("skill_install", "설치 정보를 확인하는 중"),
    ("radar_search", "레이더 후보를 찾는 중"),
)
_DEFAULT_TOOL_LABEL = "도구를 실행하는 중"

LABEL_QUEUED = "요청을 접수했습니다"
LABEL_RUNNING = "요청을 처리하는 중"
LABEL_WRITING = "답변을 작성하는 중"
LABEL_APPROVAL = "승인을 기다리는 중"
# 단일 에이전트 그래프 단계(2026-12-11) — runtime.graph_node 이벤트의 node 이름으로 고른다.
LABEL_VERIFYING = "답변을 검토하는 중"
LABEL_REVISING = "답변을 보완하는 중"
LABEL_WRAPUP = "확인한 내용으로 답변을 정리하는 중"


def tool_label(tool: str) -> str:
    name = str(tool or "")
    for prefix, label in _TOOL_LABELS:
        if name.startswith(prefix):
            return label
    return _DEFAULT_TOOL_LABEL


def progress_for_event(event_type: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """이벤트 1건 → `{code, label, step}` 또는 None(보여 줄 것이 없음)."""
    step = payload.get("step") if isinstance(payload.get("step"), int) else None
    if event_type == "runtime.tool_call":
        return {
            "code": "tool_call",
            "label": tool_label(str(payload.get("tool") or "")),
            "step": step,
        }
    if event_type == "runtime.tool_result":
        # 도구가 끝나면 모델이 다음 단계를 쓴다. 같은 단계의 도구가 더 남았으면(last_in_step=False)
        # 조회 문구를 그대로 둔다 — 표시가 없는 실행 경로는 예전처럼 매번 작성 문구.
        if payload.get("last_in_step") is False:
            return None
        return {"code": "writing", "label": LABEL_WRITING, "step": step}
    if event_type == "runtime.graph_node":
        node = str(payload.get("node") or "")
        if node == "verify_start":
            return {"code": "verifying", "label": LABEL_VERIFYING, "step": None}
        if node == "verify" and payload.get("passed") is False:
            # 다음 이벤트가 verify_giveup이 아니면 모델이 피드백을 받아 다시 쓴다.
            return {"code": "revising", "label": LABEL_REVISING, "step": None}
        if node == "budget_wrapup":
            return {"code": "wrapping_up", "label": LABEL_WRAPUP, "step": None}
        return None
    if event_type == "runtime.state_transition":
        target = str(payload.get("to") or "")
        if target == "running":
            return {"code": "running", "label": LABEL_RUNNING, "step": None}
        if target == "waiting_approval":
            return {"code": "waiting_approval", "label": LABEL_APPROVAL, "step": None}
    return None
