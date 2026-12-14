"""자산 카탈로그 서비스 — import 오케스트레이션·검색 (04 §4, spec US1).

책임별 모듈로 분할됐다 — 공개 심볼과 동작은 분할 전과 동일하다:
- errors.py — AssetImportError
- common.py — JOB_KIND·로거·JSON 헬퍼
- policy.py — 허용 출처 호스트 집합·enqueue/실행 시점 URL 정책 검사
- enqueue.py — POST /asset-imports 사전 검증 + job 생성·중복 방지
- importer.py — run_import(fetch→extract→artifact→Asset/AssetVersion)와
  manifest/라이선스/자산 유형 추출 헬퍼
- recommend.py — GET /assets의 description_ko·recommendation 조립(US2)
- handler.py — asset_import job 핸들러(dispatcher 등록)

계약 (06_API §3, 07_DB §4):
- enqueue_import: POST /asset-imports의 사전 검증 + job 생성.
  source_url은 허용 출처(sources.allowed=1, org+공개)·HTTPS·자격증명
  없음만 접수 — SSRF/DNS/리다이렉트/압축 검사는 fetcher/extractor가
  job 실행 시점에 수행한다(정책이 enqueue 이후 바뀔 수 있으므로
  run_import가 allowlist를 다시 계산한다).
- run_import: fetch → extract → artifact 저장 → Asset/AssetVersion.
  ref는 불변 핀으로 source_ref에 그대로 고정한다 — 임의 VCS ref 해석은
  이 generic fetch 경로에서 불가하므로 manifest가 제공하는 commit/
  version은 manifest 메타데이터에만 기록한다(해석 불가를 성공으로
  위장하지 않는다 — spec Edge Cases).
- AssetVersion은 불변 — (asset_id,source_ref,content_hash) 기존 행이
  있으면 재사용하고, 내용이 바뀌면 새 버전을 INSERT한다. 기존 행을
  UPDATE하지 않는다(07 §4, FR-002).

job 계약: jobs.kind=JOB_KIND("asset_import"), resource_id는 enqueue 시
요청 기술자 JSON({"source_url","ref","requested_by","source_id"})이고
완료 시 set_job_resource_id로 asset_version_id로 교체된다 — jobs
스키마에 payload 컬럼이 없어 resource_id가 유일한 작업별 채널이다
(계약 모호성 — 리포트 참조). jobs.organization_id가 조직 컨텍스트.

비신뢰 경계: fetch·추출 결과는 데이터일 뿐 실행하지 않는다.
"""

from __future__ import annotations

from ...workers.jobs import register_handler
from ..fetcher import fetch_url
from .common import JOB_KIND
from .enqueue import enqueue_import
from .errors import AssetImportError
from .handler import handle_job
from .importer import artifact_store_for, run_import
from .policy import allowed_hosts
from .recommend import asset_extras, build_recommendation

__all__ = [
    "JOB_KIND",
    "AssetImportError",
    "allowed_hosts",
    "artifact_store_for",
    "asset_extras",
    "build_recommendation",
    "enqueue_import",
    "fetch_url",
    "handle_job",
    "run_import",
]

register_handler(JOB_KIND, handle_job)

# 분할 전 모듈 표면 호환 — 비공개 심볼까지 동일하게 re-export
from .common import (  # noqa: F401,E402
    _safe_json_loads,
    logger,  # noqa: F401
)
from .enqueue import (  # noqa: F401,E402
    _REF_MAX,
    _SOURCE_URL_MAX,
    _decode_request,
    _encode_request,
    _find_pending_import,
)
from .importer import (  # noqa: F401,E402
    _LICENSE_LINE_RE,
    _MANIFEST_NAMES,
    _NAME_MAX,
    _README_LICENSE_MAX_BYTES,
    _README_MAX_BYTES,
    _README_TEXT_MAX_CHARS,
    _detect_asset_type,
    _detect_name_provider,
    _extract_dependencies_permissions,
    _filename_from_url,
    _find_manifest,
    _hostname,
    _license_from_files,
    _manifest_summary,
    _readme_pointer,
    _store_artifact,
)
from .policy import (  # noqa: F401,E402
    _check_source_url,
    _extra_allowed_hosts,
    _host_in_allowlist,
    _matching_source,
)
from .recommend import (  # noqa: F401,E402
    _ALT_VERSION_LIMIT,
    _ANALYSIS_SCAN_LIMIT,
    _alternative_versions,
    _completed_analysis_summary,
    _json_field_value,
    _json_list_field,
    _latest_scan_brief,
)
