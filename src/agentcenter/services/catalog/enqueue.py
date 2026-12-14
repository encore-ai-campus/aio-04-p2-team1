"""import job 접수 — 요청 검증·중복 방지·queued job 생성.

분할 전 services/catalog.py의 "enqueue" 섹션."""

from __future__ import annotations

import json
from typing import Any

from ...store.db import Store
from .common import JOB_KIND, logger
from .errors import AssetImportError
from .policy import _check_source_url, _matching_source

_SOURCE_URL_MAX = 2048
_REF_MAX = 500


def _encode_request(
    *,
    source_url: str,
    ref: str,
    requested_by: str,
    source_id: str,
    selection: dict | None = None,
) -> str:
    return json.dumps(
        {
            "source_url": source_url,
            "ref": ref,
            "requested_by": requested_by,
            "source_id": source_id,
            **(selection or {}),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _decode_request(resource_id: str) -> dict[str, Any]:
    try:
        payload = json.loads(resource_id)
    except (TypeError, ValueError) as e:
        raise AssetImportError("invalid_payload", "job resource_id is not a request") from e
    if not isinstance(payload, dict):
        raise AssetImportError("invalid_payload", "job resource_id is not an object")
    return payload


def _find_pending_import(
    store: Store, organization_id: str, source_url: str, ref: str, selection: dict | None = None
) -> dict[str, Any] | None:
    """동일 (org, source_url, ref)의 queued/running import job — 중복 enqueue
    방지. 목록 스캔은 조직 job 수가 파일럿 규모에서 충분히 작다."""
    for state in ("queued", "running"):
        # list_jobs 상한(1000)까지 명시 — 기본 50에 묶여 중복 검사를
        # 놓치지 않게 한다(파일럿 규모에서 전수 스캔 가능).
        for job in store.list_jobs(organization_id, state=state, limit=1000):
            if str(job.get("kind") or "") != JOB_KIND:
                continue
            try:
                payload = _decode_request(str(job.get("resource_id") or ""))
            except AssetImportError:
                continue
            if (
                str(payload.get("source_url") or "") == source_url
                and str(payload.get("ref") or "") == ref
                and all(
                    payload.get(k) == (selection or {}).get(k)
                    for k in ("skill_path", "radar_repo", "expected_package_sha256")
                )
            ):
                return job
    return None


def enqueue_import(
    store: Store,
    settings: Any,
    *,
    organization_id: str,
    source_url: str,
    ref: str,
    requested_by: str = "",
    skill_path: str | None = None,
    radar_repo: str | None = None,
    expected_package_sha256: str | None = None,
) -> dict[str, Any]:
    """import job 접수 — 정책 사전검사 + queued job 생성.

    반환 {"job", "source", "deduplicated"}. 동일 요청이 이미 진행 중이면
    새 job 없이 기존 job을 반환한다(deduplicated=True) — Idempotency-Key
    재시도와 별개의 도메인 수준 중복 방지."""
    url = str(source_url or "").strip()
    pinned = str(ref or "").strip()
    if not url or len(url) > _SOURCE_URL_MAX:
        raise AssetImportError(
            "validation_failed", f"source_url is required (<= {_SOURCE_URL_MAX} chars)"
        )
    if not pinned or len(pinned) > _REF_MAX:
        raise AssetImportError("validation_failed", f"ref is required (<= {_REF_MAX} chars)")
    if not organization_id:
        raise AssetImportError("validation_failed", "organization context required")
    host = _check_source_url(store, settings, organization_id, url)
    source = _matching_source(store, organization_id, host)
    from ..extractor import ExtractionError
    from ..skill_selection import validate_selection

    try:
        selection = validate_selection(
            store, url, pinned, skill_path, radar_repo, expected_package_sha256
        )
    except (ValueError, ExtractionError) as e:
        raise AssetImportError("validation_failed", str(e)) from e

    existing = _find_pending_import(store, organization_id, url, pinned, selection)
    if existing is not None:
        logger.info(
            "asset import deduplicated org=%s job=%s url_host=%s",
            organization_id,
            existing.get("id"),
            host,
        )
        return {"job": existing, "source": source, "deduplicated": True}

    resource_id = _encode_request(
        source_url=url,
        ref=pinned,
        requested_by=requested_by,
        source_id=str((source or {}).get("id") or ""),
        selection=selection,
    )
    # DEFER: 조직별 동시 import job 수 제한(레이트 리밋)은 스펙 결정이
    # 필요해 보류 — 현 상태는 _find_pending_import의 (url,ref) 중복
    # 방지만 있다(리뷰 지적).
    job = store.create_job(
        JOB_KIND,
        organization_id=organization_id,
        resource_id=resource_id,
    )
    logger.info(
        "asset import enqueued org=%s job=%s url_host=%s ref=%s",
        organization_id,
        job.get("id"),
        host,
        pinned[:_REF_MAX],
    )
    return {"job": job, "source": source, "deduplicated": False}
