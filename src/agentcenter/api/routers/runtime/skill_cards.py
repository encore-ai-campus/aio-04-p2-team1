"""assistant-skill-cards-v1 읽기 경로 (2026-12-13).

- GET /api/v1/runtime/runs/{run_id}/skill-cards
    답변(run)에 붙은 카드 묶음. 접근은 스트림과 같다(같은 조직의 실행 생성자 또는 operator).
    카드는 요청자 기준으로 다시 거른다(본인 기기·본인 동의·레이더 접근 게이트).
- GET /api/v1/runtime/skill-cards/install-status/{consent_id}
    본인이 동의한 개인 설치 요청 한 건의 현재 상태(읽기 전용, snapshot=false). 같은 조직이어도
    동의자 본인이 아니면 404. 모델 호출·동의·작업 생성·apply·재시도를 하지 않는다.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request

from ....runtime import skill_cards
from ....services import personal_install
from ...deps import principal_id, require_org


def _reader(scope: Any) -> str:
    return str(scope.user_id or "") if scope.kind == "session" else ""


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/runtime/runs/{run_id}/skill-cards")
    def get_run_skill_cards(request: Request, run_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        run = store.get_run(run_id[:128])
        if (
            run is None
            or str(run.get("organization_id") or "") != scope.org_id
            or (
                scope.role != "operator" and str(run.get("created_by") or "") != principal_id(scope)
            )
        ):
            return ctx.err(404, "not_found", "run not found", request)
        cards = None
        if str(run.get("status") or "") == "completed":
            cards = skill_cards.load_for_reader(
                store, scope.org_id, run_id, _reader(scope), request.app.state.settings
            )
        return {
            "run_id": run_id,
            "status": run.get("status"),
            "skill_cards": cards,
            "structured_contracts": [skill_cards.CONTRACT],
        }

    @app.get("/api/v1/runtime/skill-cards/install-status/{consent_id}")
    def get_own_install_status(request: Request, consent_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        user_id = _reader(scope)
        if not user_id:
            return ctx.err(403, "user_session_required", "a signed-in user is required", request)
        row = store.get_personal_install_consent(consent_id[:64])
        if (
            row is None
            or row.get("organization_id") != scope.org_id
            or row.get("user_id") != user_id
        ):
            return ctx.err(404, "not_found", "consent not found", request)
        entry = personal_install.consent_json(row)
        entry["install"] = personal_install.install_status(store, row)
        return {
            "contract": skill_cards.CONTRACT,
            "snapshot": False,
            "card": skill_cards.with_machine_name(
                store,
                scope.org_id,
                user_id,
                skill_cards.install_status_card(entry),
                str(row.get("machine_id") or ""),
            ),
        }
