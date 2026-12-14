"""merge-proposals 서비스 — 파생 통합 후보 원장 (spec 004 US2, FR-005~FR-008).

계약 (06_API §4, 07_DB §5, UT-031):
- create_merge_proposal: source_version_ids(조직 스코프 자산 버전,
  공개 카탈로그 포함)를 검증하고 draft proposal + kind='merge_proposal'
  job을 한 tx로 만든다. 원본 asset_versions는 절대 수정하지 않는다 —
  후보는 별도 asset_version 파생 행이다.
- run_merge_proposal(job 본체): 원본을 재해석(드리프트 — 생성 후 원본이
  사라지면 blocked)하고, 문서·설정 diff만 담은 후보 manifest를 만들어
  불변 asset_version으로 기록한다. 라이선스 불일치·라이선스/제한 문구
  누락은 limitations에 남기고 blocked로 내린다 — '검사 불완전'은
  source_scan_incomplete로 표시한다(적용 차단 여부는 merge_apply가
  blocking limitation 집합으로 판정).
- patch_merge_proposal: expected_version CAS + revision+1 — 후보·diff·
  rationale·options가 바뀌면 새 job이 후보를 재생성하고, proposal에
  연결된 planned/scanning/awaiting_approval operation은 blocked로
  내려 승인을 무효화한다(기존 후보·검사·승인 재사용 금지, UT-031).
  적용 단계(applying 이후) operation은 건드리지 않는다 — dispatch의
  plan_hash 재계산이 revision 변경을 plan_hash_mismatch로 잡는다.
- 후보 내용에는 토큰 공유·서버/플러그인 코드 자동 병합을 담을 수 없다
  — PATCH 페이로드의 금지 키는 422, diff kind는 merge_apply에서
  document/config 외 거부(FR-009).
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from ..store.db import Store
from ..workers.jobs import is_final_attempt, register_handler
from . import conflict_rules as rules
from .conflict_check import resolve_version_with_asset

logger = logging.getLogger("agentcenter.services.merge_proposals")

JOB_KIND = "merge_proposal"
PROPOSAL_RULE_VERSION = "merge-proposal/1.0"

_MAX_SOURCE_VERSIONS = 50

# 적용을 막는 limitation 코드 — merge_apply.validate_merge_apply가
# 이 집합이 limitations에 있으면 proposal_blocked로 거부한다.
BLOCKING_LIMITATIONS = frozenset(
    {
        rules.LIMIT_SOURCE_MISSING,
        rules.LIMIT_LICENSE_MISMATCH,
        rules.LIMIT_LICENSE_MISSING,
        "candidate_invalid",
    }
)

# 재검토 사유로만 표시하는 limitation — proposal은 ready로 두되
# merge_apply·사람 검토가 limitations를 본다(차단 또는 재검토 사유 표시,
# spec US2 AC-3의 '또는' 분기를 선택).
ADVISORY_LIMITATIONS = frozenset(
    {
        rules.LIMIT_RESTRICTION_MISSING,
        rules.LIMIT_SOURCE_SCAN_INCOMPLETE,
    }
)


class MergeProposalError(Exception):
    """merge-proposals 도메인 실패 — reason이 오류 분류 기준.

    reason: validation_failed | not_found | invalid_state |
    version_conflict"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MergeProposalError("validation_failed", f"{field} is required")
    return value.strip()


def _parse_json(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _source_ids(raw: Any) -> list[str]:
    """source_version_ids 입력 정규화 — 비어 있지 않은 문자열 목록,
    순서 유지 중복 제거, 상한 _MAX_SOURCE_VERSIONS."""
    if not isinstance(raw, list) or not raw:
        raise MergeProposalError("validation_failed", "source_version_ids must be a non-empty list")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item or "").strip()
        if not text:
            raise MergeProposalError(
                "validation_failed", "source_version_ids must be non-empty strings"
            )
        if text in seen:
            continue
        seen.add(text)
        out.append(text)
    if not out:
        raise MergeProposalError("validation_failed", "source_version_ids must be a non-empty list")
    if len(out) > _MAX_SOURCE_VERSIONS:
        raise MergeProposalError(
            "validation_failed",
            f"source_version_ids exceeds {_MAX_SOURCE_VERSIONS}",
        )
    return out


