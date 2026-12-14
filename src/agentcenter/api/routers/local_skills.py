"""local_skills 라우터 — spec 010 로컬 스킬 매니저 서버 경로.

contracts/local-skills.md:

커넥터 경로(connector Bearer credential 전용 — 조직 멤버 세션은 401):
- POST /api/v1/connectors/self/skills/sync — 수집기가 스캔한 스킬
  인벤토리 push. 본문 ≤1MB, sources ≤16, skills/source ≤2000,
  필드 화이트리스트 정규화는 services/local_skills가 담당한다.
  머신×소스 단위로 skills를 통째 교체하고 stale 행을 정리한다.
  호출 빈도가 높아(수집기 폴링 주기) 감사 로그는 남기지 않는다 —
  마지막 sync 시각은 skill_sources.synced_at이 기록한다.
- GET  /api/v1/connectors/self/skill-ops/pending — 이 커넥터의 머신에
  큐잉된 op 목록 {ops:[{id,op,payload}]} (payload 파싱본).
- POST /api/v1/connectors/self/skill-ops/{op_id}/claim — 실행 전
  선점. queued/stale-running → running CAS로 claim_token(uuid)을
  발급한다. 이미 다른 커넥터가 잡은 신선한 running은 409.
- POST /api/v1/connectors/self/skill-ops/{op_id}/result — 실행 결과
  보고 {status: done|failed, claim_token, result?, error?}
  본문 ≤256KB. claim_token이 일치하는 running만 finish CAS
  (running→done|failed)로 전이된다 — 토큰 불일치·미claim은 409/422.
  재보고는 현재 상태를 그대로 반환해 멱등 수렴한다. finish는 감사
  로그를 남긴다(로컬 FS 변경 결과는 추적 대상).

조직 경로(세션/api_key, viewer+):
- GET  /api/v1/skills — {sources, items, ops_pending}. q/source/
  enabled/machine_id/user_id/email 필터(소유 머신만). jobMate skills_list
  의미를 조직 스코프로 이식 — 소스별 요약 + 스킬 행 + pending op 수.
  항목마다 inspection/duplicate/review 파생 필드(docs/skill-inspection-v1.json r2).
- GET  /api/v1/skills/review-queue — 검토 필요(위험·중복·검사 불가·규칙 변경)
  이면서 유효한 keep/dismiss 결정이 없는 스킬. 읽기 전용, op를 만들지 않는다.
- POST /api/v1/skills/review-decisions (operator+) — keep/dismiss 기록(파일 변경 없음).
  (machine, source, name, package_sha256, rule_set_version) 결합 + 현재 값 CAS, 감사 로그.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services import korean_generation, personal_install, skill_github_license, skill_upstream
from ...services import local_skills as svc
from ...services import skill_inspection as inspection_svc
from ...services.conflict_rules import manifest_of
from ...services.rules import RULE_SET_VERSION
from ...services.skill_registration import INSTALL_OPS, registration_status
from ..deps import (
    ROLE_RANK,
    OrgScope,
    principal_id,
    require_machine_in_org_scope,
    require_org,
)
from ..idempotency import IdempotencyGuard
from ..pagination import next_cursor, parse_cursor
from .collector_status import _connector_caller
from .observability_ingest import _rate_limit_ingest

# contracts/local-skills.md — sync 본문 상한(전역 미들웨어 상한과 동일
# 값이지만 계약상 엔드포인트 전용 상한으로 명시한다).
logger = logging.getLogger(__name__)


_SYNC_BODY_MAX_BYTES = 1024 * 1024
# result 본문 상한 — read_file 결과의 content가 들어가므로 sync와
# 동일한 1MB를 허용한다. 커넥터는 결과 JSON이 이 한도를 넘지 않도록
# content를 절단해 보고한다(truncated 플래그).
_RESULT_BODY_MAX_BYTES = 1024 * 1024


def _connector_scope(conn: dict[str, Any]) -> OrgScope:
    return OrgScope(
        org_id=str(conn.get("organization_id") or ""),
        kind="connector",
        role="",
        connector_id=str(conn.get("id") or ""),
        machine_id=str(conn.get("machine_id") or ""),
    )


def _skill_owner_filter(
    store: Any, org_id: str, request: Request, ctx: Any
) -> tuple[str, JSONResponse | None]:
    """GET /skills 소유자 필터 — user_id 우선, email은 현재 조직 active 멤버만.

    빈 값은 미필터, 식별자 불명·조직 외는 404, 이메일 모호는 409."""
    user_id = (request.query_params.get("user_id") or "").strip()
    email = (request.query_params.get("email") or "").strip()
    if len(user_id) > 128:
        return "", ctx.err(
            422, "validation_failed", "user_id too long", request,
            details={"field": "user_id"},
        )
    if len(email) > 254:
        return "", ctx.err(
            422, "validation_failed", "email too long", request,
            details={"field": "email"},
        )
    if user_id:
        member = store.get_membership(org_id, user_id)
        if not store.get_user_by_id(user_id) or not member or member.get("status") != "active":
            return "", ctx.err(404, "not_found", "owner user not found in organization", request)
        return user_id, None
    if email:
        matches = store.list_org_user_ids_by_email(org_id, email)
        if not matches:
            return "", ctx.err(404, "not_found", "owner user not found in organization", request)
        if len(matches) > 1:
            return "", ctx.err(409, "conflict", "email is ambiguous in organization", request)
        return matches[0], None
    return "", None


def _load_json_object(
    body: bytes, request: Request, ctx: Any, *, max_bytes: int, what: str
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """본문 크기 상한 + JSON object 파싱."""
    if len(body) > max_bytes:
        return None, ctx.err(413, "payload_too_large", f"{what} exceeds size limit", request)
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, ctx.err(
            422, "validation_failed", "request body must be a JSON object", request
        )
    if not isinstance(payload, dict):
        return None, ctx.err(
            422, "validation_failed", "request body must be a JSON object", request
        )
    return payload, None


def _skill_row_json(row: dict[str, Any]) -> dict[str, Any]:
    """skills 행 → API 표현. *_json 컬럼은 파싱해 allowed_tools/
    frontmatter로 내리고 bool 컬럼은 bool로 복원한다."""
    out = dict(row)
    for src_key, dst_key in (
        ("allowed_tools_json", "allowed_tools"),
        ("frontmatter_json", "frontmatter"),
    ):
        raw = out.pop(src_key, None)
        try:
            parsed = json.loads(str(raw or ""))
        except (TypeError, ValueError):
            parsed = [] if dst_key == "allowed_tools" else {}
        out[dst_key] = parsed
    # skill-integrity-v2 — 수집기가 보고한 git 증거(서버 정규화본).
    # 원본 컬럼(upstream_json)은 노출하지 않는다. 파싱된 증거는 비밀이 아니다
    # — userinfo는 컬렉터가 벗기고 서버는 userinfo 있는 증거를 통째로 버리므로
    # 저장 시점에 자격증명이 없음이 보장된다. upstream 판정 블록의 입력이자
    # 상세 화면의 출처 표시용으로 의도적으로 노출한다(계약 문서 api 섹션).
    raw_upstream = out.pop("upstream_json", None)
    try:
        evidence = json.loads(str(raw_upstream or ""))
    except (TypeError, ValueError):
        evidence = None
    out["upstream_evidence"] = evidence if isinstance(evidence, dict) else None
    out["enabled"] = bool(out.get("enabled"))
    out["has_skill_md"] = bool(out.get("has_skill_md"))
    return out


_ASSET_MATCH_LIMIT = 5


def _catalog_install_name(row: dict[str, Any]) -> str:
    provenance = manifest_of(row).get("provenance")
    selected = ""
    if isinstance(provenance, dict):
        selected = str(provenance.get("selected_skill_path") or "").rstrip("/").rsplit("/", 1)[-1]
    return selected or str(row.get("asset_name") or "")


def _catalog_reference_digests(
    store: Any, org_id: str, items: list[dict[str, Any]]
) -> dict[str, set[str]]:
    names = {str(i.get("name") or "") for i in items if i.get("package_sha256")}
    names.discard("")
    rows = store.list_skill_canonical_version_rows(org_id, sorted(names)) if names else []
    references: dict[str, set[str]] = {}
    for row in rows:
        install_name = _catalog_install_name(row)
        reference_digest = str(row.get("package_sha256") or "")
        if install_name in names and reference_digest:
            references.setdefault(install_name, set()).add(reference_digest)
    return references


def _attach_asset_matches(store: Any, org_id: str, items: list[dict[str, Any]]) -> None:
    """Exact package identity only: local digest == canonical Asset content digest.

    Same organization only. Names, frontmatter versions and summary hashes are never
    used for exact Asset matching. Versions without canonical content (pre-CAS imports)
    are not matched. The integrity comparison reference is the catalog install folder
    name (selected_skill_path basename, falling back to the Asset name)."""
    cache: dict[str, tuple[list[dict[str, Any]], bool]] = {}
    reference_digests = _catalog_reference_digests(store, org_id, items)
    for item in items:
        digest = str(item.get("package_sha256") or "")
        item["package_identity"] = "computed" if digest else "unavailable"
        item["asset_match_basis"] = "skill-package-content-v1-exact"
        if not digest:
            item["asset_matches"], item["asset_matches_truncated"] = [], False
            item["integrity"] = {"state": "no_reference", "basis": "none"}
            continue
        if digest not in cache:
            matches: list[dict[str, Any]] = []
            content = store.get_skill_content(org_id, digest)
            origins = (
                store.list_skill_content_origins(org_id, content["id"]) if content else []
            )
            for origin in origins[:_ASSET_MATCH_LIMIT]:
                asset = store.get_asset(str(origin.get("asset_id") or ""))
                if not asset or asset.get("organization_id") != org_id:
                    continue
                version = store.get_asset_version(str(origin.get("id") or "")) or origin
                matches.append(
                    {
                        "asset_id": asset["id"],
                        "version_id": origin.get("id"),
                        "name": str(asset.get("name") or "")[:200],
                        "source_ref": str(origin.get("source_ref") or "")[:200],
                        # Declared license of the matched version ('unknown' when undeclared);
                        # display only — never an approval or a publication gate.
                        "license_state": personal_install.license_state(store, version),
                    }
                )
            cache[digest] = (matches, len(origins) > _ASSET_MATCH_LIMIT)
        item["asset_matches"], item["asset_matches_truncated"] = cache[digest]
        references = reference_digests.get(str(item.get("name") or ""), set())
        if item["asset_matches"] and digest in references:
            # 원본 일치는 같은 설치 이름의 카탈로그 참조와 digest가 같을 때만 —
            # 무관한 다른 스킬의 canonical 내용과 우연히 같은 digest라도 원본이 아니다.
            integrity = {"state": "matches_catalog", "basis": "skill-package-content-v1-exact"}
        elif references and digest not in references:
            integrity = {"state": "modified", "basis": "catalog-install-name-v1"}
        else:
            integrity = {"state": "no_reference", "basis": "none"}
        item["integrity"] = integrity


def _op_json(
    row: dict[str, Any], *, include_payload: bool = True, store: Any = None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row.get("id"),
        "op": row.get("op"),
        "machine_id": row.get("machine_id"),
        "status": row.get("status"),
        "error": row.get("error") or "",
        "created_at": row.get("created_at"),
        "claimed_at": row.get("claimed_at"),
        "finished_at": row.get("finished_at"),
        "created_by": row.get("created_by"),
    }
    if include_payload:
        try:
            payload = json.loads(str(row.get("payload_json") or "{}"))
        except (TypeError, ValueError):
            payload = {}
        out["payload"] = payload if isinstance(payload, dict) else {}
    try:
        out["result"] = json.loads(str(row.get("result_json") or "{}"))
    except (TypeError, ValueError):
        out["result"] = {}
    observes_inventory = row.get("op") in {
        "set_enabled",
        "write_file",
        "uninstall",
        "restore",
        "upload",
        "install_git",
    }
    result = out["result"] if isinstance(out["result"], dict) else {}
    sync = result.get("inventory_sync")
    inventory_state = sync.get("state") if isinstance(sync, dict) else None
    if observes_inventory and inventory_state != "synced" and store is not None:
        sources = store.list_skill_sources(
            str(row.get("organization_id") or ""), machine_id=str(row.get("machine_id") or "")
        )
        payload = out.get("payload") or {}
        for source in sources:
            if (
                source.get("source_id") == payload.get("source_id")
                and source.get("reachable")
                and row.get("finished_at")
                and str(source.get("synced_at") or "") >= str(row["finished_at"])
            ):
                inventory_state = "synced"
    out["inventory_state"] = (
        (inventory_state or "pending") if observes_inventory else "not_required"
    )
    out["completed"] = row.get("status") == "done" and out["inventory_state"] in {
        "synced",
        "not_required",
    }
    out["completion_state"] = (
        "completed"
        if out["completed"]
        else "awaiting_inventory"
        if row.get("status") == "done"
        else row.get("status")
    )
    return out


def _redact_skill_op_secrets(out: dict[str, Any]) -> dict[str, Any]:
    """viewer/approver용 op 상세에서 파일 내용 필드를 제거.

    소유 머신 op 폴링은 mutation 상태 추적에 필요하지만, 그 사실이 read_file
    결과나 write/upload payload의 파일 본문 열람 권한을 만들지는 않는다.
    operator+ 응답은 기존 계약대로 redact하지 않는다."""
    payload = out.get("payload")
    if isinstance(payload, dict):
        payload.pop("content", None)
        payload.pop("files", None)
    # read_skill_doc은 조직 생성 API에는 없지만 Korean generation이 내부적으로
    # 큐잉하는 파일 본문 읽기 op이다. 외부 모델 전송 전 scrub 경로와 무관하게
    # viewer 상세 응답에서는 항상 결과 본문을 숨긴다.
    if out.get("op") in svc.READ_OPS or out.get("op") == "read_skill_doc":
        out["result"] = {}
    else:
        result = out.get("result")
        if isinstance(result, dict):
            result.pop("content", None)
    return out


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/skills/history")
    def get_skill_history(request: Request, machine_id: str = "", limit: str = "20") -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        history_owner = ""
        if ROLE_RANK.get(scope.role, -1) < ROLE_RANK["operator"]:
            # skill-ops-authz-v2 — 멤버 세션은 조직 전체 이력을 본다(머신·op·스킬
            # 메타데이터 — 파일 내용은 아래 redaction이 전 역할에 적용). 비세션
            # principal은 기존처럼 거부한다.
            if scope.kind != "session" or not scope.user_id:
                return ctx.err(403, "forbidden", "requires operator role or higher", request)
        if (
            not limit.isdecimal()
            or len(limit) > 2
            or not 1 <= int(limit) <= 50
            or len(machine_id) > 128
        ):
            return ctx.err(422, "validation_failed", "history limit must be 1..50", request)
        if machine_id:
            # skill_ops는 이력 표면이다 — tombstone 머신의 과거 op도 조회할 수
            # 있어야 하지만 조직 경계는 live 조회와 동일하게 검증한다.
            machine = store.get_machine_including_retired(machine_id)
            if not machine or machine.get("organization_id") != scope.org_id:
                return ctx.err(404, "not_found", "machine not found", request)
        cursor, error = parse_cursor(request, ctx)
        if error is not None:
            return error
        rows = store.list_skill_op_history(
            scope.org_id,
            machine_id=machine_id,
            limit=int(limit),
            cursor=cursor,
            owner_user_id=history_owner,
        )
        items = []
        for row in rows[: int(limit)]:
            item = _op_json(row, store=store)
            payload = item.get("payload") or {}
            item["payload"] = {
                k: payload[k]
                for k in (
                    "source_id",
                    "name",
                    "path",
                    "backup_id",
                    "operation_id",
                    "enabled",
                    "confirmed",
                )
                if k in payload
            }
            raw = item.get("result")
            raw = raw if isinstance(raw, dict) else {}
            item["result"] = {
                k: raw[k]
                for k in (
                    "backup_id",
                    "name",
                    "trashed",
                    "restored",
                    "enabled",
                    "inventory_sync",
                    "execution_receipt",
                    "receipt_state",
                    "backup_state",
                    "restore_available",
                    "restore_block_reasons",
                    "manual_review_required",
                    "restore_requires_confirmation",
                    "reconciliation",
                    "original_receipt_preserved",
                    "original_operation_outcome",
                    "receipt_sha256",
                    "observation",
                )
                if k in raw
            }
            receipt = raw.get("execution_receipt")
            receipt_state = raw.get("receipt_state") or (
                receipt.get("state") if isinstance(receipt, dict) else "unavailable_legacy"
            )
            item["receipt_state"] = receipt_state
            item["manual_review_required"] = bool(
                raw.get("manual_review_required") or receipt_state == "outcome_unknown"
            )
            if payload.get("source_id"):
                recovery_payload = {"source_id": payload["source_id"], "operation_id": row["id"]}
                if raw.get("backup_id"):
                    recovery_payload["backup_id"] = raw["backup_id"]
                item["recovery_status_request"] = {
                    "op": "recovery_status",
                    "machine_id": row["machine_id"],
                    "payload": recovery_payload,
                }
                observation = raw.get("observation")
                if (
                    isinstance(observation, dict)
                    and raw.get("receipt_sha256")
                    and raw.get("receipt_state") == "outcome_unknown"
                ):
                    item["reconciliation_request_template"] = {
                        "op": "reconcile",
                        "machine_id": row["machine_id"],
                        "payload": {
                            "source_id": payload["source_id"],
                            "operation_id": payload.get("operation_id"),
                            "name": observation.get("name"),
                            "expected_state": observation.get("state"),
                            "expected_tree_sha256": observation.get("tree_sha256"),
                            "expected_receipt_sha256": raw["receipt_sha256"],
                            "note": "",
                            "confirmed": False,
                        },
                    }
            item["service_catalog_eligible"] = False
            items.append(item)
        return {
            "items": items,
            "next_cursor": next_cursor(
                rows, int(limit), key=lambda r: (str(r["created_at"]), str(r["id"]))
            ),
            "observation": "stored_operation_results_not_live_filesystem",
            "service_catalog_eligible": False,
        }

    # ---- 커넥터 경로 ----------------------------------------------------

    @app.post("/api/v1/connectors/self/skills/sync")
    async def post_self_skills_sync(request: Request) -> Any:
        store = request.app.state.store
        conn, denied = _connector_caller(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None
        scope = _connector_scope(conn)
        limited = _rate_limit_ingest(request, ctx, scope)
        if limited is not None:
            return limited

        body = await request.body()
        payload, err = _load_json_object(
            body, request, ctx, max_bytes=_SYNC_BODY_MAX_BYTES, what="skill sync payload"
        )
        if err is not None:
            return err
        assert payload is not None
        try:
            normalized = svc.normalize_sync_payload(payload)
        except svc.SkillValidationError as e:
            return ctx.err(422, "validation_failed", str(e), request)

        org_id = scope.org_id
        machine_id = scope.machine_id
        connector_id = scope.connector_id
        # 서버 수신 시각이 synced_at — 클라이언트가 보낸 시각은 신뢰하지
        # 않는다(collector_status의 reported_at과 동일 원칙).
        synced_at = datetime.now(UTC).isoformat()
        total = 0
        sources_done = 0
        evidence_rows: list[dict[str, Any]] = []
        settings = getattr(request.app.state, "settings", None)
        # 한국어 자동 생성 — 서버 스위치(AGENTCENTER_KOREAN_PRIVATE_SKILLS=allow)가
        # 조직 수준 동의다. 스위치 off면 아무것도 하지 않고, 개별 스킬의 거부
        # (검사 부재·일일 상한 등)는 sync을 실패시키지 않고 건너뛴다.
        auto_korean = korean_generation.private_skills_allowed(settings)
        for src in normalized["sources"]:
            store.replace_source_skills(
                org_id,
                machine_id=machine_id,
                connector_id=connector_id,
                source_id=src["source_id"],
                path=src["path"],
                reachable=src["reachable"],
                skills_rows=src["skills"],
                synced_at=synced_at,
            )
            sources_done += 1
            total += len(src["skills"])
            evidence_rows.extend(src["skills"])
            if not auto_korean:
                continue
            for skill_row in src["skills"]:
                digest = str(skill_row.get("package_sha256") or "")
                skill_name = str(skill_row.get("name") or "")
                if not digest or not skill_name:
                    continue
                try:
                    row, created = korean_generation.auto_enqueue_local(
                        store,
                        settings,
                        organization_id=org_id,
                        machine_id=machine_id,
                        source_id=src["source_id"],
                        name=skill_name,
                        package_sha256=digest,
                        requested_by="auto:skills-sync",
                    )
                except Exception:  # noqa: BLE001 - 번역 접수 실패가 sync를 죽이면 안 된다
                    logger.exception(
                        "auto korean enqueue failed unexpectedly: machine=%s source=%s skill=%s",
                        machine_id, src["source_id"], skill_name,
                    )
                    continue
                if created and row is not None:
                    # 외부 전송으로 이어지는 접수는 빈도와 무관하게 감사 대상 —
                    # sync 자체의 무감사 원칙(고빈도 폴링)과 별개 이벤트다.
                    ctx._audit(
                        request,
                        "skill_korean_generation_requested",
                        organization_id=org_id,
                        actor_type="connector",
                        actor_id=connector_id,
                        details={
                            "request_id": row.get("id"),
                            "machine_id": machine_id,
                            "source_id": src["source_id"],
                            "name": skill_name,
                            "package_sha256": digest,
                            "read_op_id": row.get("read_op_id"),
                            "trigger": "auto_sync",
                            "consent_basis": "server_switch",
                            "model_host": korean_generation.model_host(settings),
                        },
                    )
        # skill-integrity-v2 — git 증거 적재 + 검증 job 큐잉. 검증 파이프라인의
        # 어떤 실패도 sync를 죽이지 않는다(인벤토리 수집이 본분).
        try:
            if skill_upstream.record_upstream_evidence(store, org_id, evidence_rows):
                skill_upstream.enqueue_pending_verifications(store, org_id)
        except Exception:  # noqa: BLE001
            logger.exception(
                "upstream evidence recording failed: org=%s machine=%s", org_id, machine_id
            )
        return {"ok": True, "sources": sources_done, "skills": total}

    @app.get("/api/v1/connectors/self/skill-ops/pending")
    def connector_pending_skill_ops(request: Request) -> Any:
        store = request.app.state.store
        conn, denied = _connector_caller(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None
        scope = _connector_scope(conn)
        limited = _rate_limit_ingest(request, ctx, scope)
        if limited is not None:
            return limited
        rows = store.list_pending_skill_ops(
            scope.org_id,
            machine_id=scope.machine_id,
            connector_id=scope.connector_id,
        )
        return {"ops": [_op_json(r) for r in rows]}

    @app.post("/api/v1/connectors/self/skill-ops/{op_id}/claim")
    def connector_claim_skill_op(request: Request, op_id: str) -> Any:
        """op 선점 — queued/stale-running → running CAS + claim_token 발급.

        커넥터는 pending 조회 후 실행 전에 반드시 claim해야 한다.
        claim_token은 result 보고의 fencing 토큰이며, 실행 중 크래시로
        stale이 되면 재claim 시 새 토큰이 발급돼 이전 토큰의 result는
        거부된다."""
        store = request.app.state.store
        conn, denied = _connector_caller(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None
        scope = _connector_scope(conn)
        limited = _rate_limit_ingest(request, ctx, scope)
        if limited is not None:
            return limited

        org_id = scope.org_id
        row = store.get_skill_op(op_id)
        if row is None or str(row.get("organization_id") or "") != org_id:
            return ctx.err(404, "not_found", "skill op not found", request)
        op_machine = str(row.get("machine_id") or "")
        op_connector = str(row.get("connector_id") or "")
        if op_machine != scope.machine_id and op_connector != scope.connector_id:
            return ctx.err(404, "not_found", "skill op not found", request)

        cur_status = str(row.get("status") or "")
        if row.get("op") in INSTALL_OPS and cur_status not in ("done", "failed"):
            return ctx.err(
                403,
                "skill_registration_blocked",
                "Skill service approval is required",
                request,
                details=registration_status(),
            )
        if cur_status in ("done", "failed"):
            # 이미 종료 — claim 없이 현재 상태만 반환(멱등).
            return _op_json(row)
        claimed = store.claim_skill_op(op_id, organization_id=org_id, machine_id=op_machine)
        if claimed is None:
            cur = store.get_skill_op(op_id) or {}
            if str(cur.get("status") or "") in ("done", "failed"):
                return _op_json(cur)
            return ctx.err(
                409,
                "conflict",
                "skill op is already claimed",
                request,
                details={"status": cur.get("status")},
            )
        out = _op_json(claimed)
        out["claim_token"] = str(claimed.get("claim_token") or "")
        return out

    @app.post("/api/v1/connectors/self/skill-ops/{op_id}/result")
    async def connector_skill_op_result(request: Request, op_id: str) -> Any:
        store = request.app.state.store
        conn, denied = _connector_caller(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None
        scope = _connector_scope(conn)
        limited = _rate_limit_ingest(request, ctx, scope)
        if limited is not None:
            return limited

        body = await request.body()
        payload, err = _load_json_object(
            body, request, ctx, max_bytes=_RESULT_BODY_MAX_BYTES, what="skill op result"
        )
        if err is not None:
            return err
        assert payload is not None
        status = str(payload.get("status") or "").strip()
        if status not in ("done", "failed"):
            return ctx.err(
                422,
                "validation_failed",
                "status must be done or failed",
                request,
                details={"field": "status"},
            )
        result = payload.get("result")
        if result is not None and not isinstance(result, dict):
            return ctx.err(
                422,
                "validation_failed",
                "result must be an object",
                request,
                details={"field": "result"},
            )
        error = str(payload.get("error") or "")[:2000]
        claim_token = str(payload.get("claim_token") or "")

        org_id = scope.org_id
        row = store.get_skill_op(op_id)
        if row is None or str(row.get("organization_id") or "") != org_id:
            return ctx.err(404, "not_found", "skill op not found", request)
        # 실행 대상 검증 — op의 machine_id가 이 커넥터의 머신과 같거나,
        # op가 이 커넥터에 직접 결합된 경우만 보고를 받는다.
        op_machine = str(row.get("machine_id") or "")
        op_connector = str(row.get("connector_id") or "")
        if op_machine != scope.machine_id and op_connector != scope.connector_id:
            return ctx.err(404, "not_found", "skill op not found", request)

        cur_status = str(row.get("status") or "")
        if cur_status in ("done", "failed"):
            # 이미 종료 — 재보고는 현재 상태를 그대로 반환(멱등).
            return _op_json(row)
        if cur_status != "running":
            # queued 상태로의 result는 받지 않는다 — 실행 전 claim이
            # 선행돼야 하며, claim 없이 보고하면 비멱등 op가 재실행될
            # 수 있다.
            return ctx.err(
                409,
                "conflict",
                "skill op has not been claimed",
                request,
                details={"status": cur_status},
            )
        if not claim_token:
            return ctx.err(
                422,
                "validation_failed",
                "claim_token is required — claim the op before reporting",
                request,
                details={"field": "claim_token"},
            )

        fresh = store.finish_skill_op(
            op_id,
            organization_id=org_id,
            machine_id=op_machine,
            status=status,
            claim_token=claim_token,
            result=result if isinstance(result, dict) else {},
            error=error,
        )
        if fresh is None:
            cur = store.get_skill_op(op_id) or {}
            if str(cur.get("status") or "") in ("done", "failed"):
                return _op_json(cur)
            return ctx.err(
                409,
                "conflict",
                "skill op has not been claimed",
                request,
                details={"status": cur.get("status")},
            )
        ctx._audit(
            request,
            "skill_op_finished",
            organization_id=org_id,
            actor_type="connector",
            actor_id=scope.connector_id,
            details={
                "op_id": op_id,
                "op": fresh.get("op"),
                "machine_id": op_machine,
                "status": status,
            },
        )
        if fresh.get("op") == "read_skill_doc":
            # korean-content-v2: verify digests, redact, queue generation, drop the text.
            korean_generation.on_skill_doc_result(store, fresh)
            fresh = store.get_skill_op(op_id) or fresh
        return _op_json(fresh)

    # ---- 조직 경로 ------------------------------------------------------

    @app.get("/api/v1/skills")
    def list_local_skills(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        org_id = scope.org_id

        q = (request.query_params.get("q") or "").strip()[:200]
        source_id = (request.query_params.get("source") or "").strip()[:200]
        machine_id = (request.query_params.get("machine_id") or "").strip()[:128]
        enabled_raw = (request.query_params.get("enabled") or "").strip().lower()
        enabled: bool | None = None
        if enabled_raw in ("1", "true", "yes"):
            enabled = True
        elif enabled_raw in ("0", "false", "no"):
            enabled = False
        elif enabled_raw and enabled_raw != "all":
            return ctx.err(
                422,
                "validation_failed",
                "enabled must be one of true/false/all",
                request,
                details={"field": "enabled"},
            )

        owner_user_id, denied_owner = _skill_owner_filter(store, org_id, request, ctx)
        if denied_owner is not None:
            return denied_owner

        # q의 LIKE 와일드카드(%_)는 이스케이프하지 않는다 — 검색어가
        # 넓어지는 것 외 부작용이 없고 jobMate skills_list도 동일 동작.
        rows = store.list_skills(
            org_id,
            source_id=source_id or None,
            machine_id=machine_id or None,
            q=q or None,
            enabled=enabled,
            owner_user_id=owner_user_id,
            limit=1000,
        )
        items = [_skill_row_json(r) for r in rows]
        _attach_asset_matches(store, org_id, items)
        # skill-integrity-v2 — v1 카탈로그 차원 위에 상류 차원을 합성해
        # 최종 integrity와 upstream 블록을 만든다.
        skill_upstream.attach_upstream_integrity(store, org_id, items)
        skill_github_license.attach_github_licenses(store, items)
        inspection_svc.attach_inspection(store, org_id, items)
        korean_generation.attach_korean(store, org_id, items)

        # 소스 요약 — skill_sources 행 + (machine,source)별 집계.
        # 집계에만 있고 소스 행이 없는 과도기 데이터도 노출한다
        # (jobMate skills_list의 orphan source 병합과 동일 의미).
        counts = {
            (str(c.get("machine_id") or ""), str(c.get("source_id") or "")): c
            for c in store.skill_source_counts(
                org_id, owner_user_id=owner_user_id, machine_id=machine_id or None
            )
        }
        sources: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for s in store.list_skill_sources(
            org_id, machine_id=machine_id or None, owner_user_id=owner_user_id
        ):
            key = (str(s.get("machine_id") or ""), str(s.get("source_id") or ""))
            seen.add(key)
            c = counts.get(key, {})
            sources.append(
                {
                    "id": str(s.get("source_id") or ""),
                    "source_row_id": s.get("id"),
                    "path": s.get("path") or "",
                    "reachable": bool(s.get("reachable")),
                    "machine_id": key[0],
                    "machine_name": s.get("machine_name") or "",
                    "skill_count": int(c.get("skill_count") or 0),
                    "disabled_count": int(c.get("disabled_count") or 0),
                    "synced_at": s.get("synced_at"),
                }
            )
        for (m_id, s_id), c in counts.items():
            if (m_id, s_id) in seen:
                continue
            sources.append(
                {
                    "id": s_id,
                    "source_row_id": "",
                    "path": "",
                    "reachable": True,
                    "machine_id": m_id,
                    "machine_name": "",
                    "skill_count": int(c.get("skill_count") or 0),
                    "disabled_count": int(c.get("disabled_count") or 0),
                    "synced_at": None,
                }
            )

        ops_pending = store.count_pending_skill_ops(
            org_id, machine_id=machine_id or "", owner_user_id=owner_user_id
        )
        return {
            "sources": sources,
            "items": items,
            "ops_pending": ops_pending,
        }

    # ---- 조직 경로: 정적 검사 검토 큐 (skill-inspection-v1 r2) ----

    @app.get("/api/v1/skills/review-queue")
    def get_skill_review_queue(request: Request, machine_id: str = "") -> Any:
        """검토 필요 스킬 목록 — 읽기 전용. 파일 변경·op 생성 없음."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        machine_id = machine_id.strip()
        if len(machine_id) > 128:
            return ctx.err(
                422, "validation_failed", "machine_id too long", request,
                details={"field": "machine_id"},
            )
        if machine_id:
            machine = store.get_machine(machine_id)
            if not machine or machine.get("organization_id") != scope.org_id:
                return ctx.err(404, "not_found", "machine not found", request)
        limit = 2000
        rows = store.list_skills(scope.org_id, machine_id=machine_id or None, limit=limit)
        items = [_skill_row_json(r) for r in rows]
        inspection_svc.attach_inspection(store, scope.org_id, items)
        queue = [i for i in items if i["review"]["required"] and i["review"]["decision"] is None]
        queue.sort(key=inspection_svc.queue_sort_key)
        return {
            "items": queue,
            "count": len(queue),
            "truncated": len(rows) >= limit,
            "current_rule_set_version": RULE_SET_VERSION,
            "service_catalog_eligible": False,
        }

    @app.post("/api/v1/skills/review-decisions", status_code=201)
    async def create_skill_review_decision(request: Request) -> Any:
        """keep/dismiss 결정 기록 — 파일을 바꾸지 않는다(비활성화·삭제는 기존 ops).

        요청 값이 현재 행/검사 결과와 다르면 409 inspection_changed(CAS).
        같은 결합 키가 이미 있으면 200 + created=false(멱등, 첫 결정 유지)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        payload, err = _load_json_object(
            body, request, ctx, max_bytes=16 * 1024, what="review decision"
        )
        if err is not None:
            return err
        assert payload is not None
        body_obj: dict[str, Any] = payload

        def field(key: str, max_len: int) -> str | None:
            value = body_obj.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > max_len:
                return None
            return value.strip()

        values = {
            "machine_id": field("machine_id", 128),
            "source_id": field("source_id", 100),
            "name": field("name", 128),
            "package_sha256": field("package_sha256", 64),
            "rule_set_version": field("rule_set_version", 64),
            "decision": field("decision", 16),
        }
        for key, value in values.items():
            if value is None:
                return ctx.err(
                    422, "validation_failed", f"{key} is required", request,
                    details={"field": key},
                )
        if values["decision"] not in inspection_svc.DECISIONS:
            return ctx.err(
                422, "validation_failed", "decision must be keep or dismiss", request,
                details={"field": "decision"},
            )
        if not re.fullmatch(r"[0-9a-f]{64}", str(values["package_sha256"])):
            return ctx.err(
                422, "validation_failed", "package_sha256 must be 64 lowercase hex", request,
                details={"field": "package_sha256"},
            )
        machine_id = str(values["machine_id"])
        source_id = str(values["source_id"])
        name = str(values["name"])
        row = store.get_local_skill(
            scope.org_id, machine_id=machine_id, source_id=source_id, name=name
        )
        if row is None:
            return ctx.err(404, "not_found", "skill not found", request)
        items = [_skill_row_json(row)]
        inspection_svc.attach_inspection(store, scope.org_id, items)
        item = items[0]
        current_digest = str(item.get("package_sha256") or "")
        current_rule = str(item["inspection"].get("rule_set_version") or "")
        if not current_digest:
            return ctx.err(
                409, "digest_unavailable",
                "skill has no package identity; a decision cannot be bound", request,
            )
        if current_digest != values["package_sha256"] or current_rule != values["rule_set_version"]:
            return ctx.err(
                409, "inspection_changed", "skill content or inspection changed; reload", request,
                details={
                    "current_package_sha256": current_digest,
                    "current_rule_set_version": current_rule or None,
                },
            )
        if not item["review"]["required"]:
            return ctx.err(
                409, "review_not_required", "skill is not in the review queue", request
            )
        record, created = store.create_skill_inspection_decision(
            scope.org_id,
            machine_id=machine_id,
            source_id=source_id,
            name=name,
            package_sha256=current_digest,
            rule_set_version=current_rule,
            decision=str(values["decision"]),
            decided_by=principal_id(scope),
        )
        if created:
            ctx._audit(
                request,
                "skill_inspection_decision_created",
                organization_id=scope.org_id,
                actor_type=scope.kind,
                actor_id=principal_id(scope),
                details={
                    "decision_id": record.get("id"),
                    "machine_id": machine_id,
                    "source_id": source_id,
                    "name": name,
                    "package_sha256": current_digest,
                    "rule_set_version": current_rule,
                    "decision": values["decision"],
                    "reasons": item["review"]["reasons"],
                },
            )
        out = {"decision": inspection_svc.decision_json(record), "created": created}
        return out if created else JSONResponse(out, status_code=200)

    # ---- 조직 경로: 개인 설치 동의 (radar-install-v1 stage 4) ----

    @app.post("/api/v1/skills/personal-installs")
    async def post_personal_install_consent(request: Request) -> Any:
        """기기 소유자 본인의 개인 설치 동의(관리자 승인 대체, 이 경로 전용).

        viewer+ 조직 게이트 + exact-viewer 소유 머신. 서비스 내부의 소유자·
        소스·정적 검사(P2)·라이선스(P3)·현재값 CAS 검사는 그대로 유지한다."""
        store = request.app.state.store
        settings = getattr(request.app.state, "settings", None)
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        payload, err = _load_json_object(body, request, ctx, max_bytes=4 * 1024, what="request")
        if err is not None:
            return err
        assert payload is not None
        machine_id = str(payload.get("machine_id") or "").strip()[:128]
        if machine_id:
            denied = require_machine_in_org_scope(
                request, ctx, store, scope, [machine_id]
            )
            if denied is not None:
                return denied
        user_id = str(scope.user_id or "") if scope.kind == "session" else ""
        try:
            row = personal_install.create_consent(
                store, settings, organization_id=scope.org_id, user_id=user_id, payload=payload
            )
        except personal_install.ConsentError as e:
            return ctx.err(e.status, e.code, str(e), request, details=e.details or None)
        ctx._audit(
            request,
            "personal_install_consented",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "consent_id": row["id"],
                "machine_id": row["machine_id"],
                "skill_source_id": row["skill_source_id"],
                "asset_version_id": row["asset_version_id"],
                "package_sha256": row["package_sha256"],
                "scan_report_id": row["scan_report_id"],
                "risk": row["risk"],
                "license_state": row["license_state"],
            },
        )
        return JSONResponse(status_code=201, content=personal_install.consent_json(row))

    @app.get("/api/v1/skills/personal-installs/{consent_id}")
    def get_personal_install_consent(request: Request, consent_id: str) -> Any:
        """동의 상태 조회(viewer+, 같은 조직, 읽기 전용): valid | used | expired."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        row = store.get_personal_install_consent(consent_id[:64])
        if row is None or row.get("organization_id") != scope.org_id:
            return ctx.err(404, "not_found", "consent not found", request)
        out = personal_install.consent_json(row)
        out["install"] = personal_install.install_status(store, row)
        return out

    @app.get("/api/v1/skills/personal-installs")
    def list_personal_install_consents(request: Request) -> Any:
        """내 최근 개인 설치 동의·설치 상태(읽기 전용, 사용자 세션 본인 것만)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        if scope.kind != "session" or not scope.user_id:
            return {"items": []}
        items = []
        for row in store.list_personal_install_consents(scope.org_id, str(scope.user_id)):
            item = personal_install.consent_json(row)
            item["install"] = personal_install.install_status(store, row)
            items.append(item)
        return {"items": items}

    @app.post("/api/v1/skills/personal-installs/{consent_id}/operation")
    async def post_personal_install_operation(request: Request, consent_id: str) -> Any:
        """동의 → 설치 작업(awaiting_approval) + 동의 근거 승인 행(radar-install-v1 stage 5).

        동의한 사용자 본인만. 소유자·검사·해시·소스 재확인, 같은 이름 설치 시 409
        target_exists. 적용은 POST /operations/{id}/apply로 따로 요청한다."""
        store = request.app.state.store
        settings = getattr(request.app.state, "settings", None)
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        consent = store.get_personal_install_consent(consent_id[:64])
        if consent is not None and str(consent.get("organization_id") or "") == scope.org_id:
            denied = require_machine_in_org_scope(
                request,
                ctx,
                store,
                scope,
                [str(consent.get("machine_id") or "")],
            )
            if denied is not None:
                return denied
        user_id = str(scope.user_id or "") if scope.kind == "session" else ""
        try:
            result = personal_install.start_install(
                store, settings, organization_id=scope.org_id, user_id=user_id,
                consent_id=consent_id[:64],
            )
        except personal_install.ConsentError as e:
            return ctx.err(e.status, e.code, str(e), request, details=e.details or None)
        op, approval = result["operation"], result["approval"]
        ctx._audit(
            request,
            "personal_install_operation_created",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"consent_id": consent_id[:64], "operation_id": op["id"],
                     "approval_id": approval["id"]},
        )
        return JSONResponse(status_code=201, content={
            "consent_id": consent_id[:64],
            "operation_id": op["id"],
            "operation_status": op["status"],
            "plan_hash": op.get("plan_hash"),
            "expected_version": approval.get("expected_version"),
            "approval_id": approval["id"],
            "apply_url": f"/api/v1/operations/{op['id']}/apply",
        })

    # ---- 조직 경로: 로컬 스킬 한국어 설명·사용법 (korean-content-v2) ----

    @app.post("/api/v1/skills/korean-content/generate")
    async def post_skill_korean_generate(request: Request) -> Any:
        """SKILL.md 한국어 설명·사용법 생성 요청 — 서버 스위치 + 요청별 동의 필수.

        SKILL.md만 수집기 op(read_skill_doc)로 읽고, 비밀값을 가린 뒤 외부 모델로
        보낸다. 정적 검사 high/critical 정보 접근 발견이 있으면 거부한다."""
        store = request.app.state.store
        settings = getattr(request.app.state, "settings", None)
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        payload, err = _load_json_object(body, request, ctx, max_bytes=8 * 1024, what="request")
        if err is not None:
            return err
        assert payload is not None
        values: dict[str, str] = {}
        for key, limit in (("machine_id", 128), ("source_id", 100), ("name", 128),
                           ("package_sha256", 64)):
            value = payload.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                return ctx.err(
                    422, "validation_failed", f"{key} is required", request,
                    details={"field": key},
                )
            values[key] = value.strip()
        try:
            row, created = korean_generation.enqueue_local(
                store,
                settings,
                organization_id=scope.org_id,
                consent=payload.get("consent"),
                requested_by=principal_id(scope),
                **values,
            )
        except korean_generation.GenerationError as e:
            return ctx.err(e.status, e.code, str(e), request, details=e.details)
        out = {"created": created, "request": korean_generation.request_json(row)}
        if created:
            ctx._audit(
                request,
                "skill_korean_generation_requested",
                organization_id=scope.org_id,
                actor_type=scope.kind,
                actor_id=principal_id(scope),
                details={
                    "request_id": row.get("id"),
                    "machine_id": values["machine_id"],
                    "source_id": values["source_id"],
                    "name": values["name"],
                    "package_sha256": values["package_sha256"],
                    "read_op_id": row.get("read_op_id"),
                    "consent_external_model": True,
                },
            )
            return JSONResponse(status_code=202, content=out)
        return out

    @app.get("/api/v1/skills/korean-content")
    def get_skill_korean_content(
        request: Request, machine_id: str = "", source_id: str = "", name: str = ""
    ) -> Any:
        """로컬 스킬 한국어 콘텐츠 조회 — 저장된 결과만(모델 호출 없음)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        if (
            not machine_id or not source_id or not name
            or len(machine_id) > 128 or len(source_id) > 100 or len(name) > 128
        ):
            return ctx.err(
                422, "validation_failed", "machine_id, source_id and name are required", request
            )
        skill = store.get_local_skill(
            scope.org_id, machine_id=machine_id, source_id=source_id, name=name
        )
        if skill is None:
            return ctx.err(404, "not_found", "skill not found", request)
        settings = getattr(request.app.state, "settings", None)
        return {
            **korean_generation.local_content(store, scope.org_id, skill),
            "machine_id": machine_id,
            "source_id": source_id,
            "name": name,
            "private_generation_enabled": korean_generation.private_skills_allowed(settings),
            # 동의 다이얼로그가 전송 대상 모델 호스트를 표시할 수 있도록
            # 유효 엔드포인트의 host[:port]를 실어 보낸다(userinfo 제외).
            # 내부 모델 인프라 토폴로지이므로 생성 권한이 있는 operator 이상에게만
            # 노출한다 — viewer는 null을 받는다.
            "model_host": (
                korean_generation.model_host(settings) or None
            ) if scope.role == "operator" else None,
        }

    # ---- 조직 경로: op 생성·조회 ----
    # Mutation op은 exact-viewer machine owner에게만 연다. read_file 결과에는
    # 파일 본문이 실리고 recovery/backup 상태도 별도 정책으로 남아 있으므로
    # READ_OPS는 operator+를 유지한다(2026-12-10 결정 — skill-ops-authz-v1도 유지).

    @app.post("/api/v1/skills/chat-ops", status_code=201)
    @app.post("/api/v1/skills/ops", status_code=201)
    async def create_local_skill_op(request: Request) -> Any:
        store = request.app.state.store
        chat_action = request.url.path.endswith("/chat-ops")
        scope, denied = require_org(
            request, ctx, store, min_role="operator" if chat_action else "viewer"
        )
        if denied is not None:
            return denied
        assert scope is not None

        body = await request.body()
        # chat-ops만 멱등 — 같은 키의 재전송은 op를 다시 만들지 않는다.
        guard = None
        if chat_action:
            guard = IdempotencyGuard.begin(
                request,
                store,
                principal_id=principal_id(scope),
                route=f"{request.method} {request.url.path}",
                body=body,
            )
            if isinstance(guard, JSONResponse):
                return guard
            if guard.replay_response is not None:
                return guard.replay_response

        def fail(response: JSONResponse) -> JSONResponse:
            if guard is not None:
                guard.release()
            return response

        payload, err = _load_json_object(
            body, request, ctx, max_bytes=_SYNC_BODY_MAX_BYTES, what="skill op request"
        )
        if err is not None:
            return fail(err)
        assert payload is not None
        op = str(payload.get("op") or "").strip()[:64]
        machine_id = str(payload.get("machine_id") or "").strip()[:128]
        op_payload = payload.get("payload")

        denied = require_machine_in_org_scope(request, ctx, store, scope, [machine_id])
        if denied is not None:
            return fail(denied)
        machine = store.get_machine(machine_id) if machine_id else None
        if machine is None or str(machine.get("organization_id") or "") != scope.org_id:
            return fail(ctx.err(
                422,
                "validation_failed",
                "machine_id must reference a machine in this organization",
                request,
                details={"field": "machine_id"},
            ))
        if op in svc.READ_OPS and ROLE_RANK.get(scope.role, -1) < ROLE_RANK["operator"]:
            return fail(ctx.err(
                403,
                "forbidden",
                "requires operator role or higher",
                request,
            ))
        try:
            norm_payload = svc.validate_op_payload(op, op_payload)
        except svc.SkillValidationError as e:
            return fail(
                ctx.err(422, "validation_failed", str(e), request, details={"field": "payload"})
            )

        if chat_action:
            if op not in {"set_enabled", "uninstall"}:
                return fail(
                    ctx.err(422, "validation_failed", "unsupported chat operation", request)
                )
            selected = payload.get("selected")
            if not isinstance(selected, dict):
                return fail(ctx.err(422, "validation_failed", "selected target required", request))
            row_now = store.get_local_skill(scope.org_id, machine_id=machine_id,
                source_id=str(norm_payload.get("source_id") or ""),
                name=str(norm_payload.get("name") or ""))
            if (not row_now
                    or str(row_now.get("package_sha256") or "")
                    != str(selected.get("package_sha256") or "")
                    or bool(row_now.get("enabled")) != selected.get("enabled")):
                return fail(
                    ctx.err(409, "skill_changed", "skill changed; select it again", request)
                )

        if op in INSTALL_OPS:
            return fail(ctx.err(
                403,
                "skill_registration_blocked",
                "Skill service approval is required",
                request,
                details=registration_status(),
            ))
        row = store.create_skill_op(
            scope.org_id,
            machine_id=machine_id,
            op=op,
            payload=norm_payload,
            created_by=principal_id(scope),
        )
        ctx._audit(
            request,
            "skill_op_created",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "op_id": row.get("id"),
                "op": op,
                "machine_id": machine_id,
            },
        )
        item = _op_json(row, store=store)
        if ROLE_RANK.get(scope.role, -1) < ROLE_RANK["operator"]:
            item = _redact_skill_op_secrets(item)
        if guard is not None:
            guard.store_response(status=201, payload={"op": item}, resource_id=str(row["id"]))
        return {"op": item}

    @app.get("/api/v1/skills/op/{op_id}")
    def get_local_skill_op(request: Request, op_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        row = store.get_skill_op(op_id)
        if row is None or str(row.get("organization_id") or "") != scope.org_id:
            return ctx.err(404, "not_found", "skill op not found", request)
        # 폴링은 이력 표면이다 — 머신이 retire돼도 완료된 op의 상태는 읽을 수
        # 있어야 한다(history와 동일 근거). mutation 경로는 live-only를 유지.
        denied = require_machine_in_org_scope(
            request,
            ctx,
            store,
            scope,
            [str(row.get("machine_id") or "")],
            audit=False,
            include_retired=True,
        )
        if denied is not None:
            return denied
        item = _op_json(row, store=store)
        if ROLE_RANK.get(scope.role, -1) < ROLE_RANK["operator"]:
            item = _redact_skill_op_secrets(item)
        return {"op": item}
