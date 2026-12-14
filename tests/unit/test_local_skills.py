"""local_skills 단위 테스트 — spec 010 US1 서버 경로.

POST /api/v1/connectors/self/skills/sync(스킬 인벤토리 push),
GET /api/v1/connectors/self/skill-ops/pending + POST result(op 큐),
GET /api/v1/skills(조직 스코프 조회)를 검증한다.
"""

from __future__ import annotations

import secrets

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store

SYNC_URL = "/api/v1/connectors/self/skills/sync"
PENDING_URL = "/api/v1/connectors/self/skill-ops/pending"
SKILLS_URL = "/api/v1/skills"


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    yield store, app
    store.close()


def _seed(store: Store):
    """org + operator/viewer 세션 + 머신 + 커넥터 credential."""
    org = store.create_organization("SkillOrg")
    oid = str(org["id"])
    op_user = store.upsert_oidc_user(
        "https://idp.test", "sk-op", display_name="op", email="sk-op@example.com"
    )
    store.ensure_membership(oid, str(op_user["id"]), role="operator")
    op_token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(op_user["id"], hash_token(op_token), org_id=oid)

    viewer = store.upsert_oidc_user(
        "https://idp.test", "sk-viewer", display_name="vw", email="sk-vw@example.com"
    )
    store.ensure_membership(oid, str(viewer["id"]), role="viewer")
    vw_token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(viewer["id"], hash_token(vw_token), org_id=oid)

    machine = store.create_machine(oid, "studio-mac", os="macos")
    mid = str(machine["id"])
    cred = "conn-skills-" + secrets.token_urlsafe(16)
    conn = store.create_connector(oid, mid, hash_token(cred))
    cid = str(conn["id"])
    return oid, mid, cid, cred, op_token, vw_token


def _bearer(cred: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {cred}"}


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


def _skill(name: str, **over) -> dict:
    row = {
        "name": name,
        "relpath": name,
        "enabled": True,
        "description": f"{name} 스킬",
        "version": "1.0.0",
        "allowed_tools": ["read", "write"],
        "frontmatter": {"tags": ["test"]},
        "file_count": 3,
        "size_bytes": 1024,
        "mtime": "2026-01-01T00:00:00Z",
        "has_skill_md": True,
        "parse_error": "",
    }
    row.update(over)
    return row


def _sync_body(*sources: dict) -> dict:
    return {"sources": list(sources)}


def _source(source_id: str, skills: list[dict], **over) -> dict:
    src = {"id": source_id, "path": f"~/.agents/skills/{source_id}", "reachable": True}
    src.update(over)
    src["skills"] = skills
    return src


def _sync(c: TestClient, cred: str, body: dict):
    return c.post(SYNC_URL, json=body, headers=_bearer(cred))


# ---------------- sync ----------------


def test_sync_happy_path_and_stale_cleanup(api_env) -> None:
    store, app = api_env
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    with TestClient(app) as c:
        body = _sync_body(
            _source("claude", [_skill("alpha"), _skill("beta")]),
            _source("codex", [_skill("gamma")]),
        )
        r = _sync(c, cred, body)
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "sources": 2, "skills": 3}

        # 두 번째 sync — beta 제거, delta 추가 → stale beta 삭제.
        body2 = _sync_body(
            _source("claude", [_skill("alpha"), _skill("delta")]),
            _source("codex", [_skill("gamma")]),
        )
        assert _sync(c, cred, body2).status_code == 200

        rows = store.list_skills(oid)
        names = sorted(r["name"] for r in rows)
        assert names == ["alpha", "delta", "gamma"]
        srcs = store.list_skill_sources(oid)
        assert {s["source_id"] for s in srcs} == {"claude", "codex"}
        assert all(s["machine_id"] == mid for s in srcs)
        counts = {(c2["machine_id"], c2["source_id"]): c2 for c2 in store.skill_source_counts(oid)}
        assert counts[(mid, "claude")]["skill_count"] == 2


def test_sync_whitelist_drops_skill_md_and_unknown_fields(api_env) -> None:
    store, app = api_env
    oid, _mid, _cid, cred, _op, _vw = _seed(store)
    raw = _skill(
        "alpha",
        skill_md="# 원문 " + "x" * 1000,  # 화이트리스트 밖 — 버려져야 한다
        evil_field="drop-me",
        description="d" * 5000,  # 2000자로 클램프
        relpath="../escape",  # unsafe → 빈 문자열
        file_count=-5,  # 음수 → 0
        enabled="yes",  # 비bool → 기본 True
    )
    raw["name"] = "n" * 300  # 128자로 클램프 — _skill 시그니처 충돌 회피
    with TestClient(app) as c:
        r = _sync(c, cred, _sync_body(_source("claude", [raw])))
        assert r.status_code == 200, r.text
        rows = store.list_skills(oid)
        assert len(rows) == 1
        row = rows[0]
        assert len(row["name"]) == 128
        assert len(row["description"]) == 2000
        assert row["relpath"] == ""
        assert row["file_count"] == 0
        assert row["enabled"] == 1
        # skill_md 원문·알 수 없는 키는 어떤 컬럼에도 저장되지 않는다.
        assert "skill_md" not in row
        assert "evil_field" not in row
        # 저장된 컬럼 전체에 원문 문자열이 없다.
        assert not any("x" * 500 in str(v) for v in row.values())