def get_proposal_or_error(store: Store, organization_id: str, proposal_id: str) -> dict[str, Any]:
    """조직 스코프 후보 조회 — 없거나 다른 조직이면 not_found."""
    proposal = store.get_merge_proposal(proposal_id)
    if proposal is None or str(proposal.get("organization_id") or "") != organization_id:
        raise MergeProposalError("not_found", "merge proposal not found")
    return proposal


def create_merge_proposal(
    store: Store,
    *,
    organization_id: str,
    source_version_ids: Any,
    snapshot_id: str = "",
    rationale: str = "",
    created_by: str = "",
) -> dict[str, Any]:
    """POST /merge-proposals 본체 — 원본 검증 + draft proposal + job 접수.

    반환: {"proposal": merge_proposals 행, "job": jobs 행}."""
    ids = _source_ids(source_version_ids)
    # 원본 조회 권한 — 생성 시점에 전부 해석 가능해야 한다(실패는
    # not_found로 존재를 숨긴다). 해석 결과는 저장하지 않고 job이 재해석.
    for vid in ids:
        resolve_version_with_asset(store, organization_id, vid)
    snap_id = ""
    if snapshot_id and str(snapshot_id).strip():
        snap = store.get_inventory_snapshot(str(snapshot_id).strip())
        if snap is None or str(snap.get("organization_id") or "") != organization_id:
            raise MergeProposalError("not_found", "inventory snapshot not found")
        snap_id = str(snap.get("id") or "")

    with store.tx():
        proposal = store.create_merge_proposal(
            organization_id=organization_id,
            source_version_ids=ids,
            snapshot_id=snap_id,
            revision=1,
            rationale=str(rationale or "")[:2000],
            status="draft",
            created_by=created_by,
        )
        job = store.create_job(
            JOB_KIND,
            organization_id=organization_id,
            resource_id=str(proposal.get("id") or ""),
        )
        proposal = (
            store.update_merge_proposal(
                str(proposal.get("id") or ""),
                expected_version=1,
                job_id=str(job.get("id") or ""),
            )
            or proposal
        )
    return {"proposal": proposal, "job": job}


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _item_label(item: Any) -> str:
    """diff·후보 필드의 항목 → 비교용 문자열 — str은 strip, dict는
    name/command/id 우선 추출(merge 필드 합집합 규칙과 동일 정규화).

    양쪽(원본 manifest 항목·후보 manifest 항목)을 같은 추출기로
    정규화해야 dict/문자열 혼합 입력에서 added+dropped 중복 노이즈가
    생기지 않는다."""
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        name = item.get("name") or item.get("command") or item.get("id") or ""
        return str(name).strip()
    return str(item or "").strip()


def _labels(value: Any) -> set[str]:
    """list 필드 → 정규화 문자열 집합(_item_label 합집합, '' 제외)."""
    out: set[str] = set()
    if isinstance(value, list):
        for item in value:
            label = _item_label(item)
            if label:
                out.add(label)
    return out


def _merged_field_union(sources: list[dict[str, Any]], manifest_key: str) -> list[str]:
    """원본 manifest의 list 필드 합집합 — 순서 결정적(정렬)."""
    out: set[str] = set()
    for src in sources:
        value = (src.get("manifest") or {}).get(manifest_key)
        out.update(_labels(value))
    return sorted(out)


def _source_field_set(src: dict[str, Any], field: str) -> set[str]:
    """원본 1건의 비교 필드 → 정규화 문자열 집합 — 후보 manifest의
    같은 필드를 만든 추출기와 반드시 동일해야 added/dropped가 대칭이다.

    - permissions: asset_versions.permissions 컬럼(_labels)
    - dependencies: rules.dependency_refs(컬럼+manifest.depends_on)
    - commands/triggers/constraints: manifest list(_labels)
    """
    version = src.get("version") or {}
    if field == "dependencies":
        return set(rules.dependency_refs(version))
    if field == "permissions":
        return _labels(rules.list_field(version, "permissions"))
    return _labels((src.get("manifest") or {}).get(field))


