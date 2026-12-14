"""변경 계획(operations) 서비스 — planned 생성·스캔 연계 (04 §3·§6, spec US5).

계약 (06_API §4.1, 07_DB §6):
- create_operation(store, *, organization_id, action, asset_version_id,
  expected_snapshot_id, targets, created_by):
  action ∈ {install,remove,enable,disable,disconnect} 외 422.
  expected_snapshot_id 필수 — 조직 스코프의 inventory_snapshots 행이어야
  한다. targets의 machine/client/project/scope를 서버에서 검증한 뒤
  operation_targets를 materialize한다. 각 target의
  expected_configuration_hash는 expected_snapshot의
  configuration_hash를 그대로 결합한다(T051 — 스냅샷이 기대 구성을
  고정하고 계획은 그 해시에 묶인다).
- plan_hash = action·asset_version(content_hash)·expected_snapshot
  (id+configuration_hash)·targets(machine/client/project/scope+
  expected_configuration_hash)·organization·created_by의 정규화 JSON
  SHA-256 — 계획 변경은 새 operation(승인 invalidated 원칙, 07 §6).
  재시도는 parent_operation_id를 가진 새 ID — 기존 행을 덮지 않는다.
- disconnect는 연결 설정 해제로만 계획된다 — 원격 서버 삭제·프로세스
  종료·토큰 폐기를 자동 의미하지 않는다(FR-015). 본 스펙에는 커넥터
  명령 경로가 없으므로 action enum 수용 이상의 의미를 부여하지 않는다.
- request_operation_scan(store, *, organization_id, operation_id):
  planned → scanning CAS 전이 + kind='operation_scan' job 접수(202).
  planned 외 상태에서는 invalid_state — 이미 scanning인 계획의 재스캔은
  중복 job을 만들지 않는다.
- evaluate_operation(store, settings, operation, job_id): scanning 중
  계획의 정책 평가 — 결정적 규칙만 사용(LLM 없음, FR-013).
    1. asset_version의 최신 유효 scan_reports를 재사용하거나
       (content_hash+RULE_SET_VERSION 일치, scan_report_matches — UT-014)
       없으면 scanner.execute_scan으로 새로 검사해 scan_reports에 기록.
    2. is_auto_apply_safe(report) — completed+complete+low만 통과.
       unknown·불완전·failed·timed_out은 절대 안전으로 변환하지 않는다.
    3. capability — action에 대해 support_level='verified_auto'인
       capability_records(조직+전역)가 없으면 deny-by-default로 차단.
       capability 판정의 세부(클라이언트 패밀리·버전 범위·OS 조합)는
       M3 범위 — 여기서는 action 수준 verified_auto 존재만 확인한다
       (spec US5 시나리오 2 "미검증 capability는 거부", constitution II).
  결과 awaiting_approval / blocked — 승인은 M3(approvals 원장 없음).
- 상태 전이는 change_operations.version CAS(update_change_operation_status)
  로만 수행 — 허용 전이 표는 04 §1.1/07 §6.

구현은 책임별 서브모듈로 분할됐다 — 이 __init__은 분할 전 단일 모듈이
노출하던 모든 이름을 그대로 재수출하는 호환 파사드다:
- common.py — OperationError·잠금 경합 판정·조직 스코프 조회·정규화 헬퍼
- state_machine.py — 상태 enum 정본·허용 전이 표·version CAS 전이
- plan.py — action/target 검증·plan_hash·create_operation
- scan_policy.py — 스캔 접수·정책 평가·operation_scan job 핸들러
- targets.py — 복원 target 분류·공유 의존성 헬퍼
- lifecycle.py — 취소 분류·재시도
"""

__all__ = [
    "ACTIONS",
    "JOB_KIND",
    "OPERATION_STATUSES",
    "OPERATION_TRANSITIONS",
    "TARGET_SCOPES",
    "OperationError",
    "_MAX_TARGETS",
    "_PRE_WRITE_STATUSES",
    "_RETRYABLE_STATUSES",
    "_SCAN_REPORT_SCAN_LIMIT",
    "_SCANNABLE_FROM",
    "_SCANNING_TO",
    "_TARGET_REPORTED",
    "_WRITE_PHASE_STATUSES",
    "_InflightCancelResult",
    "_canonical",
    "_cancel_inflight_commands",
    "_capability_verified",
    "_classify_post_write_cancel",
    "_has_write_evidence",
    "_latest_matching_scan_report",
    "_operation_commands",
    "_require_str",
    "_resolve_asset_version",
    "_resolve_snapshot",
    "_resolve_target",
    "_run_asset_scan",
    "_sha256_hex",
    "cancel_operation",
    "compute_plan_hash",
    "create_operation",
    "evaluate_operation",
    "finalize_operation_scan",
    "get_operation_or_error",
    "handle_job",
    "is_lock_contention_error",
    "is_restore_target_row",
    "operation_covered_machine_ids",
    "request_scan",
    "retry_operation",
    "shared_dependency_survivors",
    "transition_operation",
    "try_transition_operation",
]

# 분할 전 모듈 표면 호환 — 비공개 심볼까지 동일하게 re-export
from .common import (
    OperationError,
    _canonical,
    _require_str,
    _sha256_hex,
    get_operation_or_error,
    is_lock_contention_error,
    logger,  # noqa: F401,E402
)
from .lifecycle import (
    _PRE_WRITE_STATUSES,
    _RETRYABLE_STATUSES,
    _TARGET_REPORTED,
    _WRITE_PHASE_STATUSES,
    _cancel_inflight_commands,
    _classify_post_write_cancel,
    _has_write_evidence,
    _InflightCancelResult,
    _operation_commands,
    cancel_operation,
    retry_operation,
)
from .plan import (
    _MAX_TARGETS,
    ACTIONS,
    TARGET_SCOPES,
    _resolve_asset_version,
    _resolve_snapshot,
    _resolve_target,
    compute_plan_hash,
    create_operation,
)
from .scan_policy import (
    _SCAN_REPORT_SCAN_LIMIT,
    _SCANNABLE_FROM,
    _SCANNING_TO,
    JOB_KIND,
    _capability_verified,
    _latest_matching_scan_report,
    _run_asset_scan,
    evaluate_operation,
    finalize_operation_scan,
    handle_job,
    request_scan,
)
from .state_machine import (
    OPERATION_STATUSES,
    OPERATION_TRANSITIONS,
    transition_operation,
    try_transition_operation,
)
from .targets import (
    is_restore_target_row,
    operation_covered_machine_ids,
    shared_dependency_survivors,
)