def test_sync_license_is_stored_and_clamped(api_env) -> None:
    """frontmatter license는 저장·갱신되고, 64자 초과는 절단된다 — 없으면 ''."""
    store, app = api_env
    oid, _mid, _cid, cred, _op, _vw = _seed(store)
    with TestClient(app) as c:
        r = _sync(c, cred, _sync_body(_source("claude", [
            _skill("licensed", license="MIT"),
            _skill("long-license", license="L" * 100),
            _skill("unlicensed"),
        ])))
        assert r.status_code == 200, r.text
        rows = {row["name"]: row for row in store.list_skills(oid)}
        assert rows["licensed"]["license"] == "MIT"
        assert rows["long-license"]["license"] == "L" * 64
        assert rows["unlicensed"]["license"] == ""
        # 재 sync 시 license 변경이 반영된다(upsert).
        r = _sync(c, cred, _sync_body(_source("claude", [
            _skill("licensed", license="Apache-2.0"),
        ])))
        assert r.status_code == 200, r.text
        rows = {row["name"]: row for row in store.list_skills(oid)}
        assert rows["licensed"]["license"] == "Apache-2.0"


def test_sync_disabled_relpath_forces_enabled_false(api_env) -> None:
    """relpath가 `.disabled/` 아래면 커넥터의 enabled 보고와 무관하게
    enabled=0으로 저장한다 — 비활성 스킬은 파일시스템 위치가 유일한 진실이다.

    운영 결함: `.disabled/apk-redteam-pipeline`인데 enabled=1인 행 —
    서버가 커넥터 보고 enabled를 맹신하고 relpath를 교차 검증하지 않았다."""
    store, app = api_env
    oid, _mid, _cid, cred, _op, _vw = _seed(store)
    with TestClient(app) as c:
        # enabled=True로 보고돼도 relpath가 .disabled/ 아래면 비활성이어야 한다.
        raw = _skill("apk-redteam-pipeline", relpath=".disabled/apk-redteam-pipeline", enabled=True)
        r = _sync(c, cred, _sync_body(_source("claude", [raw])))
        assert r.status_code == 200, r.text
        rows = store.list_skills(oid)
        assert len(rows) == 1
        assert rows[0]["relpath"] == ".disabled/apk-redteam-pipeline"
        assert rows[0]["enabled"] == 0
        # 최상위 relpath는 enabled 보고를 그대로 신뢰한다(기존 계약 유지).
        raw2 = _skill("alpha", relpath="alpha", enabled=True)
        raw3 = _skill("beta", relpath="beta", enabled=False)
        r = _sync(c, cred, _sync_body(_source("claude", [
            _skill("apk-redteam-pipeline", relpath=".disabled/apk-redteam-pipeline", enabled=False),
            raw2, raw3,
        ])))
        assert r.status_code == 200, r.text
        rows = {row["name"]: row for row in store.list_skills(oid)}
        assert rows["alpha"]["enabled"] == 1
        assert rows["beta"]["enabled"] == 0



def test_sync_source_and_skill_limits(api_env) -> None:
    store, app = api_env
    _oid, _mid, _cid, cred, _op, _vw = _seed(store)
    with TestClient(app) as c:
        too_many_sources = _sync_body(*[_source(f"s{i}", []) for i in range(17)])
        r = _sync(c, cred, too_many_sources)
        assert r.status_code == 422
        too_many_skills = _sync_body(_source("claude", [_skill(f"s{i}") for i in range(2001)]))
        r2 = _sync(c, cred, too_many_skills)
        assert r2.status_code == 422
        bad_shape = _sync(c, cred, {"sources": "nope"})
        assert bad_shape.status_code == 422


def test_sync_body_size_limit(api_env) -> None:
    store, app = api_env
    _oid, _mid, _cid, cred, _op, _vw = _seed(store)
    with TestClient(app) as c:
        big = _sync_body(_source("claude", [_skill("a", description="x" * (2 * 1024 * 1024))]))
        r = _sync(c, cred, big)
        assert r.status_code == 413


def test_sync_requires_connector_credential(api_env) -> None:
    store, app = api_env
    _oid, _mid, _cid, cred, op_token, _vw = _seed(store)
    body = _sync_body(_source("claude", [_skill("alpha")]))
    with TestClient(app) as c:
        assert c.post(SYNC_URL, json=body).status_code == 401
        # 조직 세션 쿠키는 커넥터 전용 엔드포인트에서 거부.
        r = c.post(SYNC_URL, json=body, headers=_cookie(op_token))
        assert r.status_code == 401
        # 잘못된 Bearer → 401, 유효 credential → 200.
        assert c.post(SYNC_URL, json=body, headers=_bearer("bogus")).status_code == 401
        assert _sync(c, cred, body).status_code == 200


def test_sync_empty_source_clears_skills(api_env) -> None:
    """skills:[] sync는 해당 소스의 기존 행을 전부 stale로 정리한다."""
    store, app = api_env
    oid, _mid, _cid, cred, _op, _vw = _seed(store)
    with TestClient(app) as c:
        assert _sync(c, cred, _sync_body(_source("claude", [_skill("a")]))).status_code == 200
        assert _sync(c, cred, _sync_body(_source("claude", []))).status_code == 200
        assert store.list_skills(oid) == []
        # 소스 행 자체는 reachable 표시와 함께 남는다.
        srcs = store.list_skill_sources(oid)
        assert len(srcs) == 1 and srcs[0]["source_id"] == "claude"


# ---------------- skill ops 큐 ----------------


