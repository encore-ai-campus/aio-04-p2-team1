"""도구별 최소 역할과 런 시작 권한 정책 (SV08-2).

런 시작 허용 여부를 에이전트 이름·도구 목록 하드코딩 대신 이 표로 판단한다.
- 표에 없는 도구는 operator만 쓸 수 있다(deny-by-default).
- viewer는 `VIEWER_AGENT_NAMES`에 든 기본 제공 에이전트이면서 그 에이전트의 모든 도구가
  viewer 허용일 때만, 로그인 세션으로 시작할 수 있다(SV04-V12·D11). 이름 목록은 운영자가
  같은 도구를 붙여 만든 임의 에이전트를 viewer에게 열지 않기 위한 경계다.
- 사용자 신원이 필요한 도구(`*_own`)는 API 키(신원 없음)로 시작한 run에서는 쓸 수 없다.
"""

from __future__ import annotations

from typing import Any

VIEWER = "viewer"
OPERATOR = "operator"

# 도구 name → 쓸 수 있는 최소 역할. 새 도메인 도구는 여기에 한 줄을 추가한다.
TOOL_MIN_ROLE: dict[str, str] = {
    "conversation_read_own": VIEWER,
    "conversation_search_own": VIEWER,
    "conversation_read_admin": OPERATOR,
    "conversation_search_admin": OPERATOR,
    # SV09-M1 관제 조회 — 대화 도구와 같은 방식: _own은 본인 소유 머신만(viewer),
    # _admin은 조직 전체(operator). 어느 쪽도 대화 내용은 내보내지 않는다.
    "monitor_sessions_own": VIEWER,
    "monitor_runs_own": VIEWER,
    "monitor_usage_own": VIEWER,
    "monitor_sessions_admin": OPERATOR,
    "monitor_runs_admin": OPERATOR,
    "monitor_usage_admin": OPERATOR,
    # 2026-12-11 세션 상세 — 범위는 목록 도구와 같다(대화 원문은 내보내지 않음).
    "monitor_session_detail_own": VIEWER,
    "monitor_session_detail_admin": OPERATOR,
    # 2026-12-11 조직 구성원(사용자 아이디) 조회 — 관리자만. 관리자 도구의 owner 인자에 넘긴다.
    "org_members_admin": OPERATOR,
    # 2026-12-13 도구 추가(P1·A6·A2) — 대화 시간순 목록(본인·조직), 조직 현황(관리자).
    "conversation_list_turns_own": VIEWER,
    "conversation_list_turns_admin": OPERATOR,
    "monitor_overview_admin": OPERATOR,
    # 스킬 도구 — 모두 로그인 사용자 본인 기기·본인 요청 범위의 읽기 전용 조회라 viewer.
    # (USER_BOUND_TOOLS 등록만으로는 부족 — 미등록 도구는 OPERATOR 기본값이라
    # viewer가 단일 챗봇을 시작할 수 없는 회귀가 있었다.)
    "skill_list_own": VIEWER,
    "skill_detail_own": VIEWER,
    "radar_search": VIEWER,
    "skill_compare_own": VIEWER,
    "skill_install_target_own": VIEWER,
    "skill_install_status_own": VIEWER,
}

# 로그인한 사용자 본인을 알아야 동작하는 도구 — API 키 컨텍스트에서는 쓸 수 없다.
USER_BOUND_TOOLS = frozenset(
    {
        "conversation_read_own",
        "conversation_search_own",
        "monitor_sessions_own",
        "monitor_runs_own",
        "monitor_usage_own",
        "monitor_session_detail_own",
        "conversation_list_turns_own",
        # 스킬 도구는 모두 로그인 사용자 본인 기기·본인 요청 기준이라 API 키 run에서 쓸 수 없다.
        "skill_list_own",
        "skill_detail_own",
        "radar_search",
        "skill_compare_own",
        "skill_install_target_own",
        "skill_install_status_own",
    }
)

# viewer가 시작할 수 있는 기본 제공 에이전트 이름.
VIEWER_AGENT_NAMES = frozenset(
    {"Conversation Assistant", "Monitoring Assistant", "AgentCenter Assistant"}
)

PERSONAL_TOOLS = frozenset(
    name for name, role in TOOL_MIN_ROLE.items() if role == VIEWER and name in USER_BOUND_TOOLS
)


def agent_tool_names(agent: dict[str, Any]) -> list[str]:
    """에이전트의 도구 allowlist를 이름 목록으로 정규화한다. 해석 불가면 빈 목록."""
    import json

    raw = agent.get("tools")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    return [t for t in raw if isinstance(t, str)]


def min_role_of(tool: str) -> str:
    return TOOL_MIN_ROLE.get(tool, OPERATOR)


def may_start(agent: dict[str, Any], *, role: str, scope_kind: str) -> bool:
    """호출자가 이 에이전트로 run을 시작할 수 있는가.

    role: 'operator' 또는 그 외(viewer 등). scope_kind: 'session'(로그인) | 'api_key'."""
    tools = agent_tool_names(agent)
    user_bound = bool(USER_BOUND_TOOLS & set(tools)) or agent.get("name") in VIEWER_AGENT_NAMES
    if scope_kind != "session" and user_bound:
        return False
    if role == OPERATOR:
        return True
    return (
        scope_kind == "session"
        and agent.get("name") in VIEWER_AGENT_NAMES
        and bool(tools)
        and all(min_role_of(t) == VIEWER for t in tools)
    )
