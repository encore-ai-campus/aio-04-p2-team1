"""정적 위험 검사 규칙 세트 — 버전 관리 단위 (04 §6, spec US4).

구현(Phase 6 US4): prompt_injection·code_exec·info_access·network·
supply_chain 5개 카테고리의 결정적 정규식/구조 규칙을
rules/static.py가 제공한다. 각 finding은 파일·구간·근거·심각도·규칙
버전을 반환하고, 교육용 인용(공격 문구의 예시 사용)은 severity를 낮추고
review=True 오탐 검토 정보로 구분한다(UT-012). 규칙 버전은
RULE_SET_VERSION(rules/version.py)과 함께 scan_reports.rule_version에
기록된다 — 버전이 다르면 기존 scan 결과를 재사용하지 않는다(UT-014).

이 패키지는 순수 함수만 제공한다 — 셸·네트워크·모델 호출 0회
(비신뢰 텍스트는 데이터로만 처리, constitution II/IV).
"""

from .static import (
    CATEGORIES,
    SEVERITIES,
    UNINSPECTED_REASONS,
    Finding,
    ScannedText,
    ScanOutcome,
    UninspectedItem,
    completeness_from_uninspected,
    permission_findings,
    risk_from_findings,
    run_static_rules,
)
from .version import RULE_SET_VERSION, SCAN_COMPATIBLE_VERSIONS

__all__ = [
    "CATEGORIES",
    "RULE_SET_VERSION",
    "SCAN_COMPATIBLE_VERSIONS",
    "SEVERITIES",
    "UNINSPECTED_REASONS",
    "Finding",
    "ScanOutcome",
    "ScannedText",
    "UninspectedItem",
    "completeness_from_uninspected",
    "permission_findings",
    "risk_from_findings",
    "run_static_rules",
]
