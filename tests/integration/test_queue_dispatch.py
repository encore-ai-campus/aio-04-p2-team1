"""IT-011/IT-012 — outbox·job 큐 디스패치 원자성 통합 테스트 (07_DB §8~§9).

API 없이 store 계층을 직접 검증한다:
- IT-011: 원장 변경+outbox enqueue가 한 tx — 발행 전 크래시를 시뮬레이션해도
  due_outbox에 행이 남아 새 워커가 재전달할 수 있다.
- IT-012: claim은 배타적(두 워커가 같은 job을 집지 않음), fencing_token으로
  stale 종료를 거부하고, lease 만료 job은 requeue 후 재claim된다.
"""

from __future__ import annotations

from agentcenter.store.db import Store


def test_outbox_survives_crash_and_dispatch(tmp_path) -> None:
    """원장+outbox 원자 enqueue → 미발행 상태로 '크래시' → 새 워커가 회수."""
    store = Store(tmp_path / "queue.db")
    try:
        # 원장 변경과 outbox enqueue를 같은 tx에서 — 발행(publish)은 아직 없다.
        with store.tx():
            job = store.create_job("scan.run", organization_id="org1", resource_id="res-1")
            outbox_id = store.enqueue_outbox(job["id"], "scan.queued", organization_id="org1")
        # '워커 크래시' — mark_outbox_published 호출 없이 프로세스 종료와 동일.
        due = store.due_outbox()
        assert any(r["id"] == outbox_id for r in due), "미발행 outbox가 보여야 한다"

        # 새 워커 프로세스가 같은 store를 열어 dispatch 재개.
        claimed = store.claim_job("scan.run", owner="worker-new")
        assert claimed is not None
        assert claimed["id"] == job["id"]
        assert claimed["state"] == "running"
        fence = int(claimed["fencing_token"])
        assert fence >= 1

        # 같은 kind 재claim — running job은 다시 집히지 않는다.
        assert store.claim_job("scan.run", owner="worker-new2") is None

        # outbox 발행 완료 표시 — 재호출도 무해(멱등).
        assert store.mark_outbox_published([outbox_id]) == 1
        assert store.mark_outbox_published([outbox_id]) == 0
        assert store.due_outbox() == []

        # 정상 종료 — 현재 fence로만 가능.
        assert store.finish_job(job["id"], fencing_token=fence, state="completed") is True
        # 중복 결과(재시도) — 이미 종료된 job은 fence가 맞아도 False.
        assert store.finish_job(job["id"], fencing_token=fence, state="completed") is False
    finally:
        store.close()


def test_claim_exclusive_and_lease_recovery(tmp_path) -> None:
    """두 워커의 순차 claim은 서로 다른 job을 집고, 만료 lease는 재큐된다."""
    store = Store(tmp_path / "queue2.db")
    try:
        j1 = store.create_job("collect.poll", organization_id="org1")
        j2 = store.create_job("collect.poll", organization_id="org1")

        c1 = store.claim_job("collect.poll", owner="w1")
        c2 = store.claim_job("collect.poll", owner="w2")
        assert c1 is not None and c2 is not None
        # 배타 claim — 같은 job을 두 워커가 동시에 집지 않는다.
        assert {c1["id"], c2["id"]} == {j1["id"], j2["id"]}
        fence1 = int(c1["fencing_token"])

        # w1이 크래시 — lease를 과거로 돌려 만료를 시뮬레이션.
        with store.tx() as c:
            c.execute(
                "UPDATE jobs SET lease_until='2000-01-01T00:00:00+00:00' WHERE id=?",
                (c1["id"],),
            )
        assert store.requeue_expired_jobs() >= 1
        row = store.get_job(c1["id"])
        assert row is not None and row["state"] == "queued"

        # 재claim — fencing_token이 증가한다.
        c3 = store.claim_job("collect.poll", owner="w3")
        assert c3 is not None and c3["id"] == c1["id"]
        assert int(c3["fencing_token"]) > fence1

        # stale fence — 이전 claim의 토큰으로 종료 시도 → 거부.
        assert store.finish_job(c1["id"], fencing_token=fence1, state="completed") is False
        # 현재 fence로는 성공.
        assert (
            store.finish_job(
                c1["id"],
                fencing_token=int(c3["fencing_token"]),
                state="failed",
                error_code="worker_error",
            )
            is True
        )
        row = store.get_job(c1["id"])
        assert row is not None and row["state"] == "failed"
        assert row["error_code"] == "worker_error"
    finally:
        store.close()
