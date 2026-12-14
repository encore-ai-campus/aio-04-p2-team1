# mypy: disable-error-code="attr-defined"
"""CatalogDomainStoreMixin — 자산 카탈로그·구성·분석·변경 원장 (07_DB §4~§6).

store/catalog.py가 artifact_refs+capability_records를 담당하므로 도메인
테이블은 이 패키지에 둔다(파일명 충돌 회피 — plan.md의 repos/ 대신 기존
mixin 관례를 따른다).

책임별 모듈로 분할됐다 — 메서드 본문·SQL·시그니처는 분할 전과 동일하다:
- _common.py — id 생성·JSON 컬럼 직렬화·LIKE 이스케이프 헬퍼
- sources.py — sources(승인 출처)
- assets.py — assets·asset_versions(불변 INSERT 전용)
- inventory.py — inventory_snapshots·installed_assets·조회 보조
- analysis.py — readme_analyses·scan_reports
- operations.py — change_operations·operation_targets·jobs/US5 보조

불변 규칙(07 §4, spec FR-002/FR-018):
- asset_versions는 INSERT 전용 — 원본·manifest 변경 시 새 행을 만들고
  기존 행은 절대 UPDATE하지 않는다. UNIQUE(asset_id,source_ref,content_hash)
  충돌은 호출부가 새 버전 분기를 판단한다(IntegrityError 전파).
- inventory_snapshots·readme_analyses·scan_reports는 결과 행 — 생성 후
  상태 컬럼만 갱신한다(분석/스캔 상태 전이). asset_version·content_hash·
  rule_version은 불변 입력으로 유지한다.
- change_operations는 version CAS(optimistic concurrency)로 상태 전이.
"""

from __future__ import annotations

from .analysis import CatalogAnalysisStoreMixin
from .assets import CatalogAssetsStoreMixin
from .inventory import CatalogInventoryStoreMixin
from .operations import CatalogOperationsStoreMixin
from .sources import CatalogSourcesStoreMixin


class CatalogDomainStoreMixin(
    CatalogSourcesStoreMixin,
    CatalogAssetsStoreMixin,
    CatalogInventoryStoreMixin,
    CatalogAnalysisStoreMixin,
    CatalogOperationsStoreMixin,
):
    """도메인 테이블 mixin — Store가 상속해 메서드를 노출한다.

    각 섹션 mixin의 메서드 집합은 서로 겹치지 않으므로 MRO 순서는
    동작에 영향이 없다(분할 전 단일 클래스와 동일한 속성 해석)."""

# 분할 전 모듈 표면 호환 — 비공개 헬퍼까지 동일하게 re-export
from ._common import (  # noqa: F401,E402
    _LIKE_SQL,
    _json_list,
    _json_obj,
    _like_escape,
    _new_id,
)
