"""runtime_feedback 스토어 테스트 (migration 12) — upsert 자연키·필터·org 격리."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentcenter.store.db import Store

ORG = "org-1"
RUN = "run-1"


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "feedback.db")
    yield s
    s.close()


def test_insert_then_list(store: Store) -> None:
    row = store.upsert_runtime_feedback(
        organization_id=ORG,
        run_id=RUN,
        message_id="m1",
        session_id="s1",
        rating=1,
        reason="helpful",
        comment="정확했어요",
        latency_ms=123,
        actor="user-1",
    )
    assert row["rating"] == 1
    assert row["reason"] == "helpful"
    assert row["comment"] == "정확했어요"
    assert row["latency_ms"] == 123
    assert row["actor"] == "user-1"
    assert row["session_id"] == "s1"
    assert row["created_at"]
    assert row["created_at"] == row["updated_at"]

    rows = store.list_runtime_feedback(organization_id=ORG)
    assert [r["id"] for r in rows] == [row["id"]]


def test_upsert_same_key_updates_single_row_and_preserves_created_at(
    store: Store,
) -> None:
    first = store.upsert_runtime_feedback(
        organization_id=ORG, run_id=RUN, message_id="m1", rating=1
    )
    second = store.upsert_runtime_feedback(
        organization_id=ORG,
        run_id=RUN,
        message_id="m1",
        rating=-1,
        reason="wrong",
        comment="틀렸어요",
    )
    assert second["id"] == first["id"]
    assert second["created_at"] == first["created_at"]
    assert second["rating"] == -1
    assert second["reason"] == "wrong"

    rows = store.list_runtime_feedback(organization_id=ORG)
    assert len(rows) == 1
    assert rows[0]["rating"] == -1


def test_rating_filter(store: Store) -> None:
    store.upsert_runtime_feedback(organization_id=ORG, run_id=RUN, message_id="m1", rating=1)
    store.upsert_runtime_feedback(organization_id=ORG, run_id=RUN, message_id="m2", rating=-1)
    up = store.list_runtime_feedback(organization_id=ORG, rating=1)
    down = store.list_runtime_feedback(organization_id=ORG, rating=-1)
    assert len(up) == 1 and up[0]["message_id"] == "m1"
    assert len(down) == 1 and down[0]["message_id"] == "m2"


def test_org_isolation(store: Store) -> None:
    store.upsert_runtime_feedback(organization_id="org-a", run_id=RUN, message_id="m1", rating=1)
    store.upsert_runtime_feedback(organization_id="org-b", run_id=RUN, message_id="m1", rating=-1)
    a = store.list_runtime_feedback(organization_id="org-a")
    b = store.list_runtime_feedback(organization_id="org-b")
    assert [r["rating"] for r in a] == [1]
    assert [r["rating"] for r in b] == [-1]
