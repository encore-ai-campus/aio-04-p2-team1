"""conflict-check 서비스 — 스냅샷 설치 자산 대상 중복·상충 분류 (spec 004 US1).

계약 (06_API §4, 07_DB §5, FR-002~FR-004, FR-012, UT-006~UT-009, IT-007):
- create_conflict_check: 조직 스코프 snapshot·asset_version을 검증하고
  conflict_checks(status=queued) + kind='conflict_check' job을 한 tx로
  만든다 — 분석 대상이 생성 시점에 고정된다(rule_version·snapshot_id·
  asset_version_id 불변).
- run_conflict_check(job 본체): 스냅샷의 installed_assets를
  asset_version_id별로 묶어 대상 버전과 쌍별 비교한다.
    - exact_duplicate: source_ref+content_hash 일치(서로 다른 version만).
    - config/policy/dependency: 명령명 교집합·승인 정책 상충·공유
      의존성 — 근거·영향·역참조를 evidence에 남긴다.
    - semantic_similar: similarity.score_profiles 규칙 점수(프로파일
      사전 계산 — assess_similarity(provider=None)과 동일 계약)가 임계
      이상일 때만 advisory로 기록 — 삭제·적용 경로 없음(UT-007).
    - MCP 연결: 같은 정규화 endpoint라도 인증 identity가 다르면
      별개 자산으로 보존 — kind='config'·severity='info'·
      review_status='noted'로만 기록하고 병합 제안을 만들지 않는다
      (UT-008).
  한계는 limitations에 기계 판독 코드로 기록한다 — list_incomplete
  (entries 파싱 실패·미해석 설치), auth_scope_unknown(endpoint 있는데
  인증 참조 공백), stale_snapshot(동일 machine+client의 더 최신
  스냅샷 존재). 무충돌 확정은 절대 하지 않는다(FR-012).
- 결과 conflicts 행은 kind·refs·evidence 불변, review_status만 후속
  검토 경로에서 갱신된다.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..store.db import Store
from ..workers.jobs import is_final_attempt, register_handler
from . import conflict_rules as rules
from . import similarity

logger = logging.getLogger("agentcenter.services.conflict_check")

JOB_KIND = "conflict_check"
CONFLICT_RULE_VERSION = "conflict-rules/1.0"

_MAX_SOURCES_PER_CHECK = 500


class ConflictCheckError(Exception):
    """conflict-check 도메인 실패 — reason이 오류 분류 기준.

    reason: validation_failed | not_found"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConflictCheckError("validation_failed", f"{field} is required")
    return value.strip()


