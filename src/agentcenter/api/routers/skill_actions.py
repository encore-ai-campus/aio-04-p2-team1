"""skill_actions 라우터 — SkillRadar GitHub repo의 머신 측 스킬 액션.

commands(operations 프로토콜)는 operation_target UNIQUE·fencing·
write_grant가 필요한 무거운 채널이라 스킬 install/delete/scan 같은
단순 머신 명령에 맞지 않는다 — 이 라우터는 전용 경량 큐(skill_actions
테이블)를 쓴다. 커넥터는 자기 Bearer credential으로 pending을 폴링하고
claim→result로 보고한다(실행·파일시스템 접근은 전부 머신 측 책임).

사용자 경로(require_org):
- GET  /api/v1/radar/skill-targets — 액션을 받을 수 있는 머신 목록
  (유효 커넥터가 바인딩된 머신). viewer+.
- POST /api/v1/radar/repos/{full_name}/skill-actions — 액션 큐잉.
  operator+ + Idempotency-Key. body: {action: install|delete|scan,
  machine_id, commit_sha?}. skills_dir는 받지 않는다 — 설치 경로는
  커넥터 로컬 설정만 따른다(서버가 임의 절대경로를 머신에 지시하는
  것을 차단). commit_sha는 install에만 허용하는 4–40자 hex 핀.
  같은 (machine,repo,action) 활성 행이 있으면 409 — 부분 UNIQUE
  인덱스가 경합까지 원자 차단한다.
- GET  /api/v1/radar/skill-actions — 조직 액션 목록(repo/machine/status
  필터). viewer+.
- GET  /api/v1/radar/skill-actions/{action_id} — 단건 상세(result_json
  포함 — scan findings가 여기 실린다). viewer+.
- POST /api/v1/radar/skill-actions/{action_id}/cancel — queued만 취소.
  operator+ + Idempotency-Key.

커넥터 경로(connector Bearer credential 전용 — 조직 멤버는 403):
- GET  /api/v1/connectors/self/skill-actions — queued 액션 폴링.
- POST /api/v1/connectors/self/skill-actions/{action_id}/claim —
  queued→running CAS + claim_token(uuid4) 발급. 응답의 claim_token을
  result 보고에 그대로 echo해야 한다(fencing).
- POST /api/v1/connectors/self/skill-actions/{action_id}/result —
  {status: succeeded|failed, claim_token, result, error} 보고.
  claim_token이 저장값과 일치할 때만 running→종료 CAS가 성공한다 —
  stale 실행자·토큰 위조는 409. 재보고는 현재 상태를 그대로 반환한다
  (멱등). Idempotency-Key는 쓰지 않는다 — 재전송이 같은 종결 상태로
  수렴하기 때문(commands results와 달리 비밀 응답을 캐시할 필요가
  없다).
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services.skill_registration import registration_status
from ..deps import principal_id, require_machine_owner_or_operator, require_org
from ..idempotency import IdempotencyGuard
from ..pagination import parse_limit as _parse_limit

_ACTIONS = frozenset({"install", "delete", "scan"})
_STATUSES = frozenset({"queued", "running", "succeeded", "failed", "cancelled"})
# GitHub owner/repo 경로 — 세그먼트는 [A-Za-z0-9._-], '.' 단독·'..'·빈
# 세그먼트·선행 슬래시는 거부한다(머신 측에서도 동일 규칙으로 재검증).
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_REPO_MAX_LEN = 200
# install 대상 커밋 핀 — 4–40자 hex(short SHA도 허용).
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
# 머신 로컬 절대경로 판별 — '/'·'~'로 시작하거나 Windows 드라이브·
# UNC 형태(':\\' 포함)를 문자열. result details에 이런 값이 실리면
# 조직 viewer에게 로컬 경로가 노출되므로 basename만 남긴다.
_ABS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _valid_repo_name(name: str) -> bool:
    if not name or len(name) > _REPO_MAX_LEN or name.startswith("/") or name.endswith("/"):
        return False
    if "//" in name:
        return False
    segments = name.split("/")
    if len(segments) > 3:  # owner/repo(+선택적 깊이 여유는 두지 않는다)
        return False
    for seg in segments:
        if seg in (".", "..") or not _REPO_SEGMENT_RE.match(seg):
            return False
    return True


_DROP = object()


def _is_abs_path_str(v: str) -> bool:
    return v.startswith(("/", "~")) or ":\\" in v or bool(_ABS_PATH_RE.match(v))


def _path_basename(v: str) -> str:
    """절대경로 문자열에서 basename만 추출 — 구분자 정규화 후 마지막
    세그먼트. 루트('/')·드라이브 루트('C:\\')는 빈 문자열."""
    return v.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _sanitize_result_paths(value: Any) -> Any:
    """result details 재귀 sanitizer — 절대경로 문자열을 basename으로
    치환하고 basename이 비면 필드를 제거한다. 커넥터가 실수로 로컬
    절대경로(/Users/x/..., C:\\..., ~)를 보고해도 조직 viewer API에
    노출되지 않게 한다."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            sv = _sanitize_result_paths(v)
            if sv is not _DROP:
                out[k] = sv
        return out
    if isinstance(value, list):
        return [sv for sv in (_sanitize_result_paths(v) for v in value) if sv is not _DROP]
    if isinstance(value, str) and _is_abs_path_str(value):
        base = _path_basename(value)
        return base if base else _DROP
    return value


