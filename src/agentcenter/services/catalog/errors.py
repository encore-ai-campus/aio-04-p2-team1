"""catalog 패키지 공통 오류 타입."""

from __future__ import annotations


class AssetImportError(Exception):
    """import 실패 — reason이 호출부의 오류 분류·로그 코드다.

    reason: validation_failed | invalid_url | not_allowed_scheme |
    credentials_in_url | host_not_allowed | invalid_payload |
    fetch_failed | too_large | too_many_redirects | private_address |
    extraction_* (extractor.reason 그대로) | artifact_store | not_found"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)