def _compute_diff(
    sources: list[dict[str, Any]], candidate_manifest: dict[str, Any]
) -> list[dict[str, Any]]:
    """후보 vs 각 원본의 문서·설정 diff — kind는 document/config만.

    diff 항목은 {kind, target, field, change, detail} 형태로 결정적이다.
    '합쳐진' 필드와 '빠진' 필드를 구분해 기록한다 — 토큰·코드 diff는
    이 경로로 생성되지 않는다(후보 manifest 자체가 문서·설정만 담는다).
    """
    diff: list[dict[str, Any]] = []
    cand_name = str(candidate_manifest.get("name") or "")
    cand_license = str(candidate_manifest.get("license") or "")
    cand_summary = str(candidate_manifest.get("summary") or "")
    for src in sources:
        sid = str(src.get("version_id") or "")
        sasset = src.get("asset") or {}
        smanifest = src.get("manifest") or {}
        target = f"asset_version:{sid}:{sasset.get('name') or ''}"
        # document diff — 이름·요약·라이선스 표기.
        for field, cand_val, src_val in (
            ("name", cand_name, str(sasset.get("name") or "")),
            ("license", cand_license, str(sasset.get("license") or "")),
            ("summary", cand_summary, str(smanifest.get("summary") or "")),
        ):
            if cand_val != src_val:
                diff.append(
                    {
                        "kind": "document",
                        "target": target,
                        "field": field,
                        "change": "merged",
                        "detail": {"from": src_val, "to": cand_val},
                    }
                )
        # config diff — permissions/dependencies/commands/triggers/
        # constraints 합집합 결과. 원본·후보 모두 _labels/_source_field_set
        # 과 같은 추출기로 정규화해 dict/문자열 혼합에서도 대칭 비교한다.
        for field in ("permissions", "dependencies", "commands", "triggers", "constraints"):
            src_set = _source_field_set(src, field)
            cand_set = _labels(candidate_manifest.get(field))
            added = sorted(cand_set - src_set)
            dropped = sorted(src_set - cand_set)
            if added or dropped:
                diff.append(
                    {
                        "kind": "config",
                        "target": target,
                        "field": field,
                        "change": "union",
                        "detail": {"added": added, "dropped": dropped},
                    }
                )
    return diff


def _latest_scan_state(store: Store, organization_id: str, version_id: str) -> str:
    """원본 버전의 최신 스캔 상태 — completed+complete만 '검사 완료'.

    스캔 행이 없거나 완료·완전성이 불명이면 'incomplete' — 검사를
    통과한 것처럼 위장하지 않는다."""
    rows = store.list_scan_reports(organization_id, asset_version_id=version_id, limit=1)
    if not rows:
        return "incomplete"
    row = rows[0]
    if (
        str(row.get("status") or "") == "completed"
        and str(row.get("completeness") or "") == "complete"
    ):
        return "complete"
    return "incomplete"