def resolve_version_with_asset(
    store: Store, organization_id: str, asset_version_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """asset_version + 소속 asset 해석 — 조직 자산 또는 공개 카탈로그
    (organization_id='')만 허용, 그 외는 not_found로 존재를 숨긴다
    (operations._resolve_asset_version과 같은 규칙)."""
    version = store.get_asset_version(asset_version_id)
    if version is None:
        raise ConflictCheckError("not_found", "asset version not found")
    asset = store.get_asset(str(version.get("asset_id") or ""))
    asset_org = str((asset or {}).get("organization_id") or "")
    if asset is None or asset_org not in ("", organization_id):
        raise ConflictCheckError("not_found", "asset version not found")
    assert asset is not None
    return version, asset


def create_conflict_check(
    store: Store,
    *,
    organization_id: str,
    snapshot_id: str,
    asset_version_id: str,
    created_by: str = "",
) -> dict[str, Any]:
    """POST /conflict-checks 본체 — 입력 검증 + queued check + job 접수.

    반환: {"check": conflict_checks 행, "job": jobs 행}."""
    snap = store.get_inventory_snapshot(_require_str(snapshot_id, "snapshot_id"))
    if snap is None or str(snap.get("organization_id") or "") != organization_id:
        raise ConflictCheckError("not_found", "inventory snapshot not found")
    resolve_version_with_asset(
        store, organization_id, _require_str(asset_version_id, "asset_version_id")
    )
    # check 행과 job 생성은 하나의 tx — job 없이 queued로 남는 검사나
    # job만 있고 대상이 없는 상태를 막는다(request_scan과 같은 계약).
    with store.tx():
        check = store.create_conflict_check(
            organization_id=organization_id,
            snapshot_id=str(snap.get("id") or ""),
            asset_version_id=str(asset_version_id).strip(),
            rule_version=CONFLICT_RULE_VERSION,
            status="queued",
        )
        job = store.create_job(
            JOB_KIND,
            organization_id=organization_id,
            resource_id=str(check.get("id") or ""),
        )
        check = (
            store.update_conflict_check(str(check.get("id") or ""), job_id=str(job.get("id") or ""))
            or check
        )
    return {"check": check, "job": job}


def get_conflict_check_or_error(
    store: Store, organization_id: str, check_id: str
) -> dict[str, Any]:
    """조직 스코프 검사 조회 — 없거나 다른 조직이면 not_found."""
    check = store.get_conflict_check(check_id)
    if check is None or str(check.get("organization_id") or "") != organization_id:
        raise ConflictCheckError("not_found", "conflict check not found")
    return check


def _snapshot_entries(raw: Any) -> tuple[list[Any], bool]:
    """inventory_snapshots.entries JSON → (entries, 파싱성공 여부).

    파싱 실패·비-list는 list_incomplete 한계의 근거다 — 원본을 버리지
    않고 '알 수 없음'으로만 취급한다."""
    if raw is None:
        return [], True
    if isinstance(raw, list):
        return raw, True
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return [], False
        if isinstance(value, list):
            return value, True
        return [], False
    return [], False


def _entry_version_ref(entry: Any) -> str:
    """스냅샷 entry에서 자산 버전 참조 후보 추출 — asset_version_id 또는
    content_hash 기반 매핑은 inventory 서비스 규칙을 따른다."""
    if not isinstance(entry, dict):
        return ""
    for key in ("asset_version_id", "version_id", "assetVersionId"):
        value = str(entry.get(key) or "").strip()
        if value:
            return value
    return ""


def _installed_version_ids(
    store: Store,
    organization_id: str,
    snapshot_id: str,
    *,
    limitations: set[str],
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """스냅샷 installed_assets를 asset_version_id별로 묶는다.

    반환: ({version_id: [installed rows]}, entries 파싱 실패 수).
    asset_version_id가 비어 있거나 해석 불가한 설치는 list_incomplete
    한계로만 기록하고 비교 대상에서 제외한다 — 미해석 행을 '없음'으로
    위장하지 않는다."""
    installs = store.list_installed_assets(
        organization_id, snapshot_id=snapshot_id, limit=_MAX_SOURCES_PER_CHECK
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in installs:
        vid = str(row.get("asset_version_id") or "")
        if not vid:
            limitations.add(rules.LIMIT_LIST_INCOMPLETE)
            continue
        grouped.setdefault(vid, []).append(row)
    return grouped, len(installs)


def _snapshot_is_stale(store: Store, organization_id: str, snapshot: dict[str, Any]) -> bool:
    """동일 machine_id+client_id의 더 최신 스냅샷 존재 여부 — stale
    판정은 '이 스냅샷 이후 수신된 행' 기준이다(received_at 비교)."""
    machine_id = str(snapshot.get("machine_id") or "")
    client_id = str(snapshot.get("client_id") or "")
    if not machine_id:
        return False
    received = str(snapshot.get("received_at") or "")
    for other in store.list_inventory_snapshots(
        organization_id,
        machine_id=machine_id,
        client_id=client_id,
        limit=10,
    ):
        if str(other.get("id") or "") == str(snapshot.get("id") or ""):
            continue
        other_received = str(other.get("received_at") or "")
        if other_received > received:
            return True
    return False


def _conflict_row(
    *,
    organization_id: str,
    check_id: str,
    kind: str,
    left_ref: str,
    right_ref: str,
    evidence: dict[str, Any],
    severity: str,
    review_status: str = "open",
) -> dict[str, Any]:
    """conflicts 삽입용 행 페이로드 — 실제 기록은 run 말미의
    replace_conflicts_for_check 단일 tx가 담당한다(행별 tx·재시도
    중복을 없앤다)."""
    return {
        "organization_id": organization_id,
        "check_id": check_id,
        "kind": kind,
        "left_ref": left_ref,
        "right_ref": right_ref,
        "evidence": evidence,
        "severity": severity,
        "review_status": review_status,
    }


def _materialize_version(version: dict[str, Any]) -> dict[str, Any]:
    """JSON TEXT 컬럼을 파싱값으로 치환한 버전 뷰.

    rules._loads는 dict/list 입력을 그대로 통과시키므로 규칙 함수 결과는
    원본 TEXT와 동일하다 — 쌍마다 반복되는 json.loads를 버전당 1회로
    줄이는 용도다."""
    view = dict(version)
    view["manifest"] = rules.manifest_of(version)
    view["permissions"] = rules.list_field(version, "permissions")
    view["dependencies"] = rules.list_field(version, "dependencies")
    return view


def _version_facts(version: dict[str, Any], asset: dict[str, Any]) -> dict[str, Any]:
    """버전당 1회 계산하는 비교용 팩트 — 쌍별 규칙 재계산 제거."""
    view = _materialize_version(version)
    return {
        "version": view,
        "asset": asset,
        "commands": rules.command_names(view),
        "policy": rules.approval_policy(view),
        "deps": rules.dependency_refs(view),
        "sim": similarity.similarity_profile(view, asset),
    }


class _ReverseRefIndex:
    """조직 설치 자산의 의존 역참조 인덱스 — 최초 dependency 상충에서
    한 번만 구축한다.

    기존 구현은 dependency 상충 1건마다 list_inventory_items(5000) +
    항목별 get_asset_version(N+1)를 수행했다. 여기서는 스캔 1회 +
    버전별 의존 집합 캐시로 dep→설치 항목 역방향 맵을 만들고, 이후
    조회는 메모리 집합 연산이다. 반환 형태·정렬·50건 상한은 기존
    _reverse_refs와 동일하다."""

    def __init__(self, store: Store, organization_id: str) -> None:
        self._items = store.list_inventory_items(organization_id, limit=5000)
        self._item_deps: list[set[str]] = []
        self._dep_to_idx: dict[str, list[int]] = {}
        version_deps: dict[str, set[str]] = {}
        for idx, item in enumerate(self._items):
            vid = str(item.get("asset_version_id") or "")
            deps = version_deps.get(vid)
            if deps is None:
                version = store.get_asset_version(vid) if vid else None
                deps = (
                    rules.dependency_refs(_materialize_version(version))
                    if version is not None
                    else set()
                )
                version_deps[vid] = deps
            self._item_deps.append(deps)
            for dep in deps:
                self._dep_to_idx.setdefault(dep, []).append(idx)

    def refs(self, deps: list[str]) -> list[dict[str, Any]]:
        """공유 의존성을 선언하는 설치 자산 목록 — item 순서 유지,
        최대 50건(기존 _reverse_refs와 같은 절단 규칙)."""
        wanted = set(deps)
        # dep 맵의 각 리스트는 item 순서로 적재돼 있으므로 합집합을
        # 정렬하면 원본 단일 순회와 같은 항목 순서가 된다.
        candidates = sorted(
            {i for dep in wanted for i in self._dep_to_idx.get(dep, ())}
        )
        refs: list[dict[str, Any]] = []
        for i in candidates:
            item = self._items[i]
            overlap = self._item_deps[i] & wanted
            if not overlap:
                continue
            refs.append(
                {
                    "asset_version_id": str(item.get("asset_version_id") or ""),
                    "machine_id": str(
                        item.get("machine_id") or item.get("snapshot_machine_id") or ""
                    ),
                    "shared_dependencies": sorted(overlap),
                }
            )
            if len(refs) >= 50:
                break
        return refs


def _compare_pair(
    *,
    organization_id: str,
    check_id: str,
    left_ref: str,
    right_ref: str,
    evidence_base: dict[str, Any],
    left: dict[str, Any],
    right: dict[str, Any],
    reverse_refs: Any,
) -> list[dict[str, Any]]:
    """대상 팩트 vs 후보 팩트 1쌍의 상충 분류 — conflicts 행 페이로드 목록.

    left/right는 _version_facts 반환값. reverse_refs는 deps 목록을 받아
    역참조 목록을 돌려주는 callable(_ReverseRefIndex.refs 바인딩) —
    dependency 상충이 있을 때만 인덱스가 구축된다."""
    out: list[dict[str, Any]] = []

    def emit(
        kind: str,
        evidence: dict[str, Any],
        severity: str,
        review_status: str = "open",
    ) -> None:
        out.append(
            _conflict_row(
                organization_id=organization_id,
                check_id=check_id,
                kind=kind,
                left_ref=left_ref,
                right_ref=right_ref,
                evidence=evidence,
                severity=severity,
                review_status=review_status,
            )
        )

    if rules.is_exact_duplicate(left["version"], right["version"]):
        emit(
            "exact_duplicate",
            {
                **evidence_base,
                "source_ref": str(left["version"].get("source_ref") or ""),
                "content_hash": str(left["version"].get("content_hash") or ""),
            },
            "high",
        )
        # 정확 중복이 확인된 쌍은 나머지 규칙으로 중복 기록하지 않는다.
        return out

    # config — 명령명 교집합이 있으면 설정 상충 후보.
    shared_commands = sorted(left["commands"] & right["commands"])
    if shared_commands:
        emit(
            "config",
            {
                **evidence_base,
                "shared_command_names": shared_commands,
                "impact": "shared command surface may conflict on merge",
            },
            "medium",
        )

    # policy — 승인 요구 정책이 서로 다르면 상충.
    left_policy = left["policy"]
    right_policy = right["policy"]
    if left_policy and right_policy and left_policy != right_policy:
        emit(
            "policy",
            {
                **evidence_base,
                "left_approval_policy": left_policy,
                "right_approval_policy": right_policy,
            },
            "high",
        )

    # dependency — 공유 의존성 참조 + 역참조(어느 설치가 그 의존을 쓰는지).
    shared_deps = sorted(left["deps"] & right["deps"])
    if shared_deps:
        emit(
            "dependency",
            {
                **evidence_base,
                "shared_dependencies": shared_deps,
                "reverse_refs": reverse_refs(shared_deps),
            },
            "medium",
        )

    # semantic_similar — 규칙 점수 advisory. 임계 미만이면 기록하지 않는다.
    # 점수 계산은 사전 프로파일 조합 — assess_similarity(provider=None)과
    # 동일한 score/threshold/advisory/reasons 계약을 공유한다.
    sim_score, sim_reasons = similarity.score_profiles(left["sim"], right["sim"])
    sim = similarity.advisory_result(sim_score, sim_reasons)
    if sim.get("advisory"):
        emit(
            "semantic_similar",
            {
                **evidence_base,
                "similarity_score": sim.get("score"),
                "similarity_threshold": sim.get("threshold"),
                "similarity_reasons": sim.get("reasons"),
                "advisory_only": True,
            },
            "low",
            "advisory",
        )
    return out


def _auth_scope_unknown(installs: list[dict[str, Any]], snapshot: dict[str, Any]) -> bool:
    """endpoint가 식별되는데 인증 참조가 비어 있는 설치가 있으면
    auth_scope_unknown 한계 — '인증 범위를 모른다'를 숨기지 않는다."""
    for row in installs:
        identity = rules.connection_identity(row, snapshot)
        if identity.get("endpoint") and not identity.get("auth_binding_ref"):
            return True
    return False


def _ensure_embeddings(
    store: Store,
    settings: Any,
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    """의미 유사도용 임베딩을 버전당 1회 생성·캐시한다.

    llm_embedding_model이 비어 있으면 no-op — 규칙 점수만으로 동작.
    API 실패·미설정 제공자도 조용히 건너뛴다(임베딩은 보조 신호 —
    conflict-check 본연의 분류를 막지 않는다). 캐시는 asset_versions.
    embedding 컬럼에 남아 다음 검사가 재사용한다."""
    from ..llm.embed import embed_texts, embedding_settings

    cfg = embedding_settings(settings)
    if cfg is None:
        return
    base_url, api_key, model = cfg

    pending: list[tuple[str, str]] = []  # (version_id, text)
    for version, asset in pairs:
        vid = str(version.get("id") or "")
        raw = version.get("embedding")
        # 캐시 재사용은 같은 임베딩 모델일 때만 — 모델이 바뀌면 벡터
        # 공간이 달라 코사인 비교가 무의미해진다(모델 미기록 구형도 재생성).
        if not vid or (
            similarity.parse_embedding(raw)
            and similarity.embedding_model_of(raw) == model
        ):
            continue
        text = similarity.embedding_text(version, asset)
        if text:
            pending.append((vid, text[:4000]))  # 임베딩 입력 상한
    if not pending:
        return
    vectors = embed_texts(
        base_url=base_url,
        api_key=api_key,
        model=model,
        texts=[text for _vid, text in pending],
    )
    if not vectors:
        return
    for (vid, _text), vec in zip(pending, vectors, strict=True):
        payload = json.dumps({"model": model, "vector": vec})
        try:
            store.set_asset_version_embedding(vid, payload)
        except Exception:
            logger.debug("embedding persist failed vid=%s", vid, exc_info=True)
        # 인메모리 행도 갱신 — 같은 실행의 score_profiles가 즉시 반영
        for version, _asset in pairs:
            if str(version.get("id") or "") == vid:
                version["embedding"] = payload


def run_conflict_check(
    store: Store, settings: Any, check: dict[str, Any], *, job_id: str = ""
) -> dict[str, Any]:
    """conflict_check job 본체 — 분류 실행 → conflicts 기록 → 완료 전이.

    반환: 갱신된 conflict_checks 행. 도메인 실패(스냅샷 소실 등)는
    status='failed'로 기록하고 반환한다 — dispatcher 재시도 대상인
    '예상 못한 예외'와 구분한다."""
    check_id = str(check.get("id") or "")
    organization_id = str(check.get("organization_id") or "")
    snapshot_id = str(check.get("snapshot_id") or "")
    target_version_id = str(check.get("asset_version_id") or "")

    # 멱등 — 완료된 검사의 job 재시도(디스패처 재큐·중복 발행)는 결과를
    # 다시 만들지 않는다. 검토자가 바꾼 review_status를 지우는 재실행을
    # 막는 것이 목적이며, queued/running/failed 재실행은 아래에서
    # conflicts를 삭제 후 재기록해 부분 결과 중복을 없앤다.
    fresh = store.get_conflict_check(check_id)
    current = fresh or check
    if str(current.get("status") or "") == "completed":
        logger.info("conflict check %s already completed — job retry skipped", check_id)
        return current

    store.update_conflict_check(check_id, status="running", job_id=job_id or None)

    snapshot = store.get_inventory_snapshot(snapshot_id)
    if snapshot is None or str(snapshot.get("organization_id") or "") != organization_id:
        return (
            store.update_conflict_check(
                check_id, status="failed", limitations=[rules.LIMIT_LIST_INCOMPLETE]
            )
            or check
        )

    try:
        target_version, target_asset = resolve_version_with_asset(
            store, organization_id, target_version_id
        )
    except ConflictCheckError:
        return (
            store.update_conflict_check(
                check_id, status="failed", limitations=[rules.LIMIT_SOURCE_MISSING]
            )
            or check
        )

    limitations: set[str] = set()
    entries, entries_ok = _snapshot_entries(snapshot.get("entries"))
    if not entries_ok:
        limitations.add(rules.LIMIT_LIST_INCOMPLETE)
    # entries에만 있고 installed_assets에 투영되지 않은 참조가 있으면
    # 목록 불완전 — entry 수와 설치 수가 어긋날 때만 기록한다.
    entry_version_ids = {ref for ref in (_entry_version_ref(e) for e in entries) if ref}

    grouped, install_count = _installed_version_ids(
        store, organization_id, snapshot_id, limitations=limitations
    )
    if entry_version_ids and entry_version_ids - set(grouped):
        limitations.add(rules.LIMIT_LIST_INCOMPLETE)
    if install_count >= _MAX_SOURCES_PER_CHECK:
        limitations.add(rules.LIMIT_LIST_INCOMPLETE)

    # 후보 버전 해석 — 설치된 version_id 중 대상 제외 전부.
    candidates: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for vid, installs in grouped.items():
        if vid == target_version_id:
            continue
        try:
            version, asset = resolve_version_with_asset(store, organization_id, vid)
        except ConflictCheckError:
            limitations.add(rules.LIMIT_LIST_INCOMPLETE)
            continue
        candidates[vid] = (version, asset)
        # 인증 범위 불명 — 대상·후보 공통 설치 행에서 판정.
        if _auth_scope_unknown(installs, snapshot):
            limitations.add(rules.LIMIT_AUTH_SCOPE_UNKNOWN)

    if _snapshot_is_stale(store, organization_id, snapshot):
        limitations.add(rules.LIMIT_STALE_SNAPSHOT)
    if _auth_scope_unknown(grouped.get(target_version_id, []), snapshot):
        limitations.add(rules.LIMIT_AUTH_SCOPE_UNKNOWN)

    # ---- 쌍별 분류 — 버전당 1회 팩트 계산, 결과는 행 페이로드로 수집 ----
    # 의미 유사도 임베딩은 검사당 배치 1회 — 설정된 임베딩 모델이 없거나
    # API 실패 시 규칙 점수만으로 진행한다.
    _ensure_embeddings(
        store,
        settings,
        [(target_version, target_asset)]
        + [(v, a) for v, a in candidates.values()],
    )
    payloads: list[dict[str, Any]] = []
    target_facts = _version_facts(target_version, target_asset)
    dep_index: _ReverseRefIndex | None = None

    def reverse_refs(deps: list[str]) -> list[dict[str, Any]]:
        # dependency 상충이 실제로 있을 때만 조직 전체 역참조 인덱스를
        # 구축한다 — 무의존 검사에서 list_inventory_items(5000) 스캔을
        # 생략하기 위한 지연 초기화.
        nonlocal dep_index
        if dep_index is None:
            dep_index = _ReverseRefIndex(store, organization_id)
        return dep_index.refs(deps)

    for cand_version, cand_asset in candidates.values():
        cand_facts = _version_facts(cand_version, cand_asset)
        payloads.extend(
            _compare_pair(
                organization_id=organization_id,
                check_id=check_id,
                left_ref=rules.version_ref(target_version, target_asset),
                right_ref=rules.version_ref(cand_version, cand_asset),
                evidence_base={
                    "rule_version": CONFLICT_RULE_VERSION,
                    "left_asset_id": target_asset.get("id"),
                    "right_asset_id": cand_asset.get("id"),
                    "snapshot_id": snapshot.get("id"),
                },
                left=target_facts,
                right=cand_facts,
                reverse_refs=reverse_refs,
            )
        )

    # ---- MCP 연결 동일성 보존 노트 (UT-008) ----
    # 스냅샷 설치를 정규화 endpoint로 묶어, 같은 endpoint인데 인증
    # identity가 다른 그룹을 '별개 보존'으로 기록한다 — 병합·토큰 공유
    # 경로는 만들지 않는다.
    by_endpoint: dict[str, list[dict[str, Any]]] = {}
    for row in store.list_installed_assets(
        organization_id, snapshot_id=snapshot_id, limit=_MAX_SOURCES_PER_CHECK
    ):
        identity = rules.connection_identity(row, snapshot)
        if identity.get("endpoint"):
            by_endpoint.setdefault(identity["endpoint"], []).append(row)
    for endpoint, rows in by_endpoint.items():
        identities = [rules.connection_identity(r, snapshot) for r in rows]
        distinct = {
            (
                i.get("auth_binding_ref", ""),
                i.get("scope", ""),
                i.get("client_id", ""),
                i.get("user", ""),
            )
            for i in identities
        }
        if len(distinct) > 1:
            # identity 값 자체는 기록하지 않는다 — 차이가 나는 필드명만.
            fields = sorted(
                {
                    field
                    for field in ("auth_binding_ref", "scope", "client_id", "user")
                    if len({i.get(field, "") for i in identities}) > 1
                }
            )
            payloads.append(
                _conflict_row(
                    organization_id=organization_id,
                    check_id=check_id,
                    kind="config",
                    left_ref=f"endpoint:{endpoint}",
                    right_ref=f"endpoint:{endpoint}",
                    evidence={
                        "rule_version": CONFLICT_RULE_VERSION,
                        "snapshot_id": snapshot_id,
                        "endpoint": endpoint,
                        "distinct_identity_count": len(distinct),
                        "differing_fields": fields,
                        "note": (
                            "same endpoint with different auth identity is preserved "
                            "as separate assets; no token sharing or auto-merge"
                        ),
                    },
                    severity="info",
                    review_status="noted",
                )
            )

    # conflicts 기록은 삭제+삽입 단일 tx — 재시도·크래시 후 재실행이
    # 중복 행을 남기지 않고, 이전 시도의 부분 결과도 함께 정리된다.
    # status='completed' 전이보다 먼저 커밋해 '완료인데 결과 없음'
    # 상태가 관측되지 않게 한다.
    store.replace_conflicts_for_check(organization_id, check_id, payloads)
    updated = store.update_conflict_check(
        check_id,
        status="completed",
        limitations=sorted(limitations),
    )
    logger.info(
        "conflict check completed check=%s org=%s limitations=%s",
        check_id,
        organization_id,
        sorted(limitations),
    )
    return updated or check


def handle_job(store: Store, settings: Any, job: dict[str, Any]) -> None:
    """kind='conflict_check' 핸들러 — resource_id는 conflict_checks.id.

    예상 못한 예외만 던져 dispatcher 재시도에 맡긴다 — 도메인 실패는
    run_conflict_check가 failed로 기록하고 정상 반환한다."""
    check_id = str(job.get("resource_id") or "")
    check = store.get_conflict_check(check_id)
    if check is None:
        raise ValueError(f"conflict check not found for job {job.get('id')}")
    job_org = str(job.get("organization_id") or "")
    check_org = str(check.get("organization_id") or "")
    if job_org and check_org and job_org != check_org:
        raise ValueError(f"conflict check {check_id} org mismatch for job {job.get('id')}")

    try:
        run_conflict_check(store, settings, check, job_id=str(job.get("id") or ""))
    except Exception:
        # 마지막 시도면 queued/running에 영구 방치되지 않게 failed로 내린다.
        if is_final_attempt(job):
            try:
                fresh = store.get_conflict_check(check_id)
                if fresh is not None and str(fresh.get("status") or "") in (
                    "queued",
                    "running",
                ):
                    store.update_conflict_check(
                        check_id, status="failed", limitations=[rules.LIMIT_LIST_INCOMPLETE]
                    )
            except Exception:
                logger.warning(
                    "conflict check %s final-failure mark failed", check_id, exc_info=True
                )
        raise


# 모듈 import 시 자기등록 — workers/jobs.py lazy import로 활성화.
register_handler(JOB_KIND, handle_job)
