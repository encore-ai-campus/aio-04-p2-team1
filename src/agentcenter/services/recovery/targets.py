"""복구(rollback) 복원 target 행 처리 — kind='rollback_target' 마커 행의
색인·스펙 생성을 담당한다. commands의 (connector_id,
operation_target_id) UNIQUE 때문에 apply command가 있는 원 target에는
두 번째 command를 만들 수 없어, execute는 복원 전용 operation_targets
행(같은 operation 소속)을 대상별로 새로 만들고 그 행에 command를
발행한다 — 원래 target 행의 apply 결과·before/after_ref는 불변 보존되고,
복원 결과는 복원 target 행의 result/before_ref/after_ref에 기록된다
(07 §6 operation_targets '부분 결과·복원 증거').

외부에서 보이는 이름은 패키지 __init__이 그대로 재수출한다."""

from __future__ import annotations

import json
from typing import Any


def _restore_targets_by_source(
    targets: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """operation_targets 목록에서 복원 target 행을 source_target_id
    기준으로 색인한다 — result JSON이 str/파싱 실패여도 안전하게
    건너뛴다(복원 행이 아니면 키가 없다)."""
    by_source: dict[str, dict[str, Any]] = {}
    for t in targets:
        res = t.get("result")
        if isinstance(res, str):
            try:
                res = json.loads(res)
            except (TypeError, ValueError):
                res = {}
        if isinstance(res, dict) and res.get("kind") == "rollback_target":
            by_source[str(res.get("source_target_id") or "")] = t
    return by_source


def _restore_target_specs(
    plan: dict[str, Any],
    entries: list[dict[str, Any]],
    original: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """복원 전용 operation_targets 행 스펙 — plans 항목(복원 계획의
    target 엔트리)으로부터 생성한다.

    commands의 (connector_id, operation_target_id) UNIQUE 때문에 apply
    command가 있는 원 target에는 복원 command를 발행할 수 없다 — 복원
    단계는 별도 target 행에 기록하고, 원 행의 apply 결과·before/after_ref는
    불변 보존한다. 생성된 행의 before_ref에는 '복원 전 상태 참조'(원
    target의 after_ref, 없으면 계획의 before_ref)를 넣어 복원 evidence
    사슬을 잇고, result에 source_target_id·rollback_plan_hash를 남겨
    복원 행을 식별한다."""
    specs: list[dict[str, Any]] = []
    for entry in entries:
        src = original.get(str(entry.get("target_id") or "")) or {}
        specs.append(
            {
                "machine_id": str(entry.get("machine_id") or ""),
                "client_id": str(entry.get("client_id") or ""),
                "project_id": str(entry.get("project_id") or ""),
                "scope": str(entry.get("scope") or ""),
                "expected_snapshot_id": str(entry.get("expected_snapshot_id") or ""),
                "expected_configuration_hash": str(entry.get("restore_configuration_hash") or ""),
                "status": "pending",
                # 복원 전 상태 = 원 target의 적용 결과 after_ref(없으면
                # 계획의 before_ref) — restore target의 before_ref다.
                "before_ref": str(src.get("after_ref") or entry.get("before_ref") or ""),
                "result": {
                    "kind": "rollback_target",
                    "source_target_id": str(entry.get("target_id") or ""),
                    "rollback_plan_hash": str(plan.get("rollback_plan_hash") or ""),
                },
                # spec 003 fix-diff R1 — 부분 UNIQUE
                # (operation_id, rollback_source_target_id)가 PG 다중
                # 인스턴스의 동시 execute로 같은 원본 target에 복원
                # target이 중복 생성되는 것을 DB 차원에서 차단한다.
                "rollback_source_target_id": str(entry.get("target_id") or ""),
            }
        )
    return specs