def _build_candidate(
    store: Store,
    proposal: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[str], dict[str, Any] | None]:
    """후보 spec 조립 — (candidate_version 행|None, limitations, manifest).

    반환 manifest는 asset_version.manifest에 들어갈 dict — merge 섹션에
    proposal 결합 정보·diff·options를 담는다. 실패 시 (None, limitations,
    manifest|None) — 호출부가 blocked로 내린다."""
    organization_id = str(proposal.get("organization_id") or "")
    source_ids = _parse_json(proposal.get("source_version_ids"), [])
    if not isinstance(source_ids, list) or not source_ids:
        return None, ["candidate_invalid"], None

    limitations: list[str] = []
    sources: list[dict[str, Any]] = []
    missing = False
    for vid in source_ids:
        try:
            version, asset = resolve_version_with_asset(store, organization_id, str(vid))
        except Exception:
            missing = True
            continue
        sources.append(
            {
                "version_id": str(version.get("id") or ""),
                "version": version,
                "asset": asset,
                "manifest": rules.manifest_of(version),
            }
        )
    if missing or len(sources) != len(source_ids):
        limitations.append(rules.LIMIT_SOURCE_MISSING)

    # 라이선스 게이트 — 비어 있는 라이선스·서로 다른 라이선스는 차단.
    licenses = {str((s["asset"] or {}).get("license") or "").strip() for s in sources}
    non_empty_licenses = {lic for lic in licenses if lic}
    if any(not lic for lic in licenses):
        limitations.append(rules.LIMIT_LICENSE_MISSING)
    if len(non_empty_licenses) > 1:
        limitations.append(rules.LIMIT_LICENSE_MISMATCH)

    # 제한 문구 — 원본 manifest 어디에도 restrictions/notice 계열이
    # 없으면 재검토 사유로 표시(차단 아님).
    has_restriction_text = any(
        rules.manifest_of(s["version"]).get(key)
        for s in sources
        for key in ("restrictions", "license_note", "notice", "attribution", "license_terms")
    )
    if not has_restriction_text:
        limitations.append(rules.LIMIT_RESTRICTION_MISSING)

    # 검사 완전성 — 원본 최신 스캔이 completed+complete가 아니면 표시.
    if any(
        _latest_scan_state(store, organization_id, str(s["version_id"])) != "complete"
        for s in sources
    ):
        limitations.append(rules.LIMIT_SOURCE_SCAN_INCOMPLETE)

    if missing or not sources:
        return None, limitations, None

    # ---- 후보 manifest 조립 — 문서·설정 필드만 ----
    options = _parse_json(proposal.get("options"), {})
    raw_overrides = options.get("candidate_overrides") if isinstance(options, dict) else None
    overrides = raw_overrides if isinstance(raw_overrides, dict) else {}
    asset_types = {str((s["asset"] or {}).get("asset_type") or "").strip() for s in sources} - {""}
    common_license = next(iter(non_empty_licenses)) if len(non_empty_licenses) == 1 else ""
    name = str(overrides.get("name") or "").strip() or (
        next(iter(asset_types))
        and f"merged:{sorted(asset_types)[0]}"
        or f"merged:{str(proposal.get('id') or '')[:8]}"
    )
    # PATCH candidate overrides — 허용 키 전부를 후보 manifest에 반영한다.
    # 저장만 되고 반영되지 않는 필드는 승인자가 보는 후보와 hash가 어긋나는
    # 문제가 된다. 타입 검증은 patch_merge_proposal이 422로 먼저 걸러준다.
    override_license = str(overrides.get("license") or "").strip()
    override_asset_type = str(overrides.get("asset_type") or "").strip()
    # list 키가 명시되면(빈 리스트 포함) 합집합 대신 그 목록이 후보 값 —
    # PATCH의 축소·교체 의도를 그대로 반영한다. 비list는 PATCH 검증이
    # 걸러야 하지만 방어적으로 합집합 폴백한다.
    triggers_is_override = isinstance(overrides.get("triggers"), list)
    constraints_is_override = isinstance(overrides.get("constraints"), list)
    merged_permissions: set[str] = set()
    for s in sources:
        merged_permissions.update(_labels(rules.list_field(s["version"], "permissions")))
    candidate_manifest: dict[str, Any] = {
        "name": name,
        "asset_type": (
            override_asset_type
            or (sorted(asset_types)[0] if len(asset_types) == 1 else "skill")
        ),
        "license": override_license or common_license or "see sources",
        "summary": str(
            overrides.get("summary")
            or proposal.get("rationale")
            or f"merged candidate from {len(sources)} sources"
        )[:2000],
        # overrides가 list로 주어지면 합집합 대신 그 목록이 후보 값이다 —
        # PATCH로 명시한 축소·교체 의도를 그대로 반영한다.
        "triggers": (
            sorted(_labels(overrides.get("triggers")))
            if triggers_is_override
            else _merged_field_union(sources, "triggers")
        ),
        "constraints": (
            sorted(_labels(overrides.get("constraints")))
            if constraints_is_override
            else _merged_field_union(sources, "constraints")
        ),
        "commands": _merged_field_union(sources, "commands"),
        "permissions": sorted(merged_permissions),
        "dependencies": sorted(
            {str(d).strip() for s in sources for d in rules.dependency_refs(s["version"])}
        ),
        "merge": {
            "proposal_id": str(proposal.get("id") or ""),
            "revision": int(proposal.get("revision") or 1),
            "rule_version": PROPOSAL_RULE_VERSION,
            "sources": [
                {
                    "asset_version_id": s["version_id"],
                    "asset_id": str((s["asset"] or {}).get("id") or ""),
                    "name": str((s["asset"] or {}).get("name") or ""),
                    "content_hash": str(s["version"].get("content_hash") or ""),
                    "license": str((s["asset"] or {}).get("license") or ""),
                }
                for s in sources
            ],
            "options": options if isinstance(options, dict) else {},
        },
    }
    diff = _compute_diff(sources, candidate_manifest)
    candidate_manifest["merge"]["diff"] = diff
    candidate_manifest["merge"]["applies"] = ["document", "config"]

    # content_hash — 후보 내용의 결정적 해시(동일 입력→동일 hash).
    descriptor = {
        "sources": sorted(
            (s["version_id"], str(s["version"].get("content_hash") or "")) for s in sources
        ),
        "manifest": candidate_manifest,
        "revision": int(proposal.get("revision") or 1),
    }
    content_hash = _sha256_hex(_canonical(descriptor))

    # 후보 asset — proposal당 1개 (이름에 proposal id를 포함해 충돌 없음).
    # find→create를 하나의 tx로 묶어 같은 프로세스의 동시 PATCH/job이
    # merge-proposal:{id} 자산을 중복 생성하지 못하게 한다(assets는
    # 07 §4상 UNIQUE가 없으므로 애플리케이션 dedup이 유일한 방어선).
    # 멀티 인스턴스 PG에서는 잔여 경합이 남는다 — 별도 UNIQUE 도입은
    # 스키마 변경이 필요해 이번 범위 밖(한계로 기록).
    proposal_id = str(proposal.get("id") or "")
    asset_name = f"merge-proposal:{proposal_id}"
    with store.tx(immediate=True):
        cand_asset = store.find_asset(
            organization_id, source_id="agentcenter-merge", name=asset_name
        )
        if cand_asset is None:
            cand_asset = store.create_asset(
                organization_id=organization_id,
                source_id="agentcenter-merge",
                asset_type=str(candidate_manifest.get("asset_type") or "skill"),
                name=asset_name,
                provider="agentcenter",
                license=str(candidate_manifest.get("license") or ""),
            )
    source_ref = f"merge-proposal:{proposal_id}:r{int(proposal.get('revision') or 1)}"
    cand_version = store.get_asset_version_by_key(
        str(cand_asset.get("id") or ""), source_ref, content_hash
    )
    if cand_version is None:
        cand_version = store.create_asset_version(
            asset_id=str(cand_asset.get("id") or ""),
            source_ref=source_ref,
            content_hash=content_hash,
            manifest=candidate_manifest,
            permissions=candidate_manifest.get("permissions") or [],
            dependencies=candidate_manifest.get("dependencies") or [],
        )
    return cand_version, limitations, candidate_manifest


