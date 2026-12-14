"""usage_hud API 단위 테스트 — spec 011 server API.

POST /api/v1/connectors/self/usage/report(ingest)와
GET/PUT /api/v1/usage/hud/* 조회 엔드포인트를 검증한다.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store

REPORT_URL = "/api/v1/connectors/self/usage/report"
BASE = "/api/v1/usage/hud"


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    yield store, app
    store.close()


def _seed(store: Store, role: str = "operator"):
    """org + 세션 사용자 + 머신 + 커넥터 credential."""
    org = store.create_organization("HudOrg")
    oid = str(org["id"])
    user = store.upsert_oidc_user(
        "https://idp.test", "hud-op", display_name="op", email="hud-op@example.com"
    )
    store.ensure_membership(oid, str(user["id"]), role=role)
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=oid)
    machine = store.create_machine(oid, "mbp", os="macos")
    mid = str(machine["id"])
    cred = "conn-hud-" + secrets.token_urlsafe(16)
    conn = store.create_connector(oid, mid, hash_token(cred))
    cid = str(conn["id"])
    return oid, mid, cid, cred, token


def _bearer(cred: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {cred}"}


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


def _window(label: str = "5H", used: float = 62.0, **kw) -> dict:
    w = {
        "label": label,
        "kind": "quota",
        "used_percent": used,
        "resets_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat(),
        "window_seconds": 18000,
        "active_session": True,
        "detail": None,
        "tags": [],
    }
    w.update(kw)
    return w


def _snapshot(instance: str = "claude", state: str = "ok", **kw) -> dict:
    s = {
        "instance": instance,
        "provider": instance.split("@")[0],
        "state": state,
        "state_message": None,
        "plan": "Max 5x",
        "windows": [_window(), _window("7D", 41.0, window_seconds=604800)],
        "stale_note": None,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    s.update(kw)
    return s


def _report_body(**over) -> dict:
    body = {
        "agent_version": "011-test",
        "detected": {"claude": "bin claude"},
        "snapshots": [_snapshot()],
    }
    body.update(over)
    return body


def _post(c: TestClient, cred: str, body: dict):
    return c.post(REPORT_URL, json=body, headers=_bearer(cred))


# ---------------- ingest ----------------


def test_report_happy_path(api_env) -> None:
    store, app = api_env
    oid, mid, cid, cred, _ = _seed(store)
    with TestClient(app) as c:
        r = _post(c, cred, _report_body())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["accepted"] is True
        assert body["sections"]["snapshots"] == 1

        row = store.get_usage_snapshot(oid, cid, "claude")
        assert row is not None
        assert row["state"] == "ok"
        assert row["provider_id"] == "claude"
        assert row["machine_id"] == mid
        assert row["detected_evidence"] == "bin claude"
        # windows_json은 {"windows": [...], "stale_note": ...} 래퍼.
        doc = json.loads(row["windows_json"])
        assert doc["stale_note"] is None
        assert doc["windows"][0]["label"] == "5H"

        # 첫 보고는 감사 로그 1건.
        audits = store._conn.execute(
            "SELECT action FROM audit_logs WHERE action='usage_report_received'"
        ).fetchall()
        assert len(audits) == 1


def test_report_requires_connector_credential(api_env) -> None:
    store, app = api_env
    _, _, _, cred, token = _seed(store)
    with TestClient(app) as c:
        assert c.post(REPORT_URL, json=_report_body()).status_code == 401
        r = c.post(REPORT_URL, json=_report_body(), headers=_cookie(token))
        assert r.status_code == 401
        assert _post(c, cred, _report_body()).status_code == 200


def test_report_validation_422_section_errors(api_env) -> None:
    store, app = api_env
    _, _, _, cred, _ = _seed(store)
    with TestClient(app) as c:
        # 잘못된 state → snapshots 섹션 오류, 아무것도 저장되지 않는다.
        bad = _report_body(snapshots=[_snapshot(state="bogus")])
        r = _post(c, cred, bad)
        assert r.status_code == 422, r.text
        details = r.json()["error"]["details"]
        assert "snapshots" in details["sections"]
        assert store.list_usage_snapshots(store_org(store)) == []

        # 윈도우 used_percent 누락 → 422.
        w = _window()
        del w["used_percent"]
        bad2 = _report_body(snapshots=[_snapshot(windows=[w])])
        assert _post(c, cred, bad2).status_code == 422

        # token_daily day 형식 오류 → token_daily 섹션 오류.
        bad3 = _report_body(token_daily=[{"day": "01/01/2026", "source": "claude", "model": "m"}])
        r3 = _post(c, cred, bad3)
        assert r3.status_code == 422
        assert "token_daily" in r3.json()["error"]["details"]["sections"]


def store_org(store: Store) -> str:
    return str(store.list_organizations()[0]["id"])


def test_report_body_size_limit(api_env) -> None:
    store, app = api_env
    _, _, _, cred, _ = _seed(store)
    with TestClient(app) as c:
        # 본문 자체가 256KB를 넘으면 검증 전에 413.
        big = _report_body()
        big["pad"] = "x" * (300 * 1024)
        r = _post(c, cred, big)
        assert r.status_code == 413, r.status_code

        # 섹션 항목 상한(256 snapshots) 초과는 422 섹션 오류.
        too_many = _report_body(snapshots=[_snapshot() for _ in range(300)])
        r2 = _post(c, cred, too_many)
        assert r2.status_code == 422
        assert "snapshots" in r2.json()["error"]["details"]["sections"]


def test_keep_last_good_on_blip(api_env) -> None:
    """429/5xx 일시 오류는 마지막 정상 스냅샷을 유지한다."""
    store, app = api_env
    oid, _, cid, cred, _ = _seed(store)
    with TestClient(app) as c:
        assert _post(c, cred, _report_body()).status_code == 200
        # 일시 오류 보고 — 스냅샷이 ok로 유지돼야 한다.
        err_body = _report_body(
            snapshots=[
                _snapshot(
                    state="error",
                    state_message="HTTP 429 rate limited",
                    windows=[],
                )
            ]
        )
        r = _post(c, cred, err_body)
        assert r.status_code == 200
        assert r.json()["sections"]["snapshots"] == 0
        row = store.get_usage_snapshot(oid, cid, "claude")
        assert row["state"] == "ok"

        # 비일시 오류는 그대로 저장된다.
        err2 = _report_body(
            snapshots=[_snapshot(state="error", state_message="HTTP 401", windows=[])]
        )
        assert _post(c, cred, err2).status_code == 200
        row = store.get_usage_snapshot(oid, cid, "claude")
        assert row["state"] == "error"


def test_report_token_daily_and_devstats(api_env) -> None:
    store, app = api_env
    oid, _, cid, cred, _ = _seed(store)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    body = _report_body(
        token_daily=[
            {
                "day": today,
                "source": "claude",
                "model": "claude-opus-4",
                "input": 1000,
                "output": 500,
                "cache_read": 100,
                "cache_write": 50,
                "logged_cost": None,
            }
        ],
        accounts=[
            {
                "instance": "claude",
                "account": {
                    "plan": "Max 5x",
                    "monthly_price": 100.0,
                    "currency": "USD",
                    "source": "screen",
                },
            }
        ],
        devstats={
            "login": "octocat",
            "merged_today": 2,
            "merged_7": 5,
            "merged_30": 20,
            "local_commits_7": 96,
            "fx": {"rates": {"KRW": 1400.0}, "date": today},
            "problem": None,
        },
    )
    with TestClient(app) as c:
        r = _post(c, cred, body)
        assert r.status_code == 200, r.text
        sections = r.json()["sections"]
        assert sections["token_daily"] == 1
        assert sections["accounts"] == 1
        assert sections["devstats"] == 1

        row = store.get_usage_devstats(oid, cid)
        assert row is not None
        doc = json.loads(row["devstats_json"])
        # snake_case 계약 키가 camelCase 정본으로 정규화돼 저장된다.
        assert doc["mergedToday"] == 2
        assert doc["merged7"] == 5
        assert doc["localCommits7"] == 96


# ---------------- 조회 ----------------


def _seed_price_table(store: Store) -> None:
    """tokens 뷰의 ensure_price_table 네트워크 fetch를 막기 위해 신선한
    가격표를 심는다."""
    store.upsert_price_table(
        {
            "claude-opus-4": {
                "input": 15e-6,
                "output": 75e-6,
                "cache_read": 1.5e-6,
                "cache_write": 18.75e-6,
            }
        },
        fetched_at=datetime.now(UTC).isoformat(),
    )


def test_providers_view(api_env) -> None:
    store, app = api_env
    oid, mid, cid, cred, token = _seed(store)
    _seed_price_table(store)
    with TestClient(app) as c:
        assert _post(c, cred, _report_body()).status_code == 200
        r = c.get(f"{BASE}/providers", headers=_cookie(token))
        assert r.status_code == 200, r.text
        body = r.json()
        assert len(body["providers"]) == 1
        p = body["providers"][0]
        assert p["instance"] == "claude"
        assert p["provider"] == "claude"
        assert p["machine"] == "mbp"
        assert p["state"] == "ok"
        assert p["plan"] == "Max 5x"
        assert p["enabled"] is True
        assert p["detected"] == "bin claude"
        assert p["info"]["name"] == "Claude Code"
        w = p["windows"][0]
        assert w["label"] == "5H"
        assert w["kind"] == "quota"
        assert w["used_percent"] == 62.0
        assert w["is_weekly"] is False
        assert "forecast" in w
        assert "pace_percent" in w
        assert isinstance(body["groups"], list)

        # machine_id 필터 — 다른 머신 id면 빈 결과.
        r2 = c.get(f"{BASE}/providers?machine_id=nonexistent", headers=_cookie(token))
        assert r2.json()["providers"] == []


def test_providers_view_hides_retired(api_env) -> None:
    """카탈로그에서 제거된 프로바이더의 잔여 스냅샷은 뷰에서 제외된다."""
    store, app = api_env
    oid, mid, cid, cred, token = _seed(store)
    _seed_price_table(store)
    retired = ["windsurf", "ollama", "kilo", "kiro", "claude@old"]
    snaps = [_snapshot()] + [
        _snapshot(instance=p, provider=p, state="idle", windows=[])
        for p in retired
    ]
    with TestClient(app) as c:
        r = _post(c, cred, _report_body(snapshots=snaps))
        assert r.status_code == 200, r.text
        body = c.get(f"{BASE}/providers", headers=_cookie(token)).json()
        instances = {p["instance"] for p in body["providers"]}
        # claude@old는 base claude라 retired가 아니다 — profiles는 base로 판정.
        assert instances == {"claude", "claude@old"}


def test_tokens_view(api_env) -> None:
    store, app = api_env
    oid, _, cid, cred, token = _seed(store)
    _seed_price_table(store)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    body = _report_body(
        token_daily=[
            {
                "day": today,
                "source": "claude",
                "model": "claude-opus-4",
                "input": 1_000_000,
                "output": 100_000,
                "cache_read": 0,
                "cache_write": 0,
                "logged_cost": None,
            }
        ]
    )
    with TestClient(app) as c:
        assert _post(c, cred, body).status_code == 200
        r = c.get(f"{BASE}/tokens?days=14", headers=_cookie(token))
        assert r.status_code == 200, r.text
        data = r.json()
        assert len(data["daily"]) == 1
        d = data["daily"][0]
        assert d["tokens"] == 1_100_000
        # 1M*15e-6 + 100k*75e-6 = 15 + 7.5 = 22.5
        assert abs(float(d["cost_usd"]) - 22.5) < 1e-6
        assert d["unpriced_tokens"] == 0
        assert data["summary"]["today"]["tokens"] == 1_100_000
        assert data["prices_fetched_at"]


def test_tokens_view_unpriced_daily_cost_is_null(api_env) -> None:
    """가격표에 없는 모델만 있으면 cost_usd는 0이 아니라 null(웹 차트 제외)."""
    store, app = api_env
    _oid, _, _cid, cred, token = _seed(store)
    _seed_price_table(store)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    body = _report_body(
        token_daily=[
            {
                "day": today,
                "source": "claude",
                "model": "mystery-model-1",
                "input": 1000,
                "output": 500,
                "cache_read": 0,
                "cache_write": 0,
                "logged_cost": None,
            }
        ]
    )
    with TestClient(app) as c:
        assert _post(c, cred, body).status_code == 200
        data = c.get(f"{BASE}/tokens?days=14", headers=_cookie(token)).json()
        d = data["daily"][0]
        assert d["cost_usd"] is None
        assert d["unpriced_tokens"] == 1500
        assert data["summary"]["today"]["cost_usd"] is None


def test_providers_groups_dedupe_instances(api_env) -> None:
    """같은 instance가 머신/커넥터별로 중복 보고돼도 groups members는 유일하다."""
    store, app = api_env
    oid, mid, _cid, cred, token = _seed(store)
    _seed_price_table(store)
    cred2 = "conn-hud-" + secrets.token_urlsafe(16)
    store.create_connector(oid, mid, hash_token(cred2))
    with TestClient(app) as c:
        assert (
            _post(c, cred, _report_body(snapshots=[_snapshot(instance="gemini")])).status_code
            == 200
        )
        assert (
            _post(c, cred2, _report_body(snapshots=[_snapshot(instance="gemini")])).status_code
            == 200
        )
        body = c.get(f"{BASE}/providers", headers=_cookie(token)).json()
        assert [p["instance"] for p in body["providers"]].count("gemini") == 2
        group = next(g for g in body["groups"] if g["key"] == "group:google")
        assert group["members"] == ["gemini"]


def test_accounts_alerts_devstats_status_events_prefs(api_env) -> None:
    store, app = api_env
    oid, _, cid, cred, token = _seed(store)
    _seed_price_table(store)
    body = _report_body(
        accounts=[
            {
                "instance": "claude",
                "account": {
                    "plan": "Max 5x",
                    "monthly_price": 100.0,
                    "currency": "USD",
                    "next_bill": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
                    "source": "screen",
                },
            }
        ],
        billing_screens={
            "claude": {
                "checkedAt": datetime.now(UTC).isoformat(),
                "plan": "Max 5x",
                "monthlyPrice": 100.0,
                "currency": "USD",
            }
        },
        devstats={"login": "octocat", "merged_30": 20, "problem": None},
    )
    with TestClient(app) as c:
        assert _post(c, cred, body).status_code == 200

        r = c.get(f"{BASE}/accounts", headers=_cookie(token))
        assert r.status_code == 200, r.text
        acc = r.json()["accounts"]["claude"]
        assert acc["plan"] == "Max 5x"
        assert acc["monthly_price"] == 100.0
        assert r.json()["monthly_sums"]["USD"] == 100.0

        r = c.get(f"{BASE}/devstats", headers=_cookie(token))
        assert r.status_code == 200, r.text
        ds = r.json()["devstats"]
        assert ds["login"] == "octocat"
        assert ds["merged_30"] == 20
        assert "prs_per_week" in ds
        assert "placement" in ds
        assert "efficiency" in ds

        r = c.get(f"{BASE}/alerts", headers=_cookie(token))
        assert r.status_code == 200
        ab = r.json()
        assert "alerts" in ab and "activity" in ab
        # 첫 보고 narrate — "Raid assembled" 활동이 있어야 한다.
        assert any("Raid assembled" in a["text"] for a in ab["activity"])

        r = c.get(f"{BASE}/status", headers=_cookie(token))
        assert r.status_code == 200
        assert "providers" in r.json() and "feeds" in r.json()

        r = c.get(f"{BASE}/events-export", headers=_cookie(token))
        assert r.status_code == 200
        assert "events-export.json" in r.headers.get("content-disposition", "")
        ev = r.json()
        assert ev["version"] == 1

        # prefs GET 기본값 → PUT → GET 반영.
        r = c.get(f"{BASE}/prefs", headers=_cookie(token))
        assert r.status_code == 200
        assert r.json()["show_unavailable"] is False

        r = c.put(
            f"{BASE}/prefs",
            json={"hidden": ["claude"], "show_devstats": True},
            headers=_cookie(token),
        )
        assert r.status_code == 200, r.text
        assert r.json()["hidden"] == ["claude"]
        assert r.json()["show_devstats"] is True

        r = c.get(f"{BASE}/prefs", headers=_cookie(token))
        assert r.json()["hidden"] == ["claude"]


def test_web_endpoints_reject_connector_credential(api_env) -> None:
    store, app = api_env
    _, _, _, cred, _ = _seed(store)
    with TestClient(app) as c:
        for path in (
            f"{BASE}/providers",
            f"{BASE}/tokens",
            f"{BASE}/accounts",
            f"{BASE}/alerts",
            f"{BASE}/devstats",
            f"{BASE}/status",
            f"{BASE}/prefs",
        ):
            r = c.get(path, headers=_bearer(cred))
            assert r.status_code == 403, (path, r.status_code)


def test_prefs_put_requires_operator(api_env) -> None:
    store, app = api_env
    oid, _, _, _, _ = _seed(store)
    viewer = store.upsert_oidc_user(
        "https://idp.test", "hud-viewer", display_name="v", email="hud-v@example.com"
    )
    store.ensure_membership(oid, str(viewer["id"]), role="viewer")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(viewer["id"], hash_token(token), org_id=oid)
    with TestClient(app) as c:
        r = c.put(
            f"{BASE}/prefs",
            json={"hidden": ["claude"]},
            headers=_cookie(token),
        )
        assert r.status_code == 403
        # viewer는 GET은 가능.
        assert c.get(f"{BASE}/prefs", headers=_cookie(token)).status_code == 200


def test_report_nonfinite_account_price(api_env) -> None:
    """monthly_price=inf는 조용히 null로 정규화 — 보고·후속 조회 모두 500 아님."""
    store, app = api_env
    oid, _, cid, cred, token = _seed(store)
    body = _report_body(
        accounts=[
            {
                "instance": "claude",
                # httpx는 inf 리터럴을 못 보내므로 문자열 지수로 보낸다 —
                # 서버 json.loads는 1e999를 inf로 파싱하고 _num이 걸러야 한다.
                "account": {"plan": "Pro", "monthly_price": "1e309", "source": "t"},
            }
        ]
    )
    with TestClient(app) as c:
        r = _post(c, cred, body)
        assert r.status_code == 200, r.text
        row = store.get_usage_account(oid, cid, "claude")
        assert row is not None
        doc = json.loads(row["account_json"])
        assert doc.get("monthlyPrice") is None
        assert c.get(f"{BASE}/providers", headers=_cookie(token)).status_code == 200
        assert c.get(f"{BASE}/accounts", headers=_cookie(token)).status_code == 200


def test_report_atomic_rollback(api_env, monkeypatch) -> None:
    """섹션 저장 중 실패하면 앞서 upsert된 스냅샷도 롤백된다."""
    store, app = api_env
    oid, _, cid, cred, _ = _seed(store)

    def boom(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "upsert_usage_account", boom)
    body = _report_body(
        accounts=[{"instance": "claude", "account": {"plan": "Pro", "source": "t"}}]
    )
    with TestClient(app, raise_server_exceptions=False) as c:
        r = _post(c, cred, body)
        assert r.status_code == 500
        # lifespan 종료 시 store가 닫히므로 assertion은 클라이언트 안에서.
        assert store.get_usage_snapshot(oid, cid, "claude") is None


def test_providers_multi_machine_same_instance(api_env) -> None:
    """두 머신이 같은 provider instance를 보고해도 카드가 둘 다 나온다."""
    store, app = api_env
    oid, _, _, cred, token = _seed(store)
    m2 = store.create_machine(oid, "studio", os="macos")
    cred2 = "conn-hud-" + secrets.token_urlsafe(16)
    store.create_connector(oid, str(m2["id"]), hash_token(cred2))
    with TestClient(app) as c:
        assert _post(c, cred, _report_body()).status_code == 200
        assert _post(c, cred2, _report_body()).status_code == 200
        r = c.get(f"{BASE}/providers", headers=_cookie(token))
        assert r.status_code == 200, r.text
        claudes = [p for p in r.json()["providers"] if p["instance"] == "claude"]
        assert len(claudes) == 2
        assert {p["machine"] for p in claudes} == {"mbp", "studio"}


def test_month30_bucket_reads_beyond_daily_window(api_env) -> None:
    """days=14로 조회해도 30일 summary는 15~30일 전 사용량을 포함한다."""
    store, app = api_env
    _, _, _, credit, token = _seed(store)
    _seed_price_table(store)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    old = (datetime.now(UTC) - timedelta(days=20)).strftime("%Y-%m-%d")
    rows = [
        {
            "day": today,
            "source": "claude",
            "model": "claude-opus-4",
            "input": 100,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "logged_cost": None,
        },
        {
            "day": old,
            "source": "claude",
            "model": "claude-opus-4",
            "input": 1_000,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "logged_cost": None,
        },
    ]
    with TestClient(app) as c:
        assert _post(c, credit, _report_body(token_daily=rows)).status_code == 200
        data = c.get(f"{BASE}/tokens?days=14", headers=_cookie(token)).json()
        assert [d["day"] for d in data["daily"]] == [today]
        assert data["summary"]["month30"]["tokens"] == 1_100
        assert data["summary"]["week7"]["tokens"] == 100
