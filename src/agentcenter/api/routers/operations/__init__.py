"""operations 라우터 — 변경 계획(operations) (06_API §4.1, spec US5).

- POST /api/v1/operations              — {action, asset_version_id,
    expected_snapshot_id, targets[], merge_proposal_id?},
    operator+ + Idempotency-Key → 201 planned + plan_hash + version.
- GET  /api/v1/operations              — viewer+, 조직·대상(machine_id/
    project_id)·상태 필터 + cursor(created_at,id DESC).
- GET  /api/v1/operations/{id}         — viewer+, 조직 스코프. 계획·
    targets·최신 스캔 요약·승인 목록 반환.
- POST /api/v1/operations/{id}/scan    — operator+ + Idempotency-Key,
    planned→scanning CAS + 202 {operation_id, job_id, status:"scanning"}.
    완료 시 operation_scan job이 정책 평가해 awaiting_approval/blocked로
    전이한다.
- POST /api/v1/operations/{id}/approval-requests — operator+ +
    Idempotency-Key, awaiting_approval → purpose·plan_hash 결합 pending
    승인 201(동일 조건 생존 pending은 200 재사용).
- POST /api/v1/operations/{id}/apply  — operator+ + Idempotency-Key,
    expected_version 필수. 승인·capability·snapshot·scope·connector를
    재검사한 뒤 단일 tx로 awaiting_approval→applying CAS + commands +
    outbox를 커밋, 202 {status:"applying", commands:[...]}.
- POST /api/v1/operations/{id}/cancel — operator+ + Idempotency-Key.
    쓰기 전 cancelled·미발행 명령 회수, 쓰기 후에는 증거 기반
    partial/failed/rollback_pending 분류(cancelled 은폐 금지, FR-010).
- POST /api/v1/operations/{id}/rollback — operator+ + Idempotency-Key.
    mode=prepare(외부 쓰기 0, 복원 계획 artifact+rollback_plan_hash+
    purpose=rollback pending 승인, 원 작업 rollback_pending) /
    mode=execute(approval_id·plan_hash·expected_version 검증 후 복원
    command 발행, 202 rollback_pending) — 06 §4.1, FR-011.
- POST /api/v1/operations/{id}/retry — operator+ + Idempotency-Key.
    failed/partial/cancelled/blocked 작업의 재시도 — parent_operation_id를
    가진 새 planned operation(201), 원 작업·승인 기록 불변.

권한: 생성·스캔 operator+, 조회 viewer+ (api_key는 operator 취급 —
deps.py). 다른 조직의 operation·대상·스냅샷은 404로 존재를 숨긴다.

구성: operations.py(계획 CRUD), actions.py(스캔·승인·apply·cancel·
rollback·retry 액션), common.py(직렬화·오류 매핑·본문/가드 헬퍼).
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from . import actions, operations


def register(app: FastAPI, ctx: Any) -> None:
    """기존 단일 모듈과 동일한 등록 순서·경로 계약을 유지한다."""
    operations.register(app, ctx)
    actions.register(app, ctx)

# 분할 전 모듈 표면 호환 — 비공개 헬퍼까지 동일하게 re-export
from .common import (  # noqa: F401,E402
    _approval_error,
    _begin_guard,
    _command_json,
    _dispatch_error,
    _json_obj_field,
    _op_error,
    _operation_json,
    _operation_list_item,
    _parse_body,
    _recovery_error,
    _scan_brief,
    _target_json,
)