def run_merge_proposal(
    store: Store, settings: Any, proposal: dict[str, Any], *, job_id: str = ""
) -> dict[str, Any]:
    """merge_proposal job 본체 — 후보 생성 → 품질 게이트 → ready/blocked.

    CAS(expected_version=처리 시작 시 version)로 PATCH와 경합하면 결과를
    버린다 — 새 job이 새 revision을 다시 만든다. 이미 ready/blocked인
    proposal의 재실행은 멱등하게 같은 후보를 가리키게 한다(버전 행은
    (asset_id,source_ref,content_hash) UNIQUE로 중복 생성되지 않는다)."""
    proposal_id = str(proposal.get("id") or "")
    expected_version = int(proposal.get("version") or 0)

    version_row, limitations, _manifest = _build_candidate(store, proposal)
    blocking = [lim for lim in limitations if lim in BLOCKING_LIMITATIONS]
    status = "blocked" if blocking else "ready"

    updated = store.update_merge_proposal(
        proposal_id,
        expected_version=expected_version,
        candidate_version_id=str((version_row or {}).get("id") or ""),
        diff_ref=(f"asset_version:{version_row.get('id')}#merge.diff" if version_row else ""),
        status=status,
        limitations=sorted(set(limitations)),
        job_id=job_id or None,
    )
    if updated is None:
        # PATCH가 먼저 revision을 올렸다 — 이 결과는 폐기하고 최신
        # proposal을 반환한다(새 job이 재생성한다).
        logger.info("merge proposal %s job result discarded (concurrent patch)", proposal_id)
        return store.get_merge_proposal(proposal_id) or proposal
    logger.info(
        "merge proposal built proposal=%s status=%s limitations=%s",
        proposal_id,
        status,
        sorted(set(limitations)),
    )
    return updated


