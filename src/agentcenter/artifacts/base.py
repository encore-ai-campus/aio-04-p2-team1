"""ArtifactStore 프로토콜 + artifact_refs 메타데이터 연동.

계약 (spec 001 US4 / 07_DB_설계서 §4):
- put/read/delete/head — 조직 ID를 첫 인자로 받아 구현체가 테넌트 격리를
  강제할 수 있게 한다(방어 심층 — 라우터도 artifact_refs.organization_id를
  별도 검증한다).
- 모든 오류는 전용 예외로 올린다 — NotFound(없음), Denied(권한/경로 거부),
  IntegrityError(내용 해시 불일치).
"""

from __future__ import annotations

from typing import Any, Protocol


class ArtifactNotFound(Exception):
    """artifact 본문 또는 참조가 존재하지 않는다."""


class ArtifactDenied(Exception):
    """조직 불일치·경로 탈출·심볼릭 링크 등 접근 거부."""


class ArtifactIntegrityError(Exception):
    """저장된 내용이 storage_key/sha256과 일치하지 않는다."""


class ArtifactStore(Protocol):
    """조직 스코프 artifact blob 저장소.

    storage_key는 구현체가 발급한 불투명 키다 — 호출부가 경로를 조립하지
    않는다. put의 반환값은 create_ref에 그대로 넘길 수 있는 dict다.
    """

    def put(self, organization_id: str, data: bytes, *, media_type: str = "") -> dict[str, Any]:
        """blob 저장 — {"storage_key","sha256","size_bytes"} 반환."""
        ...

    def read(self, organization_id: str, storage_key: str) -> bytes:
        """본문 조회 — ArtifactNotFound/ArtifactDenied/ArtifactIntegrityError."""
        ...

    def delete(self, organization_id: str, storage_key: str) -> None:
        """본문 삭제 — 멱등이 아니어도 되지만 NotFound/Denied는 명시."""
        ...

    def head(self, organization_id: str, storage_key: str) -> dict[str, Any]:
        """메타데이터 — {"size_bytes","sha256",...}. 본문은 읽지 않는다."""
        ...


def create_ref(
    store: Any,
    organization_id: str,
    put_result: dict[str, Any],
    *,
    media_type: str = "",
    retention_until: str | None = None,
    encryption_key_ref: str = "",
) -> dict[str, Any]:
    """put 결과를 artifact_refs 행으로 등록한다 (07_DB_설계서 §4).

    store는 agentcenter.store.db.Store(CatalogStoreMixin) — blob 본문은
    이미 저장소에 있으므로 여기서는 소유권·무결성·보존 메타데이터만 남긴다.
    반환값은 create_artifact_ref의 행 dict."""
    return store.create_artifact_ref(
        organization_id,
        storage_key=str(put_result["storage_key"]),
        sha256=str(put_result["sha256"]),
        size_bytes=int(put_result.get("size_bytes") or 0),
        media_type=media_type or str(put_result.get("media_type") or ""),
        retention_until=retention_until,
        encryption_key_ref=encryption_key_ref,
    )
