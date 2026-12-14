"""merge_apply 검증 — action='merge_apply'의 merge_proposal 결합 (spec 004 US3).

계약 (06_API §4.1, 07_DB §5~§6, FR-009~FR-011, UT-031, IT-008):
- operations.create_operation이 action='merge_apply'일 때 호출한다.
  merge_proposal_id 필수 — proposal이 ready 상태이고
  candidate_version_id가 요청 asset_version_id와 같아야 한다.
- diff는 문서·설정(document/config)만 허용 — 토큰 공유·서버 코드·
  플러그인 실행 코드 자동 병합은 validation_failed로 거부한다
  (fail-closed: kind 누락·알 수 없는 kind도 거부).
- blocking limitation(license_mismatch·license_missing·
  source_version_missing·candidate_invalid)이 남아 있으면
  proposal_blocked — '검사 불완전' 등 advisory limitation은 proposal에
  표시된 채 merge_apply 자체는 진행할 수 있다(후보 스캔이 operation
  스캔 경로에서 별도로 요구된다).
- 원본 드리프트: source_version_ids 전부를 다시 해석해 하나라도
  사라졌으면 proposal_blocked — '원본 변경 시 재사용 금지'(US2 AC-4).
- 공유 의존성: diff의 remove/disconnect/disable 항목이 가리키는
  asset_version이 operation 대상 머신 밖에 설치돼 있으면
  shared_dependency — 기존 remove/disconnect 판정과 같은 규칙.
- plan 결합: merge_plan_binding이 반환하는 {proposal_id, revision,
  candidate_version_id, candidate_content_hash}를 compute_plan_hash에
  포함한다 — PATCH로 revision이 오르면 dispatch 재계산 해시가 어긋나
  plan_hash_mismatch로 승인 무효화된다(재검토 강제).
"""

from __future__ import annotations

from typing import Any

from ..store.db import Store
from . import conflict_rules as rules
from .conflict_check import resolve_version_with_asset
from .merge_proposals import BLOCKING_LIMITATIONS, _parse_json
from .operations import OperationError

# diff에서 '제거'를 의미하는 action 값 — 공유 의존성 검사의 대상.
_REMOVAL_ACTIONS = frozenset({"remove", "disconnect", "disable", "uninstall"})


def _candidate_diff(store: Store, candidate_version_id: str) -> list[Any]:
    """후보 asset_version.manifest.merge.diff 파싱 — 없으면 빈 리스트."""
    version = store.get_asset_version(candidate_version_id)
    if version is None:
        return []
    manifest = rules.manifest_of(version)
    merge = manifest.get("merge")
    if not isinstance(merge, dict):
        return []
    diff = merge.get("diff")
    return diff if isinstance(diff, list) else []


def _removal_version_ids(diff: list[Any]) -> set[str]:
    """diff에서 제거 대상을 가리키는 asset_version_id 집합.

    제거로 인정하는 항목: action ∈ {remove,disconnect,disable,uninstall}
    이거나 change ∈ {remove,drop,removed,disable}. 대상 id는
    asset_version_id 필드·detail.asset_version_id·target의
    'asset_version:<id>' 접두에서 추출한다. union/merge 문서 diff는
    제거를 의미하지 않으므로 수집하지 않는다."""
    ids: set[str] = set()
    for item in diff:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "").strip().lower()
        change = str(item.get("change") or "").strip().lower()
        is_removal = (action and action in _REMOVAL_ACTIONS) or (
            change in ("remove", "drop", "removed", "disable")
        )
        if not is_removal:
            continue
        detail = item.get("detail")
        found: list[str] = []
        for cand in (
            item.get("asset_version_id"),
            detail.get("asset_version_id") if isinstance(detail, dict) else None,
        ):
            text = str(cand or "").strip()
            if text:
                found.append(text)
        target = str(item.get("target") or "")
        if target.startswith("asset_version:"):
            parts = target.split(":")
            if len(parts) >= 2 and parts[1]:
                found.append(parts[1])
        ids.update(found)
    return ids


