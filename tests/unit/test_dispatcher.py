"""US3 디스패처 단위 테스트 — outbox 발행·job claim/finish/release 사이클.

T036의 store 수준 부분 커버: enqueue_outbox + dispatch_outbox_once,
publish 실패 재시도, run_dispatch_cycle의 handler 성공/실패/재시도/
no_handler 분기, fencing token 조건부 종료.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from agentcenter.store.db import Store
from agentcenter.store.util import _iso, _now
from agentcenter.workers.dispatcher import (
    dispatch_outbox_once,
    run_dispatch_cycle,
)


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


def _force_available(store: Store, job_id: str) -> None:
    """release_job의 지수 백오프(available_at 미래)를 테스트에서 즉시 해제."""
    with store.tx() as c:
        c.execute(
            "UPDATE jobs SET available_at=? WHERE id=?",
            (_iso(_now() - timedelta(seconds=1)), job_id),
        )


def test_outbox_publish_once(store: Store) -> None:
    store.enqueue_outbox("agg-1", "evt.one", organization_id="org1")
    store.enqueue_outbox("agg-2", "evt.two", organization_id="org1")
    published: list[dict] = []
    n = dispatch_outbox_once(store, published.append)
    assert n == 2
    assert len(published) == 2
    # published_at 기록됨 — 두 번째 실행은 발행할 게 없다.
    assert dispatch_outbox_once(store, published.append) == 0
    assert len(published) == 2


def test_outbox_publish_failure_retries(store: Store) -> None:
    store.enqueue_outbox("agg-1", "evt.flaky", organization_id="org1")

    def boom(row: dict) -> None:
        raise RuntimeError("broker down")

    assert dispatch_outbox_once(store, boom) == 0
    # 실패 행은 미발행으로 남아 재시도된다.
    assert len(store.due_outbox()) == 1

    ok: list[dict] = []
    assert dispatch_outbox_once(store, ok.append) == 1
    assert len(ok) == 1
    assert store.due_outbox() == []


def test_dispatch_cycle_success(store: Store) -> None:
    job = store.create_job("collect", organization_id="org1")
    seen: list[str] = []

    def handler(j: dict) -> None:
        seen.append(str(j["id"]))

    stats = run_dispatch_cycle(store, {"collect": handler})
    assert stats["claimed"] == 1
    assert stats["completed"] == 1
    assert stats["failed"] == 0
    assert seen == [job["id"]]
    assert store.get_job(job["id"])["state"] == "completed"  # type: ignore[index]


def test_dispatch_cycle_missing_handler_stays_queued(store: Store) -> None:
    """미등록 kind는 claim하지 않는다 — 다른 워커의 핸들러가 처리할 수
    있도록 queued로 남기고 no_handler로 소각하지 않는다."""
    job = store.create_job("unknown_kind", organization_id="org1")
    stats = run_dispatch_cycle(store, {})
    assert stats["claimed"] == 0
    row = store.get_job(job["id"])
    assert row is not None
    assert row["state"] == "queued"
    # 핸들러가 등록된 뒤의 사이클에서 정상 처리된다.
    seen: list[str] = []
    stats = run_dispatch_cycle(store, {"unknown_kind": lambda j: seen.append(str(j["id"]))})
    assert stats["claimed"] == 1
    assert stats["completed"] == 1
    assert seen == [job["id"]]


def test_dispatch_cycle_retry_then_fail(store: Store) -> None:
    job = store.create_job("flaky", organization_id="org1")

    def handler(j: dict) -> None:
        raise ValueError("transient")

    # 1·2차 실패: attempts<3 → release(재큐). 백오프를 테스트에서 해제.
    for expected_attempts in (1, 2):
        stats = run_dispatch_cycle(store, {"flaky": handler})
        assert stats["claimed"] == 1
        assert stats["failed"] == 0
        assert stats["requeued"] >= 1
        row = store.get_job(job["id"])
        assert row is not None and row["state"] == "queued"
        assert row["attempts"] == expected_attempts
        _force_available(store, job["id"])

    # 3차 실패: attempts=3 → finish failed.
    stats = run_dispatch_cycle(store, {"flaky": handler})
    assert stats["claimed"] == 1
    assert stats["failed"] == 1
    row = store.get_job(job["id"])
    assert row is not None
    assert row["state"] == "failed"
    assert row["error_code"] == "ValueError"


def test_dispatch_cycle_outbox_stats(store: Store) -> None:
    store.enqueue_outbox("agg-1", "evt.x", organization_id="org1")
    stats = run_dispatch_cycle(store, {})
    assert stats["outbox_published"] == 1


def test_finish_job_wrong_fence_rejected(store: Store) -> None:
    """stale fencing token은 finish/release를 거부한다 (UT-024)."""
    store.create_job("fenced", organization_id="org1")
    job = store.claim_job(lease_seconds=60, owner="w1")
    assert job is not None
    fence = int(job["fencing_token"])
    assert store.finish_job(str(job["id"]), fencing_token=fence + 999, state="completed") is False
    # 올바른 fence는 통과.
    assert store.finish_job(str(job["id"]), fencing_token=fence, state="completed") is True


def test_bounded_cycle_does_not_starve_preparation_behind_collection_backlog(store):
    for _ in range(5):
        store.create_job("collect", organization_id="org1")
    ready = store.create_job("prepare", organization_id="org1")
    seen = []
    stats = run_dispatch_cycle(
        store,
        {
            "collect": lambda job: seen.append(job["id"]),
            "prepare": lambda job: seen.append(job["id"]),
        },
        max_jobs_per_kind=1,
    )
    assert stats["completed"] == 2
    assert ready["id"] in seen
    assert len(store.list_jobs("org1", state="queued")) == 4


def test_uncapped_cycle_interleaves_kinds(store: Store) -> None:
    for _ in range(3):
        store.create_job("collect", organization_id="org1")
    ready = store.create_job("prepare", organization_id="org1")
    seen = []
    stats = run_dispatch_cycle(
        store,
        {
            "collect": lambda job: seen.append(job["id"]),
            "prepare": lambda job: seen.append(job["id"]),
        },
    )
    assert stats["completed"] == 4
    assert seen[1] == ready["id"]


def test_interactive_scan_runs_before_batch_backlog(store: Store) -> None:
    for _ in range(3):
        store.create_job("radar_collect", organization_id="org1")
    scan = store.create_job("asset_scan", organization_id="org1")
    seen = []
    stats = run_dispatch_cycle(
        store,
        {
            "radar_collect": lambda job: seen.append(job["id"]),
            "asset_scan": lambda job: seen.append(job["id"]),
        },
    )
    assert stats["completed"] == 4
    assert seen[0] == scan["id"]


def test_lane_requeue_isolation(store: Store) -> None:
    """한 lane의 사이클이 다른 lane이 실행 중인 만료 job을 재큐하지 않는다.

    레인 분리 워커에서 interactive lane은 batch kind를 복구하면 안 된다 —
    batch lane이 실행 중인 장시간 job의 lease가 만료돼도 interactive lane이
    그것을 queued로 되돌리면 같은 job이 중복 실행된다."""
    from datetime import timedelta

    from agentcenter.store.util import _iso, _now

    batch_job = store.create_job("radar_collect", organization_id="org1", resource_id="r")
    claimed = store.claim_job(kind="radar_collect", lease_seconds=1, owner="batchlane")
    assert claimed is not None
    # lease를 과거로 당겨 만료 시뮬레이션 — batch lane은 아직 실행 중이라고 가정.
    past = _iso(_now() - timedelta(seconds=10))
    with store.tx() as conn:
        conn.execute("UPDATE jobs SET lease_until=? WHERE id=?", (past, batch_job["id"]))

    # interactive lane 사이클 — batch kind를 모르는 핸들러 맵.
    run_dispatch_cycle(store, {"asset_scan": lambda job: None})
    row = store.get_job(str(batch_job["id"]))
    assert row["state"] == "running", "interactive lane이 batch job을 재큐했다"

    # batch lane 사이클 — 자기 kind는 복구해 같은 사이클에서 실행까지 간다.
    ran: list[str] = []

    def batch_handler(job: dict) -> None:
        ran.append(str(job["id"]))

    run_dispatch_cycle(store, {"radar_collect": batch_handler})
    assert ran == [str(batch_job["id"])], "batch lane이 자기 만료 job을 복구하지 못했다"


def test_empty_lane_requeues_nothing(store: Store) -> None:
    """빈 핸들러 맵의 사이클은 어떤 만료 job도 재큐하지 않는다.

    프로세스 분리 배포(AGENTCENTER_WORKER_KINDS)에서 한 프로세스의 lane이
    비어도 다른 프로세스가 실행 중인 job을 집어 중복 실행하면 안 된다."""
    from datetime import timedelta

    from agentcenter.store.util import _iso, _now

    job = store.create_job("radar_collect", organization_id="org1", resource_id="r")
    claimed = store.claim_job(kind="radar_collect", lease_seconds=1, owner="other-proc")
    assert claimed is not None
    past = _iso(_now() - timedelta(seconds=10))
    with store.tx() as conn:
        conn.execute("UPDATE jobs SET lease_until=? WHERE id=?", (past, job["id"]))

    run_dispatch_cycle(store, {})
    row = store.get_job(str(job["id"]))
    assert row["state"] == "running", "빈 lane이 다른 프로세스의 job을 재큐했다"