def _action_json(
    row: dict[str, Any], *, detail: bool = False, include_claim_token: bool = False
) -> dict[str, Any]:
    try:
        params = json.loads(row.get("params_json") or "{}")
    except json.JSONDecodeError:
        params = {}
    if not isinstance(params, dict):
        params = {}
    out: dict[str, Any] = {
        "id": row.get("id"),
        "repo_full_name": row.get("repo_full_name"),
        "action": row.get("action"),
        "machine_id": row.get("machine_id"),
        "connector_id": row.get("connector_id"),
        "params": params,
        "status": row.get("status"),
        "error": row.get("error") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "claimed_at": row.get("claimed_at"),
        "finished_at": row.get("finished_at"),
    }
    # fencing 토큰은 커넥터 전용 응답에만 포함 — 조직 viewer 응답에는
    # 노출하지 않는다(커넥터 credential 없이 토큰만으로는 아무것도 못 한다).
    if include_claim_token:
        out["claim_token"] = row.get("claim_token") or ""
    if detail:
        try:
            out["result"] = json.loads(row.get("result_json") or "{}")
        except json.JSONDecodeError:
            out["result"] = {}
    return out


def _connector_caller(
    request: Request, ctx: Any, store: Any
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """커넥터 credential 전용 해석 — 조직 멤버 세션은 인정하지 않는다.
    커넥터 전용 큐이므로 viewer/operator도 pending을 읽을 수 없다."""
    conn = ctx._connector_credential(request)
    if conn is None:
        return None, ctx.err(401, "unauthorized", "connector credential required", request)
    if conn.get("revoked_at"):
        return None, ctx.err(401, "unauthorized", "connector credential revoked", request)
    if not str(conn.get("organization_id") or "") or not str(conn.get("id") or ""):
        return None, ctx.err(403, "forbidden", "no organization context", request)
    return conn, None


def register(app: FastAPI, ctx: Any) -> None:
    # ---- 사용자 경로 ----------------------------------------------------

    @app.get("/api/v1/radar/skill-targets")
    def skill_targets(request: Request) -> Any:
        """스킬 액션 수신 가능 머신 — 유효 커넥터가 바인딩된 머신 목록."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        items: list[dict[str, Any]] = []
        for conn in store.list_active_connectors(scope.org_id):
            machine = store.get_machine(str(conn.get("machine_id") or ""))
            if machine is None or str(machine.get("organization_id") or "") != scope.org_id:
                continue
            items.append(
                {
                    "machine_id": str(conn.get("machine_id") or ""),
                    "connector_id": str(conn.get("id") or ""),
                    "name": str(machine.get("name") or ""),
                    "os": str(machine.get("os") or ""),
                    "last_seen_at": conn.get("last_seen_at"),
                }
            )
        return {"items": items}

    @app.post("/api/v1/radar/repos/{full_name:path}/skill-actions", status_code=201)
    async def create_skill_action(request: Request, full_name: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        if not _valid_repo_name(full_name):
            return ctx.err(422, "validation_failed", "invalid repo name", request)
        # radar에 수집된 저장소만 액션 대상 — UI가 radar 카드에서만 호출한다.
        if store.radar_repo_latest(full_name) is None:
            return ctx.err(404, "not_found", "repo not found in radar", request)
        body = await request.body()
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
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        if not isinstance(payload, dict):
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        action = str(payload.get("action") or "").strip()
        if action not in _ACTIONS:
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                f"action must be one of {sorted(_ACTIONS)}",
                request,
                details={"field": "action"},
            )
        machine_id = str(payload.get("machine_id") or "").strip()
        if not machine_id or len(machine_id) > 128:
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "machine_id is required",
                request,
                details={"field": "machine_id"},
            )
        denied = require_machine_owner_or_operator(request, ctx, store, scope, [machine_id])
        if denied is not None:
            guard.release()
            return denied
        machine = store.get_machine(machine_id)
        if machine is None or str(machine.get("organization_id") or "") != scope.org_id:
            guard.release()
            return ctx.err(404, "not_found", "machine not found", request)
        # 머신의 유효 커넥터 — 재등록 이력이 있으면 최신 비철회 행.
        connector_id = ""
        for conn in store.list_connectors_for_machine(scope.org_id, machine_id):
            if not conn.get("revoked_at"):
                connector_id = str(conn.get("id") or "")
                break
        if not connector_id:
            guard.release()
            return ctx.err(
                409,
                "no_connector",
                "machine has no active connector to run skill actions",
                request,
            )
        # skills_dir는 더 이상 받지 않는다 — 설치 경로는 커넥터 로컬
        # 설정만 따른다. 비어있지 않은 값이 오면 구버전 클라이언트이거나
        # 경로 주입 시도이므로 거부한다.
        skills_dir_raw = payload.get("skills_dir")
        if skills_dir_raw not in (None, ""):
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "skills_dir is no longer supported; the connector uses its local skills directory",
                request,
                details={"field": "skills_dir"},
            )
        # commit_sha — install 전용 커밋 핀. params_json으로 저장돼
        # 커넥터에게 전달된다.
        commit_sha_raw = payload.get("commit_sha")
        commit_sha = ""
        if commit_sha_raw not in (None, ""):
            if action != "install":
                guard.release()
                return ctx.err(
                    422,
                    "validation_failed",
                    "commit_sha is only valid for install actions",
                    request,
                    details={"field": "commit_sha"},
                )
            if not isinstance(commit_sha_raw, str) or not _COMMIT_SHA_RE.match(
                commit_sha_raw.strip()
            ):
                guard.release()
                return ctx.err(
                    422,
                    "validation_failed",
                    "commit_sha must be a 4-40 character hex string",
                    request,
                    details={"field": "commit_sha"},
                )
            commit_sha = commit_sha_raw.strip().lower()
        params = {"commit_sha": commit_sha} if commit_sha else {}
        if action == "install":
            guard.release()
            return ctx.err(
                403, "skill_registration_blocked", "Skill service approval is required", request,
                details=registration_status(),
            )
        dup = store.find_active_skill_action(machine_id, full_name, action)
        if dup is not None:
            guard.release()
            return ctx.err(
                409,
                "conflict",
                "an identical skill action is already queued or running",
                request,
                details={"action_id": dup.get("id"), "status": dup.get("status")},
            )
        row = store.create_skill_action(
            scope.org_id,
            connector_id=connector_id,
            machine_id=machine_id,
            repo_full_name=full_name,
            action=action,
            params=params,
            created_by=principal_id(scope),
        )
        if row is None:
            # 사전체크 통과 후 경합 — 부분 UNIQUE 인덱스가 막았다.
            guard.release()
            return ctx.err(
                409,
                "conflict",
                "an identical skill action is already queued or running",
                request,
            )
        ctx._audit(
            request,
            "skill_action_created",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "action_id": row.get("id"),
                "repo_full_name": full_name,
                "action": action,
                "machine_id": machine_id,
                "connector_id": connector_id,
            },
        )
        resp = _action_json(row)
        guard.store_response(status=201, payload=resp, resource_id=str(row["id"]))
        return JSONResponse(status_code=201, content=resp)

    @app.get("/api/v1/radar/skill-actions")
    def list_skill_actions(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err
        repo = (request.query_params.get("repo_full_name") or "").strip()[:_REPO_MAX_LEN]
        machine_id = (request.query_params.get("machine_id") or "").strip()[:128]
        status = (request.query_params.get("status") or "").strip()
        if status and status not in _STATUSES:
            return ctx.err(
                422,
                "validation_failed",
                f"status must be one of {sorted(_STATUSES)}",
                request,
                details={"field": "status"},
            )
        rows = store.list_skill_actions(
            scope.org_id,
            repo_full_name=repo,
            machine_id=machine_id,
            status=status,
            limit=limit,
        )
        return {"items": [_action_json(r) for r in rows]}

    @app.get("/api/v1/radar/skill-actions/{action_id}")
    def get_skill_action(request: Request, action_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        row = store.get_skill_action(action_id)
        if row is None or str(row.get("organization_id") or "") != scope.org_id:
            return ctx.err(404, "not_found", "skill action not found", request)
        return _action_json(row, detail=True)

    @app.post("/api/v1/radar/skill-actions/{action_id}/cancel")
    async def cancel_skill_action(request: Request, action_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        row = store.get_skill_action(action_id)
        if row is None or str(row.get("organization_id") or "") != scope.org_id:
            return ctx.err(404, "not_found", "skill action not found", request)
        denied = require_machine_owner_or_operator(
            request,
            ctx,
            store,
            scope,
            [str(row.get("machine_id") or "")],
        )
        if denied is not None:
            return denied
        body = await request.body()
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
        fresh = store.cancel_skill_action(action_id, organization_id=scope.org_id)
        if fresh is None:
            guard.release()
            cur = store.get_skill_action(action_id) or {}
            return ctx.err(
                409,
                "conflict",
                "skill action is not queued",
                request,
                details={"status": cur.get("status")},
            )
        ctx._audit(
            request,
            "skill_action_cancelled",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"action_id": action_id, "repo_full_name": row.get("repo_full_name")},
        )
        resp = _action_json(fresh)
        guard.store_response(status=200, payload=resp, resource_id=action_id)
        return resp

    # ---- 커넥터 경로 ------------------------------------------------------

    @app.get("/api/v1/connectors/self/skill-actions")
    def connector_pending_skill_actions(request: Request) -> Any:
        store = request.app.state.store
        conn, denied = _connector_caller(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None
        machine_id = str(conn.get("machine_id") or "")
        # 실행 머신이 죽어 running에 갇힌 액션 회수 — 폴링 시점에
        # claimed_at 임계(30분) 초과 행을 queued로 되돌린다.
        store.requeue_stale_skill_actions(
            str(conn["organization_id"]), machine_id, older_than_seconds=1800
        )
        # 큐는 머신 스코프 — 커넥터 재등록·교체와 무관하게 그대로 따라온다.
        rows = store.list_pending_skill_actions(str(conn["organization_id"]), machine_id)
        # claim_token 필드는 계약상 항상 포함 — queued 행은 아직 토큰이
        # 없으므로 ""이고, 실제 토큰은 claim 응답이 발급한다.
        return {"items": [_action_json(r, include_claim_token=True) for r in rows]}

    @app.post("/api/v1/connectors/self/skill-actions/{action_id}/claim")
    def connector_claim_skill_action(request: Request, action_id: str) -> Any:
        store = request.app.state.store
        conn, denied = _connector_caller(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None
        org_id = str(conn["organization_id"])
        connector_id = str(conn["id"])
        machine_id = str(conn.get("machine_id") or "")
        row = store.get_skill_action(action_id)
        if (row is not None and str(row.get("organization_id") or "") == org_id
                and str(row.get("machine_id") or "") == machine_id
                and row.get("action") == "install"):
            return ctx.err(
                403, "skill_registration_blocked", "Skill service approval is required", request,
                details=registration_status(),
            )
        claimed = store.claim_skill_action(
            action_id, organization_id=org_id, machine_id=machine_id, connector_id=connector_id
        )
        if claimed is None:
            row = store.get_skill_action(action_id)
            if row is None or str(row.get("organization_id") or "") != org_id:
                return ctx.err(404, "not_found", "skill action not found", request)
            if str(row.get("machine_id") or "") != machine_id:
                return ctx.err(404, "not_found", "skill action not found", request)
            return ctx.err(
                409,
                "conflict",
                "skill action is not queued",
                request,
                details={"status": row.get("status")},
            )
        ctx._audit(
            request,
            "skill_action_claimed",
            organization_id=org_id,
            actor_type="connector",
            actor_id=connector_id,
            details={
                "action_id": action_id,
                "repo_full_name": claimed.get("repo_full_name"),
                "action": claimed.get("action"),
            },
        )
        # claim_token은 이 응답으로만 유효하게 전달된다 — 커넥터는 result
        # 보고 시 이 값을 그대로 echo해야 한다.
        return _action_json(claimed, include_claim_token=True)

    @app.post("/api/v1/connectors/self/skill-actions/{action_id}/result")
    async def connector_skill_action_result(request: Request, action_id: str) -> Any:
        store = request.app.state.store
        conn, denied = _connector_caller(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None
        org_id = str(conn["organization_id"])
        connector_id = str(conn["id"])
        try:
            payload = json.loads((await request.body()).decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        if not isinstance(payload, dict):
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        status = str(payload.get("status") or "").strip()
        if status not in ("succeeded", "failed"):
            return ctx.err(
                422,
                "validation_failed",
                "status must be succeeded or failed",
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
        claim_token = str(payload.get("claim_token") or "").strip()
        if not claim_token or len(claim_token) > 128:
            return ctx.err(
                422,
                "validation_failed",
                "claim_token is required",
                request,
                details={"field": "claim_token"},
            )
        row = store.get_skill_action(action_id)
        if row is None or str(row.get("organization_id") or "") != org_id:
            return ctx.err(404, "not_found", "skill action not found", request)
        if str(row.get("connector_id") or "") != connector_id:
            return ctx.err(404, "not_found", "skill action not found", request)
        # fencing — 저장된 claim_token과 불일치하면 어떤 상태 전이도
        # 허용하지 않는다(stale 실행자·토큰 위조 차단).
        if str(row.get("claim_token") or "") != claim_token:
            return ctx.err(
                409,
                "conflict",
                "claim_token does not match the current claim",
                request,
                details={"status": row.get("status")},
            )
        # result details의 절대경로는 basename으로 정규화 — 머신 로컬
        # 경로가 조직 viewer에게 노출되는 것을 막는다.
        clean_result = _sanitize_result_paths(result if isinstance(result, dict) else {})
        fresh = store.finish_skill_action(
            action_id,
            organization_id=org_id,
            connector_id=connector_id,
            claim_token=claim_token,
            status=status,
            result=clean_result if isinstance(clean_result, dict) else {},
            error=error,
        )
        if fresh is None:
            # 이미 종료됐거나 claim되지 않은 상태 — 현재 상태를 그대로
            # 반환해 재전송을 멱등으로 수렴시킨다.
            cur = store.get_skill_action(action_id) or {}
            if cur.get("status") in ("succeeded", "failed", "cancelled"):
                return _action_json(cur, detail=True, include_claim_token=True)
            return ctx.err(
                409,
                "conflict",
                "skill action has not been claimed",
                request,
                details={"status": cur.get("status")},
            )
        ctx._audit(
            request,
            "skill_action_finished",
            organization_id=org_id,
            actor_type="connector",
            actor_id=connector_id,
            details={
                "action_id": action_id,
                "repo_full_name": fresh.get("repo_full_name"),
                "action": fresh.get("action"),
                "status": status,
            },
        )
        return _action_json(fresh, detail=True, include_claim_token=True)
