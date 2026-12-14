"""UT-024 — jobs lease 큐·fencing token·outbox 단위 테스트.

Store 수준에서 claim→finish/release→재claim 흐름과 fencing token
무효화, lease 만료 복구(requeue_expired_jobs), outbox 발행 표시를 검증한다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "queue.db")
    yield s
    s.close()


def _past_iso() -> str:
    return (datetime.now(UTC) - timedelta(hours=1)).isoformat()


def test_claim_finish_fencing(store: Store) -> None:
    job = store.create_job("test.kind", organization_id="org1")
    assert job["state"] == "queued"
    assert job["fencing_token"] == 0

    claimed = store.claim_job()
    assert claimed is not None
    assert claimed["id"] == job["id"]
    assert claimed["state"] == "running"
    assert claimed["fencing_token"] == 1

    # 이미 running — 두 번째 claim은 다른 due job이 없어 None
    assert store.claim_job() is None

    # 잘못된 fencing token → False
    assert not store.finish_job(job["id"], fencing_token=99, state="completed")
    # 올바른 token → True
    assert store.finish_job(job["id"], fencing_token=1, state="completed")
    done = store.get_job(job["id"])
    assert done is not None and done["state"] == "completed"


def test_release_requeue_increments_fence(store: Store) -> None:
    job = store.create_job("test.kind")
    c1 = store.claim_job()
    assert c1 is not None and c1["fencing_token"] == 1

    # 재큐 — running→queued, lease 해제
    assert store.release_job(job["id"], fencing_token=1)
    row = store.get_job(job["id"])
    assert row is not None and row["state"] == "queued"

    # 재claim — fencing_token이 2로 증가
    c2 = store.claim_job()
    assert c2 is not None and c2["fencing_token"] == 2

    # 이전 claim의 fence(1)는 무효 — finish/release 모두 False
    assert not store.finish_job(job["id"], fencing_token=1, state="failed")
    assert not store.release_job(job["id"], fencing_token=1)
    # 현재 fence(2)로 종료
    assert store.finish_job(job["id"], fencing_token=2, state="failed")


def test_release_delay_backoff(store: Store) -> None:
    job = store.create_job("test.kind")
    c1 = store.claim_job()
    assert c1 is not None
    assert store.release_job(job["id"], fencing_token=1, delay_seconds=3600)
    # available_at이 미래 — 즉시 재claim 불가
    assert store.claim_job() is None


def test_requeue_expired_lease(store: Store) -> None:
    job = store.create_job("test.kind")
    c1 = store.claim_job(lease_seconds=60)
    assert c1 is not None and c1["state"] == "running"
    # running 중에는 claim 불가
    assert store.claim_job() is None

    # lease_until을 과거로 당겨 만료 시뮬레이션
    with store.tx() as conn:
        conn.execute("UPDATE jobs SET lease_until=? WHERE id=?", (_past_iso(), job["id"]))
    n = store.requeue_expired_jobs()
    assert n == 1
    row = store.get_job(job["id"])
    assert row is not None and row["state"] == "queued"

    # 만료된 워커의 fence는 무효 — 재claim 후 새 fence로만 종료 가능
    c2 = store.claim_job()
    assert c2 is not None and c2["fencing_token"] == 2
    assert not store.finish_job(job["id"], fencing_token=1, state="completed")
    assert store.finish_job(job["id"], fencing_token=2, state="completed")


def test_claim_kind_filter(store: Store) -> None:
    store.create_job("alpha")
    beta = store.create_job("beta")
    claimed = store.claim_job(kind="beta")
    assert claimed is not None and claimed["id"] == beta["id"]
    # beta는 running — alpha만 남아 kind 필터 없이 claim하면 alpha
    next_claim = store.claim_job()
    assert next_claim is not None and next_claim["kind"] == "alpha"


def test_outbox_due_and_publish(store: Store) -> None:
    oid = store.enqueue_outbox("agg-1", "job.completed", organization_id="org1")
    due = store.due_outbox()
    assert len(due) == 1 and due[0]["id"] == oid
    assert due[0]["published_at"] is None

    # 미발행 상태 재조회 — 아직 due
    assert len(store.due_outbox()) == 1
    assert store.mark_outbox_published([oid]) == 1
    # 발행 후 due에서 빠진다
    assert store.due_outbox() == []
    # 재호출은 무해(멱등) — published_at IS NULL 조건으로 0
    assert store.mark_outbox_published([oid]) == 0
