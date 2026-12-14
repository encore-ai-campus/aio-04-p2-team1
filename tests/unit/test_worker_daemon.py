"""worker 데몬 레인 분리 단위 테스트 — 배치 lane의 장시간 job이
대화형 lane(scan/import)을 막지 않는다는 기아 해소 계약."""

from __future__ import annotations

import threading
import time

import pytest

from agentcenter.store.db import Store
from agentcenter.workers import daemon


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


def test_batch_job_does_not_block_interactive_scan(store: Store, monkeypatch) -> None:
    """radar_collect가 실행 중인 동안에도 asset_scan이 완료된다.

    기아 재현: 단일 스레드 디스패처는 실행 중인 긴 배치 job이 끝날 때까지
    scan을 claim하지 못한다 — 레인 분리 후에는 병렬로 진행해야 한다."""
    batch_started = threading.Event()
    batch_release = threading.Event()
    scan_done = threading.Event()

    def slow_batch(job: dict) -> None:
        batch_started.set()
        batch_release.wait(timeout=30)

    def fast_scan(job: dict) -> None:
        scan_done.set()

    monkeypatch.setattr(
        daemon,
        "default_handlers",
        lambda store, settings: {"radar_collect": slow_batch, "asset_scan": fast_scan},
    )
    for fn in (
        "_maybe_enqueue_daily_radar",
        "_maybe_purge_conversations",
        "_maybe_embed_conversations",
    ):
        monkeypatch.setattr(daemon, fn, lambda *a, **k: None)

    store.create_job("radar_collect", organization_id="org1", resource_id="claude")

    stopping = {"flag": False}
    t = threading.Thread(
        target=daemon.run_forever,
        args=(store, None),
        kwargs={
            "poll_seconds": 0.05,
            "should_stop": lambda: stopping["flag"],
        },
        daemon=True,
    )
    t.start()
    try:
        assert batch_started.wait(timeout=10), "batch lane never started"
        # 사용자가 레이더 수집 실행 중에 검사를 누른다 — 이때 큐잉.
        scan_job = store.create_job("asset_scan", organization_id="org1", resource_id="v1")
        # batch가 여전히 실행 중인 동안 scan이 완료되어야 한다.
        assert scan_done.wait(timeout=10), "scan starved behind in-flight batch job"
        # handler 반환 직후 finish_job이 커밋될 때까지 짧게 폴링 — 완료 기록 경쟁 회피.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = store.get_job(str(scan_job["id"]))
            if row["state"] == "completed":
                break
            time.sleep(0.02)
        assert row["state"] == "completed"
    finally:
        batch_release.set()
        stopping["flag"] = True
        t.join(timeout=15)


def test_batch_lane_reaps_orphaned_korean_rows(store: Store, monkeypatch) -> None:
    """backing job이 종료됐는데 running+text로 남은 korean 요청 행을 데몬이 정리한다.

    핸들러의 최종 정리 경로가 실행되지 않는 죽음(lease_exhausted, 최종 마킹 UPDATE
    실패)이면 행이 source text와 함께 영구 고립된다 — 배치 lane 사이클의 reaper가
    text를 지우고 failed로 전이해야 한다."""
    from agentcenter.services import korean_generation as kg

    monkeypatch.setattr(daemon, "default_handlers", lambda store, settings: {})
    for fn in (
        "_maybe_enqueue_daily_radar",
        "_maybe_purge_conversations",
        "_maybe_embed_conversations",
    ):
        monkeypatch.setattr(daemon, fn, lambda *a, **k: None)

    # 고립 재현: 요청 행은 running+text, backing job은 이미 종료 failed.
    row, _op = store.create_local_korean_request(
        "org1",
        machine_id="m1",
        source_id="claude",
        name="demo",
        package_sha256="a" * 64,
        config_version=kg.CONFIG_VERSION,
        requested_by="u",
    )
    job = store.create_job(kg.SKILL_JOB_KIND, organization_id="org1", resource_id=row["id"])
    store.update_local_korean(
        row["id"], status="running", pending_source_text="# Demo\nUse it.",
        job_id=str(job["id"]),
    )
    claimed = store.claim_job(kind=kg.SKILL_JOB_KIND, lease_seconds=60, owner="w1")
    assert claimed is not None
    assert store.finish_job(
        job["id"], fencing_token=int(claimed["fencing_token"]), state="failed",
        error_code="RuntimeError",
    )

    stopping = {"flag": False}
    t = threading.Thread(
        target=daemon.run_forever,
        args=(store, None),
        kwargs={"poll_seconds": 0.05, "should_stop": lambda: stopping["flag"]},
        daemon=True,
    )
    t.start()
    try:
        deadline = time.monotonic() + 10
        reaped = None
        while time.monotonic() < deadline:
            reaped = store.get_local_korean(row["id"])
            if reaped["status"] == "failed":
                break
            time.sleep(0.05)
        assert reaped is not None and reaped["status"] == "failed", (
            "batch lane reaper did not clean the orphaned row"
        )
        assert reaped["pending_source_text"] == ""
        assert reaped["failure_reason"] == "job_interrupted"
    finally:
        stopping["flag"] = True
        t.join(timeout=15)
