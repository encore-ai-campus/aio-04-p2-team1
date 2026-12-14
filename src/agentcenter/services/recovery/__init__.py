"""복구(rollback) prepare/execute — spec 003 US2 (FR-011/FR-012/FR-013,
06_API §4.1, 07_DB §6).

계약:
- mode=prepare: 외부 쓰기 0회. 대상별 before_ref·현재 구성 해시를 고정한
  불변 복원 계획을 artifact(artifact_refs + blob 저장소)로 만들고,
  복원 계획의 정규화 JSON SHA-256을 ``rollback_plan_hash``로 계산해
  purpose='rollback' pending 승인에 결합한다(07 §6 — 별도 컬럼 없이
  approvals.plan_hash가 결합면). 원 작업은 rollback_pending으로 전이.
- mode=execute: approval_id·plan_hash·expected_version을 검증한 뒤에만
  복원 command를 발행한다. 복원 command는 apply와 같은
  claim→authorize-write→results 프로토콜을 탄다 — command.action은
  'rollback', payload_hash는 rollback_plan_hash, authorization_ref는
  승인 id. 재조회 증거가 확인될 때까지 operation은 rollback_pending에
  머물고, 전원 검증 시 results 계층이 rolled_back으로 전이한다
  (services.results._finalize_operation).
- 복원 계획 artifact가 만료·삭제·누락되면 restore_impossible으로
  prepare/execute 모두 차단한다 — 존재하지 않는 복원 데이터를 승인만으로
  대신하지 않는다(spec US2 AC-6).
- apply 승인은 purpose 분리로 rollback에 재사용할 수 없다(UT-023).
  사전 승인된 제한 복구는 scope_snapshot.limited_recovery에 명시된
  대상·해시·유효기간이 계획과 일치할 때만 허용한다(FR-012).
- recovery_epoch는 복원 계획에 결합된다 — epoch가 오른 뒤의 옛 계획은
  execute에서 recovery_epoch_mismatch로 거부돼 재prepare를 요구한다
  (IT-023: 과거 세대 승인·명령 재생 차단).

복원 command의 UNIQUE 제약 참고: commands는 (connector_id,
operation_target_id) UNIQUE라 apply command가 있는 대상에는 두 번째
command를 만들 수 없다. 따라서 execute는 복원 전용 operation_targets
행(같은 operation 소속)을 대상별로 새로 만들고 그 행에 command를
발행한다 — 원래 target 행의 apply 결과·before/after_ref는 불변 보존되고,
복원 결과는 복원 target 행의 result/before_ref/after_ref에 기록된다
(07 §6 operation_targets '부분 결과·복원 증거').

구현은 책임별 서브모듈로 분할됐다 — 이 __init__은 분할 전 단일 모듈이
노출하던 모든 이름을 그대로 재수출하는 호환 파사드다:
- common.py — RecoveryError·공유 헬퍼(_canonical/_sha256_hex/_parse_epoch/
  _is_restore_target_row)·로거
- prepare.py — 복원 증거 검증·계획/해시 생성·artifact 고정·prepare_rollback
- verify.py — 계획 artifact 로드·제한 복구 범위·계획↔현재 대상 대조·
  capability 재검증(execute 사전 read-only 검사)
- targets.py — 복원 target 행 색인·스펙 생성
- execute.py — 승인/버전/epoch/connector 재검증 + 원자 커밋·execute_rollback
"""

__all__ = [
    "RecoveryError",
    "_PLAN_MEDIA_TYPE",
    "_PREPARE_STATUSES",
    "_REPORTED_TARGET_STATUSES",
    "_ROLLBACK_COMMAND_ACTION",
    "_artifact_ref_problems",
    "_build_restore_plan",
    "_canonical",
    "_current_configuration_hash",
    "_find_pending_rollback_approval",
    "_is_restore_target_row",
    "_load_rollback_plan",
    "_parse_epoch",
    "_plan_targets_current",
    "_recheck_rollback_capability",
    "_restore_evidence_problems",
    "_restore_target_specs",
    "_restore_targets_by_source",
    "_sha256_hex",
    "_store_plan_artifact",
    "_verify_limited_recovery_scope",
    "execute_rollback",
    "logger",
    "prepare_rollback",
    "transition_operation",
]

from ..operations import transition_operation
from .common import (
    RecoveryError,
    _canonical,
    _is_restore_target_row,
    _parse_epoch,
    _sha256_hex,
    logger,
)
from .execute import _ROLLBACK_COMMAND_ACTION, execute_rollback
from .prepare import (
    _PLAN_MEDIA_TYPE,
    _PREPARE_STATUSES,
    _REPORTED_TARGET_STATUSES,
    _artifact_ref_problems,
    _build_restore_plan,
    _current_configuration_hash,
    _find_pending_rollback_approval,
    _restore_evidence_problems,
    _store_plan_artifact,
    prepare_rollback,
)
from .targets import _restore_target_specs, _restore_targets_by_source
from .verify import (
    _load_rollback_plan,
    _plan_targets_current,
    _recheck_rollback_capability,
    _verify_limited_recovery_scope,
)