def test_ui_session_reads_collector_inventory_without_creating_operations(api_env) -> None:
    """UI deployment contract: own temporary DB, real routes and session auth, no FS operation."""
    store, app = api_env
    oid, mid, _cid, cred, token, _viewer = _seed(store)
    with TestClient(app) as client:
        response = _sync(client, cred, _sync_body(_source("claude", [_skill("session-ui-skill")])))
        assert response.status_code == 200
        listing = client.get(SKILLS_URL, headers=_cookie(token))
        assert listing.status_code == 200
        data = listing.json()
        assert data["items"][0]["name"] == "session-ui-skill"
        assert data["items"][0]["machine_id"] == mid
        assert data["sources"][0]["id"] == "claude"
        assert data["sources"][0]["reachable"] is True
        assert data["sources"][0]["machine_id"] == mid
        assert data["ops_pending"] == 0
        history = client.get(
            "/api/v1/skills/history", params={"machine_id": mid}, headers=_cookie(token)
        )
        assert history.status_code == 200
        assert history.json()["items"] == []
        assert store.count_pending_skill_ops(oid, machine_id=mid) == 0
        assert store.list_skill_op_history(oid, machine_id=mid) == []
    with TestClient(app) as unauthenticated:
        assert unauthenticated.get(SKILLS_URL).status_code == 401


