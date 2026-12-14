"""operations 대상·공유 의존성 헬퍼 — recovery·results·writegrants 공용.

operation_targets 행 분류(복원 target 마커)와 '같이 처리되는 머신'
집합·공유 의존성 잔존 판정은 apply/write/results/recovery 경로가 공유하는
규칙이다(FR-016, IT-020)."""

from __future__ import annotations

import json
from typing import Any

from ...store.db import Store


def is_restore_target_row(target: dict[str, Any]) -> bool:
    """복원 단계에서 execute가 만든 operation_targets 행 판별 — result
    JSON의 kind='rollback_target' 마커. 원 apply target과 구분해 계획
    대조·결과 분류가 복원 행만 보게 한다(recovery·results 공용)."""
    res = target.get("result")
    if isinstance(res, str):
        try:
            res = json.loads(res)
        except (TypeError, ValueError):
            return False
    return isinstance(res, dict) and res.get("kind") == "rollback_target"


def operation_covered_machine_ids(
    store: Store, organization_id: str, operation_id: str
) -> set[str]:
    """operation의 모든 target 머신 — 공유 의존성 판정에서 '이번에 함께
    처리되는 머신'을 제외하기 위한 집합. 복원 target 행은 원 apply
    대상의 머신과 같으므로 포함해도 무해하지만, 판정 일관성을 위해
    apply target만 센다."""
    covered: set[str] = set()
    for t in store.list_operation_targets(organization_id, operation_id=operation_id, limit=500):
        if is_restore_target_row(t):
            continue
        mid = str(t.get("machine_id") or "")
        if mid:
            covered.add(mid)
    return covered


def shared_dependency_survivors(
    store: Store,
    organization_id: str,
    operation: dict[str, Any],
    covered_machine_ids: set[str],
) -> list[str]:
    """remove/disconnect 대상 자산의 공유 의존성 잔존 머신 목록.

    operation의 asset_version_id가 같은 operation 대상 머신 집합 밖의
    머신 최신 설치 목록에 남아 있으면 그 머신 id를 반환한다 — 비어
    있지 않으면 '잔존 공유 의존성 있는 삭제'로 쓰기·grant·결과 반영
    경로가 공유 의존성 검사를 공유한다(FR-016, IT-020).
    '현재 설치' 해석은 services.inventory.current_inventory_items의
    머신별 최신 스냅샷 규칙을 재사용한다."""
    asset_version_id = str(operation.get("asset_version_id") or "")
    if not asset_version_id:
        return []
    from ..inventory import current_inventory_items

    survivors: list[str] = []
    for item in current_inventory_items(store, organization_id):
        if str(item.get("asset_version_id") or "") != asset_version_id:
            continue
        machine_id = str(item.get("machine_id") or "")
        if machine_id and machine_id not in covered_machine_ids:
            survivors.append(machine_id)
    return survivors
