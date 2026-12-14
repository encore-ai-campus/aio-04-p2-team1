"""asset_import job 핸들러 — dispatcher 등록 엔트리."""

from __future__ import annotations

from typing import Any

from ...store.db import Store
from .common import logger
from .enqueue import _decode_request
from .errors import AssetImportError
from .importer import run_import


def handle_job(store: Store, settings: Any, job: dict[str, Any]) -> None:
    """asset_import job 핸들러 — (store, settings, claimed job) -> None.

    실패 시 예외를 던진다 — 재시도/failed 전이·fencing은 dispatcher 계약.
    완료 시 job.resource_id를 요청 기술자에서 asset_version_id로 교체해
    GET /jobs/{id}의 resource_id가 도메인 결과 ID가 되게 한다.
    asset_import는 별도 도메인 상태 행이 없다 — 최종 실패 시 고아가
    되는 running/queued 행도 없고 job 자체가 유일한 기록이다(C6 해당
    없음)."""
    try:
        payload = _decode_request(str(job.get("resource_id") or ""))
    except AssetImportError:
        # resource_id가 요청 기술자가 아니면 이미 완료돼 asset_version_id로
        # 교체된 job이다(핸들러 완료~finish_job 사이 크래시 재시도) —
        # 멱등 no-op으로 종료해 poison retry를 막는다.
        resource_id = str(job.get("resource_id") or "")
        if resource_id and store.get_asset_version(resource_id) is not None:
            logger.info(
                "asset import job already resolved job=%s version=%s",
                job.get("id"),
                resource_id,
            )
            return
        raise
    organization_id = str(job.get("organization_id") or "")
    result = run_import(
        store,
        settings,
        organization_id=organization_id,
        source_url=str(payload.get("source_url") or ""),
        ref=str(payload.get("ref") or ""),
        **{
            k: payload[k]
            for k in ("skill_path", "radar_repo", "expected_package_sha256")
            if k in payload
        },
        requested_by=str(payload.get("requested_by") or ""),
    )
    job_id = str(job.get("id") or "")
    store.set_job_resource_id(job_id, result["asset_version_id"])
    logger.info(
        "asset import job completed job=%s org=%s asset=%s version=%s",
        job_id,
        organization_id,
        result["asset_id"],
        result["asset_version_id"],
    )
