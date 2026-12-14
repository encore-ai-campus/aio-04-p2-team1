"""usage_hud 서비스 퍼블릭 API — 라우터가 쓰는 얇은 진입점.

구현은 역할별 모듈에 있다:
- validation: 보고 페이로드 검증
- ingest: 원자적 저장 + 샘플/알림/활동 파생
- providers: providers 뷰(forecast/sparkline/spend decorate)
- tokens/views: tokens·accounts·devstats·alerts·status·events 뷰
- prefs: 사용자 prefs GET/PUT
- queries/snapshots/formatting: 조회·코덱·포맷 프리미티브
"""

from __future__ import annotations

from .ingest import ingest_report
from .prefs import get_prefs, put_prefs
from .providers import build_providers_view
from .snapshots import decode_snapshot, encode_windows
from .tokens import build_tokens_view
from .validation import validate_report
from .views import (
    build_accounts_view,
    build_alerts_view,
    build_devstats_view,
    build_events_export,
    build_status_view,
)

__all__ = [
    "build_accounts_view",
    "build_alerts_view",
    "build_devstats_view",
    "build_events_export",
    "build_providers_view",
    "build_status_view",
    "build_tokens_view",
    "decode_snapshot",
    "encode_windows",
    "get_prefs",
    "ingest_report",
    "put_prefs",
    "validate_report",
]