def patch_merge_proposal(
    store: Store,
    *,
    organization_id: str,
    proposal_id: str,
    expected_version: int,
    rationale: str | None = None,
    options: Any = None,
    candidate: Any = None,
    actor_id: str = "",
    request_id: str = "",
) -> dict[str, Any]:
    """PATCH /merge-proposals/{id} 본체 — CAS + revision+1 + 재생성 job.

    - expected_version 불일치 → version_conflict(409).
    - status='applied' → invalid_state(409) — 적용된 후보는 불변,
      변경은 새 proposal로 만든다.
    - options/candidate에 토큰 공유·코드 병합 키가 있으면
      validation_failed(422) — 문서·설정 diff 전용 계약(FR-009).
    - 성공 시 옛 revision에 묶인 planned/scanning/awaiting_approval
      operation을 blocked로 내리고 승인을 무효화한다 — 새 후보·검사·
      승인이 필요하다(UT-031)."""
    proposal = get_proposal_or_error(store, organization_id, proposal_id)
    status = str(proposal.get("status") or "")
    if status not in ("draft", "ready", "blocked"):
        raise MergeProposalError(
            "invalid_state", f"merge proposal in status={status} cannot be patched"
        )
    if int(expected_version) != int(proposal.get("version") or 0):
        raise MergeProposalError("version_conflict", "proposal was modified concurrently")

    forbidden = rules.find_forbidden_payload_keys({"options": options, "candidate": candidate})
    if forbidden:
        raise MergeProposalError(
            "validation_failed",
            f"payload contains forbidden merge fields: {', '.join(forbidden[:5])}",
        )
    if options is not None and not isinstance(options, dict):
        raise MergeProposalError("validation_failed", "options must be an object")
    if candidate is not None and not isinstance(candidate, dict):
        raise MergeProposalError("validation_failed", "candidate must be an object")

    old_options = _parse_json(proposal.get("options"), {})
    new_options = dict(old_options) if isinstance(old_options, dict) else {}
    if isinstance(options, dict):
        new_options.update(options)
    if isinstance(candidate, dict):
        # candidate 지정은 허용 필드만 — 임의 키 주입을 막는다.
        allowed = {"name", "summary", "license", "asset_type", "triggers", "constraints"}
        overrides = {k: v for k, v in candidate.items() if k in allowed}
        # 허용 키의 타입을 여기서 검증한다 — _build_candidate가 무시하는
        # 형태(예: triggers가 dict)를 저장하면 '반영 안 되는 override'가
        # 다시 생긴다. 문자열 필드는 str, 목록 필드는 list만 허용.
        for key in ("name", "summary", "license", "asset_type"):
            if key in overrides and not isinstance(overrides[key], str):
                raise MergeProposalError(
                    "validation_failed", f"candidate.{key} must be a string"
                )
        for key in ("triggers", "constraints"):
            if key in overrides and not isinstance(overrides[key], list):
                raise MergeProposalError(
                    "validation_failed", f"candidate.{key} must be a list"
                )
        new_options["candidate_overrides"] = overrides

    new_rationale = (
        str(rationale)[:2000] if rationale is not None else str(proposal.get("rationale") or "")
    )
    new_revision = int(proposal.get("revision") or 1) + 1

    # 새 job 생성 + proposal CAS 갱신 + 옛 승인 무효화는 하나의 tx —
    # revision만 오르고 job이 없거나 그 반대인 상태를 막는다.
    from . import approvals as approval_svc  # 지연 import — 순환 방지
    from .operations import _PRE_WRITE_STATUSES, try_transition_operation  # 지연 import

    with store.tx():
        job = store.create_job(
            JOB_KIND,
            organization_id=organization_id,
            resource_id=proposal_id,
        )
        updated = store.update_merge_proposal(
            proposal_id,
            expected_version=int(expected_version),
            revision=new_revision,
            candidate_version_id="",
            diff_ref="",
            rationale=new_rationale,
            status="draft",
            limitations=[],
            options=new_options,
            job_id=str(job.get("id") or ""),
        )
        if updated is None:
            raise MergeProposalError("version_conflict", "proposal was modified concurrently")
        # 옛 revision에 묶인 진행 중 operation 차단 + 승인 무효화.
        # 쓰기 전 상태(planned/scanning/awaiting_approval — operations.py의
        # _PRE_WRITE_STATUSES 정본)의 operation만 대상이다 — applying/
        # verifying 등 쓰기 단계 operation의 승인·진행은 건드리지 않는다
        # (그 경로의 plan_hash 재계산이 revision 변경을 별도로 잡는다).
        invalidated_ops: list[str] = []
        for op in store.list_change_operations_by_proposal(organization_id, proposal_id):
            op_status = str(op.get("status") or "")
            if op_status in _PRE_WRITE_STATUSES:
                try_transition_operation(
                    store,
                    op,
                    "blocked",
                    audit_action="operation_blocked",
                    actor_type="user" if actor_id else "system",
                    actor_id=actor_id or "merge-proposal-patch",
                    reason="proposal_revised",
                    details={"merge_proposal_id": proposal_id, "revision": new_revision},
                )
                invalidated_ops.append(str(op.get("id") or ""))
                approval_svc.invalidate_approvals_for_operation(
                    store,
                    organization_id=organization_id,
                    operation_id=str(op.get("id") or ""),
                    actor_id=actor_id or "merge-proposal-patch",
                )
    store.audit(
        organization_id,
        "user" if actor_id else "system",
        actor_id or "merge-proposal-patch",
        "merge_proposal_patched",
        {
            "proposal_id": proposal_id,
            "revision": new_revision,
            "expected_version": int(expected_version),
            "job_id": job.get("id"),
            "blocked_operations": invalidated_ops,
            "request_id": request_id,
        },
        decision="draft",
        request_id=request_id,
    )
    return {"proposal": updated, "job": job}


