"""spec 011 T002/T003 — usage_hud 11종 테이블 스키마 + UsageHudStoreMixin
upsert/query 프리미티브 왕복 테스트 (SQLite backend)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agentcenter.store.db import Store

USAGE_HUD_TABLES = {
    "usage_provider_snapshots",
    "usage_quota_samples",
    "usage_token_daily",
    "usage_accounts",
    "usage_billing_screens",
    "usage_devstats",
    "usage_alerts",
    "usage_alert_memory",
    "usage_prefs",
    "usage_price_table",
    "usage_service_health",
}

ORG = "org-1"
CONN = "conn-1"


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "usage_hud.db")
    yield s
    s.close()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def test_all_usage_hud_tables_exist(store: Store) -> None:
    assert USAGE_HUD_TABLES <= _tables(store._conn)


def test_migration_recorded(store: Store) -> None:
    names = {str(r["name"]) for r in store.schema_migrations()}
    assert "usage_hud" in names


# ---------- usage_provider_snapshots ----------


def test_snapshot_upsert_roundtrip(store: Store) -> None:
    row = store.upsert_usage_snapshot(
        ORG,
        connector_id=CONN,
        machine_id="m1",
        provider_instance="claude",
        provider_id="claude",
        state="ok",
        plan="Max",
        windows=[{"label": "5H", "used_percent": 40.0}],
        detected_evidence="bin claude",
        enabled_override=True,
    )
    assert row["state"] == "ok"
    assert row["plan"] == "Max"
    assert "40.0" in row["windows_json"] or "40" in row["windows_json"]
    assert row["enabled_override"] == 1

    # 같은 PK 재upsert → 갱신(행 수 증가 아님)
    row2 = store.upsert_usage_snapshot(
        ORG,
        connector_id=CONN,
        provider_instance="claude",
        state="idle",
        state_message="waiting",
        plan=None,
    )
    assert row2["state"] == "idle"
    assert row2["state_message"] == "waiting"
    assert store.list_usage_snapshots(ORG, connector_id=CONN)[0]["state"] == "idle"
    n = store._conn.execute(
        "SELECT COUNT(*) AS n FROM usage_provider_snapshots WHERE organization_id=?",
        (ORG,),
    ).fetchone()
    assert n["n"] == 1


def test_quota_samples_iso_offset_normalized(store: Store) -> None:
    """서로 다른 오프셋 표기의 같은 시각은 하나의 샘플로 dedupe되고,
    TEXT 정렬이 실제 시간순과 일치해야 한다."""
    store.add_quota_samples(
        ORG,
        CONN,
        "claude",
        [
            {
                "window_label": "5H",
                # 10:00+09:00 == 01:00Z
                "sampled_at": "2025-01-01T10:00:00+09:00",
                "used_percent": 10.0,
            },
            {
                "window_label": "5H",
                # 같은 순간의 UTC 표기 — PK dedupe로 무시돼야 한다
                "sampled_at": "2025-01-01T01:00:00+00:00",
                "used_percent": 99.0,
            },
            {
                "window_label": "5H",
                "sampled_at": "2025-01-01T02:00:00+00:00",
                "used_percent": 20.0,
            },
        ],
    )
    rows = store.list_quota_samples(ORG, provider_instance="claude")
    assert len(rows) == 2
    # 정규화된 UTC ISO로 저장돼 시간순 정렬이 성립한다
    assert rows[0]["sampled_at"] == "2025-01-01T01:00:00+00:00"
    assert rows[0]["used_percent"] == 10.0  # 첫 삽입이 이김
    assert rows[1]["sampled_at"] == "2025-01-01T02:00:00+00:00"
    # since 필터도 실제 시간 기준으로 동작
    assert (
        len(
            store.list_quota_samples(
                ORG, provider_instance="claude", since="2025-01-01T01:30:00+00:00"
            )
        )
        == 1
    )


def test_snapshot_org_isolation(store: Store) -> None:
    store.upsert_usage_snapshot(ORG, connector_id=CONN, provider_instance="claude")
    store.upsert_usage_snapshot("org-2", connector_id=CONN, provider_instance="claude")
    assert len(store.list_usage_snapshots(ORG)) == 1
    assert len(store.list_usage_snapshots("org-2")) == 1


# ---------- usage_quota_samples ----------


def test_quota_samples_dedupe_and_query(store: Store) -> None:
    samples = [
        {
            "window_label": "5H",
            "sampled_at": "2025-01-01T00:00:00+00:00",
            "used_percent": 10.0,
            "resets_at": "2025-01-01T05:00:00+00:00",
            "window_seconds": 18000.0,
        },
        {
            "window_label": "5H",
            "sampled_at": "2025-01-01T00:10:00+00:00",
            "used_percent": 20.0,
        },
    ]
    assert store.add_quota_samples(ORG, CONN, "claude", samples) == 2
    # 동일 PK 재삽입 → 무시
    assert store.add_quota_samples(ORG, CONN, "claude", samples[:1]) == 1
    rows = store.list_quota_samples(ORG, provider_instance="claude", window_label="5H")
    assert len(rows) == 2
    assert rows[0]["used_percent"] == 10.0
    assert rows[1]["sampled_at"] > rows[0]["sampled_at"]
    # since 필터
    assert (
        len(
            store.list_quota_samples(
                ORG, provider_instance="claude", since="2025-01-01T00:05:00+00:00"
            )
        )
        == 1
    )


# ---------- usage_token_daily ----------


def test_token_daily_upsert_replaces(store: Store) -> None:
    store.upsert_token_daily(
        ORG,
        CONN,
        "2025-01-01",
        "claude",
        "opus",
        input_tokens=100,
        output_tokens=50,
    )
    store.upsert_token_daily(
        ORG,
        CONN,
        "2025-01-01",
        "claude",
        "opus",
        input_tokens=200,
        output_tokens=60,
    )
    rows = store.list_token_daily(ORG, since_day="2025-01-01")
    assert len(rows) == 1
    assert rows[0]["input_tokens"] == 200  # 합산이 아니라 교체

    # 배치 upsert
    n = store.upsert_token_daily_rows(
        ORG,
        CONN,
        [
            {"day": "2025-01-02", "source": "codex", "model": "gpt-5", "input_tokens": 5},
            {"day": "2025-01-02", "source": "claude", "model": "opus", "output_tokens": 9},
        ],
    )
    assert n == 2
    totals = store.token_daily_totals(ORG, since_day="2025-01-01")
    by_key = {(r["day"], r["source"]): r for r in totals}
    assert by_key[("2025-01-01", "claude")]["input_tokens"] == 200
    assert by_key[("2025-01-02", "codex")]["input_tokens"] == 5


# ---------- usage_accounts / billing_screens / devstats ----------


def test_account_roundtrip(store: Store) -> None:
    store.upsert_usage_account(
        ORG, CONN, "claude", {"plan": "Max", "monthlyPrice": 200.0, "source": "api"}
    )
    row = store.get_usage_account(ORG, CONN, "claude")
    assert row is not None
    assert '"Max"' in row["account_json"]
    # JSON 문자열도 그대로 받는다
    store.upsert_usage_account(ORG, CONN, "codex", '{"plan": "Pro"}')
    assert len(store.list_usage_accounts(ORG)) == 2


def test_billing_screen_roundtrip(store: Store) -> None:
    store.upsert_usage_billing_screen(
        ORG, CONN, "claude", {"checkedAt": "2025-01-01", "plan": "Max"}
    )
    row = store.get_usage_billing_screen(ORG, CONN, "claude")
    assert row is not None and "Max" in row["reading_json"]


def test_devstats_roundtrip(store: Store) -> None:
    store.upsert_usage_devstats(
        ORG,
        CONN,
        {"login": "octocat", "merged30": 10},
        fx={"rates": {"KRW": 1400}, "date": "2025-01-01"},
        problem="",
        fetched_at="2025-01-01T00:00:00+00:00",
    )
    row = store.get_usage_devstats(ORG, CONN)
    assert row is not None
    assert "octocat" in row["devstats_json"]
    assert "KRW" in row["fx_json"]
    # problem만 갱신
    store.upsert_usage_devstats(ORG, CONN, problem="gh not installed")
    assert store.get_usage_devstats(ORG, CONN)["problem"] == "gh not installed"


# ---------- usage_alerts / alert_memory ----------


def test_alert_insert_and_list(store: Store) -> None:
    a1 = store.insert_usage_alert(
        ORG,
        kind="warning",
        connector_id=CONN,
        provider_instance="claude",
        window_label="5H",
        title="Claude 5H at 75%",
        body="Passed 70%.",
        fired_at="2025-01-01T01:00:00+00:00",
    )
    store.insert_usage_alert(
        ORG,
        kind="critical",
        provider_instance="codex",
        title="Codex 7D at 95%",
        fired_at="2025-01-01T02:00:00+00:00",
    )
    rows = store.list_usage_alerts(ORG)
    assert len(rows) == 2
    assert rows[0]["fired_at"] >= rows[1]["fired_at"]  # 최신순
    assert rows[0]["kind"] == "critical"
    assert a1["id"]
    # since 필터
    assert len(store.list_usage_alerts(ORG, since="2025-01-01T01:30:00+00:00")) == 1


def test_alert_memory_roundtrip(store: Store) -> None:
    assert store.get_usage_alert_memory(ORG, CONN) is None
    store.upsert_usage_alert_memory(
        ORG, CONN, {"sent": {"k": "2025-01-01T00:00:00+00:00"}, "last": {}}
    )
    row = store.get_usage_alert_memory(ORG, CONN)
    assert row is not None and "sent" in row["memory_json"]
    # 다른 connector는 별도 행
    store.upsert_usage_alert_memory("org-2", CONN, {"sent": {}, "last": {}})
    assert store.get_usage_alert_memory(ORG, CONN) is not None
    assert store.get_usage_alert_memory("org-2", CONN) is not None


# ---------- usage_prefs ----------


def test_prefs_defaults_and_partial_update(store: Store) -> None:
    assert store.get_usage_prefs(ORG, "user-1") is None
    row = store.upsert_usage_prefs(ORG, "user-1", hidden=["gemini"])
    assert row["hidden_json"] == '["gemini"]'
    assert row["chart_cost"] == 1  # 스키마 기본값
    assert row["row_order_json"] == "[]"
    # 부분 갱신 — hidden 유지, row_order만 변경
    row2 = store.upsert_usage_prefs(ORG, "user-1", row_order=["codex", "claude"])
    assert '"codex"' in row2["row_order_json"]
    assert row2["hidden_json"] == '["gemini"]'
    assert row2["chart_cost"] == 1
    # 플래그 토글
    row3 = store.upsert_usage_prefs(
        ORG, "user-1", show_unavailable=True, chart_cost=False, alert_settings={"warnAt": 80}
    )
    assert row3["show_unavailable"] == 1
    assert row3["chart_cost"] == 0
    assert "warnAt" in row3["alert_settings_json"]
    # 사용자별 분리
    assert store.get_usage_prefs(ORG, "user-2") is None


# ---------- usage_price_table / usage_service_health (전역) ----------


def test_price_table_roundtrip(store: Store) -> None:
    assert store.get_price_table() is None
    store.upsert_price_table(
        {"gpt-5": {"input": 1.25, "output": 10.0}},
        fetched_at="2025-01-01T00:00:00+00:00",
        source_url="https://example.com/prices.json",
    )
    row = store.get_price_table()
    assert row is not None
    assert "gpt-5" in row["prices_json"]
    assert row["source_url"] == "https://example.com/prices.json"
    # upsert 갱신
    store.upsert_price_table({"gpt-5": {"input": 2.0}})
    assert (
        "2.0" in store.get_price_table()["prices_json"]
        or '"input": 2.0' in store.get_price_table()["prices_json"]
    )


def test_service_health_roundtrip(store: Store) -> None:
    store.upsert_service_health(
        "anthropic",
        {"level": "ok", "components": []},
        fetched_at="2025-01-01T00:00:00+00:00",
    )
    store.upsert_service_health("openai", error="timeout")
    feeds = {r["feed"]: r for r in store.list_service_health()}
    assert set(feeds) == {"anthropic", "openai"}
    assert feeds["openai"]["error"] == "timeout"
    assert feeds["anthropic"]["feed_status_json"] != "{}"


def test_quota_samples_retention_prunes_old(store: Store) -> None:
    """보존기간(35d)보다 오래된 샘플은 최신 배치 삽입 시 정리된다."""
    now = datetime.now(UTC)
    old = (now - timedelta(days=40)).isoformat()
    fresh = now.isoformat()
    store.add_quota_samples(
        ORG, CONN, "claude",
        [{"window_label": "5H", "sampled_at": old, "used_percent": 1.0}],
    )
    # 과거 단독 배치는 그 시점 기준 cutoff라 방금 넣은 행은 유지된다.
    assert len(store.list_quota_samples(ORG, provider_instance="claude")) == 1
    store.add_quota_samples(
        ORG, CONN, "claude",
        [{"window_label": "5H", "sampled_at": fresh, "used_percent": 2.0}],
    )
    rows = store.list_quota_samples(ORG, provider_instance="claude")
    assert len(rows) == 1
    assert rows[0]["sampled_at"] == fresh
    assert rows[0]["used_percent"] == 2.0


def test_token_daily_keyset_after(store: Store) -> None:
    for day, model in (("2025-01-01", "a"), ("2025-01-02", "b"), ("2025-01-03", "c")):
        store.upsert_token_daily(
            ORG, CONN, day, "claude", model, input_tokens=10
        )
    first = store.list_token_daily(ORG, limit=1)
    assert first[0]["day"] == "2025-01-01"
    after = (
        first[0]["day"],
        first[0]["source"],
        first[0]["model"],
        first[0]["connector_id"],
    )
    second = store.list_token_daily(ORG, limit=1, after=after)
    assert second[0]["day"] == "2025-01-02"