def test_ui_radar_session_reads_stored_content_without_generation_or_operations(api_env) -> None:
    from datetime import datetime

    store, app = api_env
    oid, mid, _cid, _cred, token, _viewer = _seed(store)
    from radar_gate_helpers import connect_seeded

    connect_seeded(store, oid)
    snapshot = store.save_radar_snapshot("claude", datetime.now().strftime("%Y-%m-%d"), {})
    store.add_radar_item(snapshot, {"repo_full_name": "contract/ui-skill", "rank": 1,
        "description": "저장된 검증 문서", "taxonomy": "skills", "license": "MIT",
        "readme_excerpt": "# 저장된 원문", "summary_status": "ok",
        "summary_ko": "저장된 요약 첫째입니다.\n저장된 요약 둘째입니다.\n저장된 요약 셋째입니다.",
        "summary_en": "First summary.\nSecond summary.\nThird summary.",
        "summary_zh": "第一。\n第二。\n第三。"})
    with TestClient(app) as client:
        headers = _cookie(token)
        detail = client.get("/api/v1/radar/repo/contract%2Fui-skill", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["item"]["repo_full_name"] == "contract/ui-skill"
        content = client.get(
            "/api/v1/radar/korean-content", params={"repo": "contract/ui-skill"}, headers=headers
        )
        assert content.status_code == 200
        data = content.json()
        assert data["summary_ko"][0] == "저장된 요약 첫째입니다."
        assert data["external_api_called"] is False
        assert data["model_execution"] is False
        assert data["service_catalog_eligible"] is False
        assert client.get("/api/v1/radar/skill-targets", headers=headers).status_code == 200
        assert store.list_skill_op_history(oid, machine_id=mid) == []


def _create_op(store: Store, oid: str, mid: str, op: str = "set_enabled", **payload) -> dict:
    body = {"source_id": "claude", "name": "alpha", **payload}
    return store.create_skill_op(oid, machine_id=mid, op=op, payload=body, created_by="test")


def test_completion_waits_for_inventory_and_running_is_pending(api_env) -> None:
    store, app = api_env
    oid, mid, _cid, cred, token, _vw = _seed(store)
    op = _create_op(store, oid, mid, enabled=False)
    op_id = op["id"]
    with TestClient(app) as c:
        detail_url = f"/api/v1/skills/op/{op_id}"
        queued = c.get(detail_url, headers=_cookie(token)).json()["op"]
        assert queued["completed"] is False and queued["completion_state"] == "queued"
        claim = c.post(f"/api/v1/connectors/self/skill-ops/{op_id}/claim",
                       json={}, headers=_bearer(cred)).json()
        assert store.count_pending_skill_ops(oid, machine_id=mid) == 1
        result = c.post(f"/api/v1/connectors/self/skill-ops/{op_id}/result",
                        json={"status": "done", "claim_token": claim["claim_token"],
                              "result": {"inventory_sync": {"state": "pending"}}},
                        headers=_bearer(cred))
        assert result.status_code == 200
        done = c.get(detail_url, headers=_cookie(token)).json()["op"]
        assert done["status"] == "done" and done["completed"] is False
        assert done["completion_state"] == "awaiting_inventory"
        assert store.count_pending_skill_ops(oid, machine_id=mid) == 0
        assert _sync(c, cred, _sync_body(
            _source("claude", [_skill("alpha", enabled=False)])
        )).status_code == 200
        observed = c.get(detail_url, headers=_cookie(token)).json()["op"]
        assert observed["completed"] is True and observed["inventory_state"] == "synced"
        assert store.list_skills(oid)[0]["enabled"] == 0


def test_backup_restore_validation_and_permissions(api_env) -> None:
    _store, app = api_env
    _oid, mid, _cid, _cred, token, viewer = _seed(_store)
    with TestClient(app) as c:
        for op, payload in (
            ("backup", {"source_id": "claude", "name": "alpha"}),
            ("list_backups", {"source_id": "claude"}),
            ("restore", {"source_id": "claude", "backup_id": "a" * 32, "confirmed": True}),
        ):
            body = {"op": op, "machine_id": mid, "payload": payload}
            viewer_status = c.post("/api/v1/skills/ops", json=body,
                                   headers=_cookie(viewer)).status_code
            if op in ("backup", "restore"):
                # skill-ops-authz-v2 — mutation op은 멤버십만 있으면 허용된다.
                assert viewer_status == 201, (op, viewer_status)
            else:
                # list_backups는 read op — 내용 프라이버시 결정(2026-12-10)으로 operator 전용 유지.
                assert viewer_status == 403, (op, viewer_status)
            r = c.post("/api/v1/skills/ops", json=body, headers=_cookie(token))
            assert r.status_code == 201, r.text
            assert r.json()["op"]["completed"] is False
        for payload in (
            {"source_id": "claude", "backup_id": "../outside", "confirmed": True},
            {"source_id": "claude", "backup_id": "a" * 32, "confirmed": "true"},
            {"source_id": "claude", "backup_id": "a" * 32},
        ):
            r = c.post("/api/v1/skills/ops", json={"op": "restore", "machine_id": mid,
                                                  "payload": payload}, headers=_cookie(token))
            assert r.status_code == 422


def test_ops_pending_claim_result_cas(api_env) -> None:
    store, app = api_env
    oid, mid, cid, cred, _op, _vw = _seed(store)
    op = _create_op(store, oid, mid, enabled=True)
    op_id = str(op["id"])
    claim_url = f"/api/v1/connectors/self/skill-ops/{op_id}/claim"
    result_url = f"/api/v1/connectors/self/skill-ops/{op_id}/result"

    with TestClient(app) as c:
        # pending 폴링 — payload가 파싱돼 내려온다.
        r = c.get(PENDING_URL, headers=_bearer(cred))
        assert r.status_code == 200, r.text
        ops = r.json()["ops"]
        assert len(ops) == 1
        assert ops[0]["id"] == op_id
        assert ops[0]["op"] == "set_enabled"
        assert ops[0]["payload"]["name"] == "alpha"
        assert ops[0]["status"] == "queued"

        # 미claim result 보고 → 409 (실행 전 선점 필수).
        r0 = c.post(result_url, json={"status": "done"}, headers=_bearer(cred))
        assert r0.status_code == 409

        # claim — queued→running CAS + claim_token 발급.
        r_claim = c.post(claim_url, json={}, headers=_bearer(cred))
        assert r_claim.status_code == 200, r_claim.text
        body = r_claim.json()
        assert body["status"] == "running"
        token = body["claim_token"]
        assert token

        # 재claim은 신선한 running이라 409.
        r_claim2 = c.post(claim_url, json={}, headers=_bearer(cred))
        assert r_claim2.status_code == 409

        # 토큰 불일치 result → 409, op는 running 유지.
        r_bad = c.post(
            result_url,
            json={"status": "done", "claim_token": "wrong-token"},
            headers=_bearer(cred),
        )
        assert r_bad.status_code == 409
        assert store.get_skill_op(op_id)["status"] == "running"

        # result 보고 — running→done finish CAS.
        r2 = c.post(
            result_url,
            json={"status": "done", "claim_token": token, "result": {"enabled": True}},
            headers=_bearer(cred),
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["status"] == "done"
        assert r2.json()["result"] == {"enabled": True}
        fresh = store.get_skill_op(op_id)
        assert fresh["status"] == "done"
        assert fresh["claimed_at"] and fresh["finished_at"]

        # 재보고는 멱등 — 현재 상태를 그대로 반환.
        r3 = c.post(result_url, json={"status": "failed"}, headers=_bearer(cred))
        assert r3.status_code == 200
        assert r3.json()["status"] == "done"
        assert store.get_skill_op(op_id)["status"] == "done"

        # 종료된 op의 claim은 현재 상태만 반환(토큰 없음).
        r_claim3 = c.post(claim_url, json={}, headers=_bearer(cred))
        assert r_claim3.status_code == 200
        assert r_claim3.json()["status"] == "done"
        assert "claim_token" not in r_claim3.json()

        # pending은 비어 있다.
        assert c.get(PENDING_URL, headers=_bearer(cred)).json()["ops"] == []


def test_ops_stale_claim_reclaim_fences_old_token(api_env) -> None:
    """claim 후 stale 시간이 지나면 재claim 가능 — 이전 토큰의 result는 거부."""
    store, app = api_env
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    op = _create_op(store, oid, mid)
    op_id = str(op["id"])
    claim_url = f"/api/v1/connectors/self/skill-ops/{op_id}/claim"
    result_url = f"/api/v1/connectors/self/skill-ops/{op_id}/result"

    with TestClient(app) as c:
        r1 = c.post(claim_url, json={}, headers=_bearer(cred))
        token1 = r1.json()["claim_token"]

        # claimed_at을 stale 임계(15분) 이전으로 되돌린다.
        old = "2000-01-01T00:00:00+00:00"
        with store.tx() as conn:
            conn.execute("UPDATE skill_ops SET claimed_at=? WHERE id=?", (old, op_id))

        # stale running은 pending에 다시 나타나고 재claim된다.
        ops = c.get(PENDING_URL, headers=_bearer(cred)).json()["ops"]
        assert any(o["id"] == op_id for o in ops)
        r2 = c.post(claim_url, json={}, headers=_bearer(cred))
        assert r2.status_code == 200, r2.text
        token2 = r2.json()["claim_token"]
        assert token2 != token1

        # 이전 토큰의 result는 fencing으로 거부된다.
        r_old = c.post(
            result_url,
            json={"status": "done", "claim_token": token1},
            headers=_bearer(cred),
        )
        assert r_old.status_code == 409
        assert store.get_skill_op(op_id)["status"] == "running"

        # 새 토큰은 정상 finish.
        r_new = c.post(
            result_url,
            json={"status": "done", "claim_token": token2},
            headers=_bearer(cred),
        )
        assert r_new.status_code == 200
        assert store.get_skill_op(op_id)["status"] == "done"


def test_ops_claim_cas_blocks_double_claim(api_env) -> None:
    store, app = api_env
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    op = _create_op(store, oid, mid)
    op_id = str(op["id"])

    # store 레벨 CAS — 첫 claim만 성공, 두 번째는 None.
    claimed = store.claim_skill_op(op_id, organization_id=oid, machine_id=mid)
    assert claimed is not None
    token = str(claimed["claim_token"])
    assert token
    assert store.claim_skill_op(op_id, organization_id=oid, machine_id=mid) is None

    with TestClient(app) as c:
        # running 상태에서 잘못된 토큰의 result는 409 — op 유지.
        r_bad = c.post(
            f"/api/v1/connectors/self/skill-ops/{op_id}/result",
            json={"status": "failed", "error": "boom", "claim_token": "nope"},
            headers=_bearer(cred),
        )
        assert r_bad.status_code == 409
        assert store.get_skill_op(op_id)["status"] == "running"

        # 올바른 토큰의 result는 finish CAS로 전이된다.
        r = c.post(
            f"/api/v1/connectors/self/skill-ops/{op_id}/result",
            json={"status": "failed", "error": "boom", "claim_token": token},
            headers=_bearer(cred),
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "failed"
        assert store.get_skill_op(op_id)["error"] == "boom"


def test_ops_result_wrong_machine_and_org(api_env) -> None:
    store, app = api_env
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    other = store.create_organization("OtherOrg")
    other_machine = store.create_machine(str(other["id"]), "other-pc")
    foreign_op = _create_op(store, str(other["id"]), str(other_machine["id"]))
    own_op = _create_op(store, oid, mid)

    with TestClient(app) as c:
        # 다른 조직 op → 404.
        r = c.post(
            f"/api/v1/connectors/self/skill-ops/{foreign_op['id']}/result",
            json={"status": "done"},
            headers=_bearer(cred),
        )
        assert r.status_code == 404
        # 존재하지 않는 op → 404.
        assert (
            c.post(
                "/api/v1/connectors/self/skill-ops/nope/result",
                json={"status": "done"},
                headers=_bearer(cred),
            ).status_code
            == 404
        )
        # 잘못된 status/누락 → 422.
        assert (
            c.post(
                f"/api/v1/connectors/self/skill-ops/{own_op['id']}/result",
                json={"status": "running"},
                headers=_bearer(cred),
            ).status_code
            == 422
        )
        assert (
            c.post(
                f"/api/v1/connectors/self/skill-ops/{own_op['id']}/result",
                json={"result": {}},
                headers=_bearer(cred),
            ).status_code
            == 422
        )


def test_ops_pending_scoped_to_machine(api_env) -> None:
    """같은 조직의 다른 머신 op는 이 커넥터의 pending에 나타나지 않는다."""
    store, app = api_env
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    other_machine = store.create_machine(oid, "laptop", os="linux")
    _create_op(store, oid, mid)
    _create_op(store, oid, str(other_machine["id"]))
    with TestClient(app) as c:
        ops = c.get(PENDING_URL, headers=_bearer(cred)).json()["ops"]
    assert len(ops) == 1
    assert ops[0]["machine_id"] == mid


def test_ops_result_requires_connector_credential(api_env) -> None:
    store, app = api_env
    oid, mid, _cid, cred, op_token, _vw = _seed(store)
    op = _create_op(store, oid, mid)
    base = f"/api/v1/connectors/self/skill-ops/{op['id']}"
    url = f"{base}/result"
    with TestClient(app) as c:
        assert c.get(PENDING_URL).status_code == 401
        assert c.post(f"{base}/claim", json={}).status_code == 401
        assert c.post(url, json={"status": "done"}).status_code == 401
        assert c.post(url, json={"status": "done"}, headers=_cookie(op_token)).status_code == 401
        # claim 없이 result → 409.
        assert c.post(url, json={"status": "done"}, headers=_bearer(cred)).status_code == 409
        # claim → token → result 정상.
        r_claim = c.post(f"{base}/claim", json={}, headers=_bearer(cred))
        assert r_claim.status_code == 200
        token = r_claim.json()["claim_token"]
        r = c.post(
            url,
            json={"status": "done", "claim_token": token},
            headers=_bearer(cred),
        )
        assert r.status_code == 200


# ---------------- GET /api/v1/skills ----------------


def test_skills_list_filters_and_shape(api_env) -> None:
    store, app = api_env
    oid, mid, _cid, cred, _op, vw_token = _seed(store)
    with TestClient(app) as c:
        assert (
            _sync(
                c,
                cred,
                _sync_body(
                    _source(
                        "claude",
                        [
                            _skill("alpha", enabled=True),
                            _skill("beta", enabled=False, description="베타 스킬"),
                        ],
                    )
                ),
            ).status_code
            == 200
        )
        _create_op(store, oid, mid)

        # viewer도 읽기 가능.
        r = c.get(SKILLS_URL, headers=_cookie(vw_token))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ops_pending"] == 1
        assert len(body["items"]) == 2
        assert len(body["sources"]) == 1
        src = body["sources"][0]
        assert src["id"] == "claude"
        assert src["skill_count"] == 2
        assert src["disabled_count"] == 1
        assert src["machine_id"] == mid
        item = next(i for i in body["items"] if i["name"] == "alpha")
        assert item["enabled"] is True
        assert item["allowed_tools"] == ["read", "write"]
        assert item["frontmatter"] == {"tags": ["test"]}
        assert "allowed_tools_json" not in item
        assert "frontmatter_json" not in item

        # q 필터 — name/description 부분일치.
        r_q = c.get(SKILLS_URL, params={"q": "베타"}, headers=_cookie(vw_token))
        assert [i["name"] for i in r_q.json()["items"]] == ["beta"]
        # source 필터.
        r_s = c.get(SKILLS_URL, params={"source": "claude"}, headers=_cookie(vw_token))
        assert len(r_s.json()["items"]) == 2
        r_s2 = c.get(SKILLS_URL, params={"source": "other"}, headers=_cookie(vw_token))
        assert r_s2.json()["items"] == []
        # enabled 필터.
        r_e = c.get(SKILLS_URL, params={"enabled": "false"}, headers=_cookie(vw_token))
        assert [i["name"] for i in r_e.json()["items"]] == ["beta"]
        r_e2 = c.get(SKILLS_URL, params={"enabled": "bogus"}, headers=_cookie(vw_token))
        assert r_e2.status_code == 422


def test_skills_list_hides_machineless_orphans(api_env) -> None:
    """이전 버전·직접 DB 조작으로 남은 machineless skills 행은 목록에 내리지 않는다."""
    store, app = api_env
    oid, mid, _cid, cred, _op, vw_token = _seed(store)
    with TestClient(app) as c:
        assert _sync(c, cred, _sync_body(_source("claude", [_skill("live")]))).status_code == 200
        with store.tx() as cx:
            cx.execute(
                "INSERT INTO skills(id,organization_id,machine_id,source_id,name,relpath,enabled)"
                " VALUES('orphan-row',?,'machine-gone','claude','orphan','orphan',1)",
                (oid,),
            )
            cx.execute(
                "INSERT INTO skill_sources(id,organization_id,machine_id,source_id,path)"
                " VALUES('orphan-source',?,'machine-gone','claude','/orphan')",
                (oid,),
            )
            cx.execute(
                "INSERT INTO skill_ops(id,organization_id,machine_id,connector_id,op,"
                "payload_json,status,result_json,error,created_by,created_at)"
                " VALUES('orphan-op',?,'machine-gone','','set_enabled','{}','queued','{}','',"
                "'','2026-01-01T00:00:00+00:00')",
                (oid,),
            )
        r = c.get(SKILLS_URL, headers=_cookie(vw_token))
        assert r.status_code == 200, r.text
        assert [i["name"] for i in r.json()["items"]] == ["live"]
        assert {s["machine_id"] for s in r.json()["sources"]} == {mid}
        assert r.json()["ops_pending"] == 0


def test_skills_list_auth_boundaries(api_env) -> None:
    store, app = api_env
    _oid, _mid, _cid, cred, _op, vw_token = _seed(store)
    with TestClient(app) as c:
        # 미인증 → 401.
        assert c.get(SKILLS_URL).status_code == 401
        # 커넥터 credential은 조직 엔드포인트에서 403.
        r = c.get(SKILLS_URL, headers=_bearer(cred))
        assert r.status_code == 403
        # viewer 세션 → 200.
        assert c.get(SKILLS_URL, headers=_cookie(vw_token)).status_code == 200


def test_skills_org_isolation(api_env) -> None:
    """다른 조직의 스킬·op은 보이지 않는다."""
    store, app = api_env
    oid, mid, _cid, _cred, _op, vw_token = _seed(store)
    other = store.create_organization("OtherOrg")
    ooid = str(other["id"])
    om = store.create_machine(ooid, "other-mac")
    store.replace_source_skills(
        ooid,
        machine_id=str(om["id"]),
        connector_id="",
        source_id="claude",
        path="/x",
        reachable=True,
        skills_rows=[{"name": "foreign", "enabled": True}],
        synced_at="2026-01-01T00:00:00+00:00",
    )
    with TestClient(app) as c:
        body = c.get(SKILLS_URL, headers=_cookie(vw_token)).json()
    assert body["items"] == []
    assert body["sources"] == []
    assert body["ops_pending"] == 0


def test_skills_list_owner_user_filters(api_env) -> None:
    """user_id/email 필터는 소유 머신만 남기고, 소유자 없는 머신은 fail-closed."""
    store, app = api_env
    oid, _mid, _cid, _cred, _op, vw_token = _seed(store)

    alice = store.upsert_oidc_user(
        "https://idp.test", "sk-alice", display_name="alice", email="Alice@Example.com"
    )
    bob = store.upsert_oidc_user(
        "https://idp.test", "sk-bob", display_name="bob", email="bob@example.com"
    )
    aid, bid = str(alice["id"]), str(bob["id"])
    store.ensure_membership(oid, aid, role="viewer")
    store.ensure_membership(oid, bid, role="viewer")

    other = store.create_organization("OtherOrg-SkillFilter")
    foreign = store.upsert_oidc_user(
        "https://idp.test", "sk-foreign-filter", display_name="foreign",
        email="foreign@example.com",
    )
    store.ensure_membership(str(other["id"]), str(foreign["id"]), role="viewer")

    def machine(name: str, owner: str = "") -> tuple[str, str]:
        m = store.create_machine(oid, name, owner_user_id=owner)
        mid_ = str(m["id"])
        conn_cred = "conn-" + secrets.token_urlsafe(12)
        store.create_connector(oid, mid_, hash_token(conn_cred))
        return mid_, conn_cred

    a_mid, a_cred = machine("alice-mac", aid)
    b_mid, b_cred = machine("bob-win", bid)
    g_mid, g_cred = machine("unowned-pc")

    with TestClient(app) as c:
        assert _sync(c, a_cred, _sync_body(_source("claude", [_skill("alpha")]))).status_code == 200
        assert _sync(c, b_cred, _sync_body(_source("claude", [_skill("beta")]))).status_code == 200
        assert _sync(c, g_cred, _sync_body(_source("claude", [_skill("gamma")]))).status_code == 200
        _create_op(store, oid, a_mid)
        _create_op(store, oid, b_mid)
        _create_op(store, oid, g_mid)

        headers = _cookie(vw_token)
        unfiltered = c.get(SKILLS_URL, headers=headers)
        assert unfiltered.status_code == 200, unfiltered.text
        assert {i["name"] for i in unfiltered.json()["items"]} == {"alpha", "beta", "gamma"}
        assert unfiltered.json()["ops_pending"] == 3

        # email(대소문자·공백 무시) / user_id 모두 bob 머신만.
        for params in (
            {"email": "bob@example.com"},
            {"user_id": bid},
            {"email": "  BOB@Example.com  "},
        ):
            r = c.get(SKILLS_URL, params=params, headers=headers)
            assert r.status_code == 200, r.text
            body = r.json()
            assert [i["name"] for i in body["items"]] == ["beta"]
            assert {s["machine_id"] for s in body["sources"]} == {b_mid}
            assert body["ops_pending"] == 1

        # user_id 우선 — 모순되는 email이 있어도 422/404가 아니라 user_id 기준.
        r = c.get(
            SKILLS_URL, params={"user_id": aid, "email": "bob@example.com"}, headers=headers
        )
        assert r.status_code == 200, r.text
        assert [i["name"] for i in r.json()["items"]] == ["alpha"]
        assert "gamma" not in {i["name"] for i in r.json()["items"]}

        # 빈 문자열은 파라미터 없음과 동일.
        r_empty = c.get(SKILLS_URL, params={"email": "", "user_id": ""}, headers=headers)
        assert r_empty.status_code == 200, r_empty.text
        assert len(r_empty.json()["items"]) == 3

        # 식별자 불명·다른 조직 사용자 → 404.
        for params in (
            {"email": "nobody@example.com"},
            {"email": "foreign@example.com"},
            {"user_id": "u-ghost"},
        ):
            r_bad = c.get(SKILLS_URL, params=params, headers=headers)
            assert r_bad.status_code == 404, r_bad.text
            assert r_bad.json()["error"]["code"] == "not_found"

        # 길이 상한 초과 → 422.
        assert c.get(SKILLS_URL, params={"email": "a" * 255}, headers=headers).status_code == 422
        assert c.get(SKILLS_URL, params={"user_id": "x" * 129}, headers=headers).status_code == 422


def test_skills_list_machine_filter_sources_stay_machine_scoped(api_env) -> None:
    """machine_id 필터 시 sources에 다른 머신의 합성 행이 섞이지 않는다.

    프런트 회귀 가드 — counts가 머신 무관하게 집계되면 machine_name이 빈
    합성 소스 행이 다른 머신분까지 추가돼 머신 드롭다운이 UUID 라벨로 깨졌다.
    """
    store, app = api_env
    oid, _mid, _cid, cred, _op, vw_token = _seed(store)
    m2 = store.create_machine(oid, "second-pc")
    m2id = str(m2["id"])
    cred2 = "conn-" + secrets.token_urlsafe(12)
    store.create_connector(oid, m2id, hash_token(cred2))
    with TestClient(app) as c:
        assert _sync(c, cred, _sync_body(_source("claude", [_skill("alpha")]))).status_code == 200
        assert _sync(c, cred2, _sync_body(_source("claude", [_skill("beta")]))).status_code == 200
        headers = _cookie(vw_token)
        r = c.get(SKILLS_URL, params={"machine_id": m2id}, headers=headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert [i["name"] for i in body["items"]] == ["beta"]
        assert body["sources"], "머신 필터된 응답에도 그 머신의 소스 행이 있어야 한다"
        assert {s["machine_id"] for s in body["sources"]} == {m2id}
        assert all(s["machine_name"] for s in body["sources"])


def test_skills_list_ambiguous_email_conflict(api_env) -> None:
    """같은 조직 active 멤버가 동일 이메일을 공유하면 모호하므로 409."""
    store, app = api_env
    oid, _mid, _cid, _cred, _op, vw_token = _seed(store)
    for sub in ("sk-dup-a", "sk-dup-b"):
        u = store.upsert_oidc_user(
            "https://idp.test", sub, display_name=sub, email="Dup@Example.com"
        )
        store.ensure_membership(oid, str(u["id"]), role="viewer")
    with TestClient(app) as c:
        r = c.get(SKILLS_URL, params={"email": "dup@example.com"}, headers=_cookie(vw_token))
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "conflict"


# ---------------------------------------------------------------------------
# T016 — op 생성·조회 엔드포인트
# ---------------------------------------------------------------------------


def test_unreviewed_installs_cannot_queue_or_claim(api_env) -> None:
    store, app = api_env
    oid, mid, _cid, cred, token, _viewer = _seed(store)
    with TestClient(app) as c:
        for op, payload in (
            ("install_git", {"source_id": "agents", "url": "https://github.com/owner/repo"}),
            ("upload", {"source_id": "agents", "name": "demo",
                        "files": [{"path": "SKILL.md", "content": "demo"}]}),
        ):
            r = c.post("/api/v1/skills/ops",
                       json={"op": op, "machine_id": mid, "payload": payload},
                       headers=_cookie(token))
            assert r.status_code == 403, r.text
            row = store.create_skill_op(oid, machine_id=mid, op=op, payload=payload,
                                        created_by="test")
            r = c.post(f"/api/v1/connectors/self/skill-ops/{row['id']}/claim",
                       json={}, headers=_bearer(cred))
            assert r.status_code == 403, r.text
            assert store.get_skill_op(row["id"])["status"] == "queued"


def test_create_skill_op_and_get(api_env) -> None:
    store, app = api_env
    oid, mid, _cid, _cred, op_token, vw_token = _seed(store)
    with TestClient(app) as c:
        # skill-ops-authz-v2 — viewer도 멤버십만 있으면 mutation op을 생성할 수 있다.
        # (파일 내용 열람 read_ops는 여전히 operator+ — 별도 테스트가 고정한다)
        r = c.post(
            "/api/v1/skills/ops",
            json={
                "op": "set_enabled",
                "machine_id": mid,
                "payload": {"source_id": "agents", "name": "foo", "enabled": False},
            },
            headers=_cookie(vw_token),
        )
        assert r.status_code == 201

        r = c.post(
            "/api/v1/skills/ops",
            json={
                "op": "set_enabled",
                "machine_id": mid,
                "payload": {"source_id": "agents", "name": "foo", "enabled": False},
            },
            headers=_cookie(op_token),
        )
        assert r.status_code == 201, r.text
        op = r.json()["op"]
        assert op["op"] == "set_enabled"
        assert op["machine_id"] == mid
        assert op["status"] == "queued"
        op_id = op["id"]

        # org 내 다른 머신/없는 머신 → 422
        r = c.post(
            "/api/v1/skills/ops",
            json={
                "op": "set_enabled",
                "machine_id": "nonexistent",
                "payload": {"source_id": "agents", "name": "x", "enabled": True},
            },
            headers=_cookie(op_token),
        )
        assert r.status_code == 422

        # 잘못된 payload → 422 (name 경로 탈출·필수 필드 누락)
        for bad in (
            {"source_id": "agents", "name": "../escape", "enabled": True},
            {"source_id": "agents", "enabled": True},
        ):
            r = c.post(
                "/api/v1/skills/ops",
                json={"op": "set_enabled", "machine_id": mid, "payload": bad},
                headers=_cookie(op_token),
            )
            assert r.status_code == 422, bad

        # op 상태 조회 — v2 멤버십 모델에서 조직 전체 열람(내용은 역할별 redaction 유지)
        r = c.get(f"/api/v1/skills/op/{op_id}", headers=_cookie(op_token))
        assert r.status_code == 200
        assert r.json()["op"]["status"] == "queued"
        r = c.get(f"/api/v1/skills/op/{op_id}", headers=_cookie(vw_token))
        assert r.status_code == 200
        # 다른 조직 op는 404 — org 격리
        r = c.get("/api/v1/skills/op/deadbeef", headers=_cookie(op_token))
        assert r.status_code == 404

        # 감사 로그 — skill_op_created
        rows = store.list_audit_logs(oid, limit=50)
        assert any(r_.get("action") == "skill_op_created" for r_ in rows)


def test_install_git_payload_contract() -> None:
    """프론트 계약(url/ref/name)을 검증하고 repo_url 같은 구 키는 거부한다."""
    from agentcenter.services.local_skills import SkillValidationError, validate_op_payload

    out = validate_op_payload(
        "install_git",
        {"source_id": "s1", "url": "https://github.com/o/r", "ref": "main", "name": "my-skill"},
    )
    assert out == {
        "source_id": "s1",
        "url": "https://github.com/o/r",
        "ref": "main",
        "name": "my-skill",
    }
    with pytest.raises(SkillValidationError):
        validate_op_payload("install_git", {"source_id": "s1", "repo_url": "https://github.com/o/r"})
    with pytest.raises(SkillValidationError):
        validate_op_payload(
            "install_git",
            {"source_id": "s1", "url": "https://github.com/o/r", "name": "../escape"},
        )


def test_chat_skill_actions_require_operator_and_current_selection(api_env) -> None:
    store, app = api_env
    _oid, mid, _cid, cred, operator, viewer = _seed(store)
    with TestClient(app) as c:
        assert _sync(c, cred, _sync_body(_source("agents", [_skill("alpha")]))).status_code == 200
        row = store.get_local_skill(_oid, machine_id=mid, source_id="agents", name="alpha")
        selected = {"enabled": bool(row["enabled"]), "package_sha256": row.get("package_sha256") or ""}  # noqa: E501
        body = {"op": "set_enabled", "machine_id": mid,
                "payload": {"source_id": "agents", "name": "alpha", "enabled": False},
                "selected": selected}
        assert c.post("/api/v1/skills/chat-ops", json=body, headers=_cookie(viewer)).status_code == 403  # noqa: E501
        stale = {**body, "selected": {**selected, "enabled": not selected["enabled"]}}
        assert c.post("/api/v1/skills/chat-ops", json=stale,
                      headers={**_cookie(operator), "Idempotency-Key": "stale-1"}).status_code == 409  # noqa: E501
        missing = {**body, "payload": {**body["payload"], "name": "missing"}}
        assert c.post("/api/v1/skills/chat-ops", json=missing,
                      headers={**_cookie(operator), "Idempotency-Key": "missing-1"}).status_code == 409  # noqa: E501
        accepted = c.post("/api/v1/skills/chat-ops", json=body,
                          headers={**_cookie(operator), "Idempotency-Key": "accept-1"})
        assert accepted.status_code == 201
        deletion = {**body, "op": "uninstall", "payload": {"source_id": "agents", "name": "alpha"}}
        deleted = c.post("/api/v1/skills/chat-ops", json=deletion,
                         headers={**_cookie(operator), "Idempotency-Key": "delete-1"})
        assert deleted.status_code == 201