def handle_job(store: Store, settings: Any, job: dict[str, Any]) -> None:
    """kind='merge_proposal' 핸들러 — resource_id는 merge_proposals.id.

    예상 못한 예외만 던져 dispatcher 재시도에 맡긴다 — 후보 생성 실패는
    run_merge_proposal이 blocked/실패 상태로 수렴한다."""
    proposal_id = str(job.get("resource_id") or "")
    proposal = store.get_merge_proposal(proposal_id)
    if proposal is None:
        raise ValueError(f"merge proposal not found for job {job.get('id')}")
    job_org = str(job.get("organization_id") or "")
    proposal_org = str(proposal.get("organization_id") or "")
    if job_org and proposal_org and job_org != proposal_org:
        raise ValueError(f"merge proposal {proposal_id} org mismatch for job {job.get('id')}")

    try:
        run_merge_proposal(store, settings, proposal, job_id=str(job.get("id") or ""))
    except Exception:
        if is_final_attempt(job):
            try:
                fresh = store.get_merge_proposal(proposal_id)
                if fresh is not None and str(fresh.get("status") or "") == "draft":
                    store.update_merge_proposal(
                        proposal_id,
                        expected_version=int(fresh.get("version") or 0),
                        status="blocked",
                        limitations=["candidate_invalid"],
                        job_id=str(job.get("id") or "") or None,
                    )
            except Exception:
                logger.warning(
                    "merge proposal %s final-failure mark blocked",
                    proposal_id,
                    exc_info=True,
                )
        raise


# 모듈 import 시 자기등록 — workers/jobs.py lazy import로 활성화.
register_handler(JOB_KIND, handle_job)
