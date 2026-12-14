"""artifacts 라우터 — 조직 scope 하의 artifact 메타데이터·다운로드 (T045).

공개 직접 URL은 존재하지 않는다(07_DB_설계서 §4) — 모든 접근은 인증된
조직 멤버십 scope를 통과한 이 경로를 통해 이뤄진다. 권한/테넌트 규칙은
06_API_설계서 §1과 동일: 조회는 viewer 이상, 다른 조직 자원은 404로
존재를 숨긴다.

blob 본문은 LocalArtifactStore(settings.artifact_root)가 보관하고,
artifact_refs 행이 소유권·sha256·보존 메타데이터의 기준이다.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import Response

from ...artifacts.base import (
    ArtifactDenied,
    ArtifactIntegrityError,
    ArtifactNotFound,
)
from ..deps import OrgScope, require_org

logger = logging.getLogger("agentcenter.api.artifacts")


def _artifact_store(request: Request) -> Any:
    """요청의 artifact 저장소 — LocalArtifactStore는 상태 없는 경량 객체라
    요청마다 생성해도 비용이 없다. settings.artifact_root가 없으면
    Settings 기본값(data/artifacts)으로 폴백한다."""
    from ...artifacts.local import LocalArtifactStore

    settings = getattr(request.app.state, "settings", None)
    root = getattr(settings, "artifact_root", None) or Path("data/artifacts")
    return LocalArtifactStore(root)


def _scope_org_id(scope: OrgScope) -> str:
    return scope.org_id


def _actor(request: Request) -> tuple[str, str]:
    """감사 로그용 행위자 — 인증 미들웨어가 심은 principal에서 추출."""
    principal = getattr(request.state, "principal", None) or {}
    kind = str(principal.get("kind") or "")
    user = principal.get("user") or {}
    connector = principal.get("connector") or {}
    actor_id = str(user.get("id") or connector.get("id") or principal.get("id") or "")
    return kind or "unknown", actor_id


def register(app: FastAPI, ctx: Any) -> None:
    def _load_ref(
        request: Request, store: Any, artifact_id: str
    ) -> tuple[dict[str, Any] | None, Any]:
        """인증 scope + artifact_refs 로드 + 조직/삭제 검사.

        반환: (ref, error_response|None). 다른 조직·삭제·부재는 모두
        404 — 존재 자체를 노출하지 않는다(06_API §1)."""
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return None, denied
        if scope is None:
            return None, ctx.err(403, "forbidden", "no organization scope", request)
        org_id = _scope_org_id(scope)
        ref = store.get_artifact_ref(artifact_id)
        if (
            ref is None
            or not org_id
            or str(ref.get("organization_id") or "") != org_id
            or ref.get("deleted_at")
        ):
            return None, ctx.err(404, "not_found", "artifact not found", request)
        return ref, None

    @app.get("/api/v1/artifacts/{artifact_id}")
    def get_artifact(artifact_id: str, request: Request) -> Any:
        """artifact 메타데이터 — 본문 없이 식별자·해시·크기·보존 정보만."""
        store = request.app.state.store
        ref, err_resp = _load_ref(request, store, artifact_id)
        if err_resp is not None:
            return err_resp
        assert ref is not None
        return {
            "id": ref.get("id"),
            "organization_id": ref.get("organization_id"),
            "sha256": ref.get("sha256"),
            "size_bytes": ref.get("size_bytes"),
            "media_type": ref.get("media_type") or "",
            "retention_until": ref.get("retention_until"),
            "created_at": ref.get("created_at"),
            "deleted": bool(ref.get("deleted_at")),
        }

    @app.get("/api/v1/artifacts/{artifact_id}/content")
    def get_artifact_content(artifact_id: str, request: Request) -> Any:
        """artifact 본문 다운로드 — 조직 scope 검증 + 저장소 무결성 검증 후
        바이트 응답. 공개 URL 없음, 감사 로그 기록(본문·해시 원문 외 내용은
        기록하지 않음).

        v1은 read()로 전체를 읽어 Response로 반환한다 — spec 001의 artifact는
        소형 fixture이며, 대용량 스트리밍(FileResponse/청크)은 LocalArtifactStore
        .path_for()가 제공하는 검증 경로 기반으로 후속 스펙에서 업그레이드한다."""
        store = request.app.state.store
        ref, err_resp = _load_ref(request, store, artifact_id)
        if err_resp is not None:
            return err_resp
        assert ref is not None
        org_id = str(ref["organization_id"])
        storage_key = str(ref.get("storage_key") or "")

        # ref.sha256이 키의 내용 주소와 일치하는지 — DB-스토리지 불일치 탐지.
        if storage_key.rsplit("/", 1)[-1] != str(ref.get("sha256") or ""):
            logger.error(
                "artifact ref/storage_key sha256 mismatch artifact=%s rid=%s",
                artifact_id,
                getattr(request.state, "request_id", ""),
            )
            return ctx.err(500, "internal_error", "artifact integrity check failed", request)

        astore = _artifact_store(request)
        try:
            data = astore.read(org_id, storage_key)
        except ArtifactNotFound:
            return ctx.err(404, "not_found", "artifact content not found", request)
        except ArtifactDenied:
            # 조직/경로 거부 — 존재를 드러내지 않기 위해 404로 응답.
            logger.warning(
                "artifact read denied artifact=%s org=%s rid=%s",
                artifact_id,
                org_id,
                getattr(request.state, "request_id", ""),
            )
            return ctx.err(404, "not_found", "artifact content not found", request)
        except ArtifactIntegrityError:
            logger.error(
                "artifact integrity error artifact=%s rid=%s",
                artifact_id,
                getattr(request.state, "request_id", ""),
            )
            return ctx.err(500, "internal_error", "artifact integrity check failed", request)

        # 내용 해시 최종 대조 — 저장소 검증과 별개로 ref 기준 sha256 확인.
        if hashlib.sha256(data).hexdigest() != str(ref.get("sha256") or ""):
            logger.error(
                "artifact sha256 mismatch artifact=%s rid=%s",
                artifact_id,
                getattr(request.state, "request_id", ""),
            )
            return ctx.err(500, "internal_error", "artifact integrity check failed", request)

        actor_type, actor_id = _actor(request)
        ctx._audit(
            request,
            "artifact_download",
            organization_id=org_id,
            actor_type=actor_type,
            actor_id=actor_id,
            decision="allow",
            details={
                "artifact_id": artifact_id,
                "sha256": ref.get("sha256"),
                "size_bytes": ref.get("size_bytes"),
            },
        )
        return Response(
            content=data,
            media_type=str(ref.get("media_type") or "application/octet-stream"),
            headers={"X-Artifact-SHA256": str(ref.get("sha256") or "")},
        )