def _shared_dependency_survivors(
    store: Store,
    organization_id: str,
    version_ids: set[str],
    covered_machine_ids: set[str],
) -> list[str]:
    """제거 대상 버전이 covered 밖 머신에 설치된 잔존 머신 목록.

    services.inventory.current_inventory_items의 머신별 최신 스냅샷
    규칙을 재사용한다(operations.shared_dependency_survivors와 동일)."""
    if not version_ids:
        return []
    from .inventory import current_inventory_items

    survivors: list[str] = []
    wanted = set(version_ids)
    for item in current_inventory_items(store, organization_id):
        if str(item.get("asset_version_id") or "") not in wanted:
            continue
        machine_id = str(item.get("machine_id") or "")
        if machine_id and machine_id not in covered_machine_ids:
            survivors.append(machine_id)
    return sorted(set(survivors))


def validate_merge_apply(
    store: Store,
    *,
    organization_id: str,
    merge_proposal_id: str,
    asset_version_id: str,
    expected_snapshot_id: str,
    covered_machine_ids: set[str],
) -> dict[str, Any]:
    """merge_apply 생성 전 proposal 검증 — 반환: proposal 행.

    실패는 OperationError — 라우터의 _op_error가 reason→HTTP로 매핑한다.
    proposal_not_ready/proposal_blocked는 409."""
    proposal = store.get_merge_proposal(str(merge_proposal_id or ""))
    if proposal is None or str(proposal.get("organization_id") or "") != organization_id:
        raise OperationError("not_found", "merge proposal not found")

    status = str(proposal.get("status") or "")
    if status != "ready":
        raise OperationError(
            "proposal_not_ready",
            f"merge proposal is not ready (status={status})",
        )
    candidate_id = str(proposal.get("candidate_version_id") or "")
    if not candidate_id or candidate_id != str(asset_version_id or ""):
        raise OperationError(
            "validation_failed",
            "asset_version_id must be the merge proposal candidate",
        )
    proposal_snapshot = str(proposal.get("snapshot_id") or "")
    if proposal_snapshot and proposal_snapshot != str(expected_snapshot_id or ""):
        raise OperationError(
            "validation_failed",
            "expected_snapshot_id must match the merge proposal snapshot",
        )

    limitations = _parse_json(proposal.get("limitations"), [])
    if isinstance(limitations, list):
        blocking = sorted(set(limitations) & set(BLOCKING_LIMITATIONS))
        if blocking:
            raise OperationError(
                "proposal_blocked",
                f"merge proposal has blocking limitations: {', '.join(blocking)}",
            )

    # diff kind 게이트 — 문서·설정만 허용(FR-009, fail-closed).
    diff = _candidate_diff(store, candidate_id)
    violations = rules.validate_diff_kinds(diff)
    if violations:
        raise OperationError(
            "validation_failed",
            "merge_apply supports document/config diffs only "
            f"(violations: {', '.join(violations[:5])})",
        )

    # 원본 드리프트 — source_version_ids 전부 재해석.
    source_ids = _parse_json(proposal.get("source_version_ids"), [])
    if isinstance(source_ids, list):
        for vid in source_ids:
            try:
                resolve_version_with_asset(store, organization_id, str(vid))
            except Exception:
                raise OperationError(
                    "proposal_blocked",
                    f"merge proposal source drifted: {vid} no longer resolvable",
                ) from None

    # 공유 의존성 — 제거 대상이 covered 밖에 남아 있으면 차단.
    removals = _removal_version_ids(diff)
    survivors = _shared_dependency_survivors(store, organization_id, removals, covered_machine_ids)
    if survivors:
        raise OperationError(
            "shared_dependency",
            "merge diff removes asset versions still installed outside "
            f"operation targets: {', '.join(survivors[:10])}",
        )

    return proposal


def merge_plan_binding(store: Store, proposal: dict[str, Any]) -> dict[str, Any]:
    """plan_hash 결합 필드 — proposal의 현재 revision·후보 해시에 묶는다.

    PATCH가 revision을 올리면 이 값이 바뀌어 dispatch 재계산 해시와
    어긋난다 — 승인된 계획이 옛 후보에 재사용되지 않는다(UT-031).
    candidate_version_id가 비어 있으면(Draft/빌드 중) 결합 필드를
    비워 호출부가 상태 검증으로 먼저 걸러지게 한다."""
    candidate_id = str(proposal.get("candidate_version_id") or "")
    candidate_hash = ""
    if candidate_id:
        version = store.get_asset_version(candidate_id)
        candidate_hash = str((version or {}).get("content_hash") or "")
    return {
        "merge_proposal_id": str(proposal.get("id") or ""),
        "merge_revision": int(proposal.get("revision") or 0),
        "merge_candidate_version_id": candidate_id,
        "merge_candidate_content_hash": candidate_hash,
    }
