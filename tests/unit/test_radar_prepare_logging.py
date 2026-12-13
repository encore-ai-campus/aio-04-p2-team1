"""radar_prepare의 withheld 로깅 — AssetImportError.reason과 detail이 보여야 한다.

실제 장애: type(error).__name__만 찍혀 로그가 전부 "AssetImportError"라
too_large인지 validation_failed인지 운영에서 구분할 수 없었다."""

from __future__ import annotations

import json
import logging

import pytest

from agentcenter.config import Settings
from agentcenter.services import radar_prepare
from agentcenter.services.catalog.errors import AssetImportError
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "prep.db")
    yield s
    s.close()


def _job(store, org):
    return store.create_job(
        radar_prepare.JOB_KIND,
        organization_id=org,
        resource_id=json.dumps({"repo": "o/r", "rules": radar_prepare.RULE_SET_VERSION}),
    )


def test_withheld_log_contains_reason_and_detail(store, monkeypatch, caplog):
    org = store.create_organization("org")
    monkeypatch.setattr(
        radar_prepare,
        "_candidates",
        lambda *a, **k: {
            "status": "completed",
            "commit_sha": "abc123",
            "candidates": [{"skill_path": ".agents/skills/x"}],
        },
    )

    def boom(*a, **k):
        raise AssetImportError("too_large", "body exceeds 52428800 bytes")

    monkeypatch.setattr(radar_prepare, "run_import", boom)
    monkeypatch.setattr(radar_prepare, "_default_fetch_url", lambda: (lambda url, **k: b""))
    job = _job(store, str(org["id"]))
    # running 상태·fencing을 맞추기 위해 claim한다
    claimed = store.claim_job(radar_prepare.JOB_KIND, owner="t", lease_seconds=60)
    assert claimed and claimed["id"] == job["id"]

    with caplog.at_level(logging.WARNING, logger="agentcenter.services.radar_prepare"):
        radar_prepare.handle_job(store, Settings(mode="debug", llm_model=""), claimed)

    lines = [r.getMessage() for r in caplog.records if "withheld" in r.getMessage()]
    assert lines, "withheld 로그가 없다"
    assert "reason=too_large" in lines[0]
    assert "body exceeds" in lines[0]
    assert "AssetImportError" not in lines[0].split("reason=")[1].split()[0]


def test_withheld_log_falls_back_to_type_for_plain_errors(store, monkeypatch, caplog):
    org = store.create_organization("org")
    monkeypatch.setattr(
        radar_prepare,
        "_candidates",
        lambda *a, **k: {
            "status": "completed",
            "commit_sha": "abc123",
            "candidates": [{"skill_path": ".agents/skills/x"}],
        },
    )

    def boom(*a, **k):
        raise RuntimeError("unexpected db explode")

    monkeypatch.setattr(radar_prepare, "run_import", boom)
    monkeypatch.setattr(radar_prepare, "_default_fetch_url", lambda: (lambda url, **k: b""))
    job = _job(store, str(org["id"]))
    claimed = store.claim_job(radar_prepare.JOB_KIND, owner="t", lease_seconds=60)
    assert claimed and claimed["id"] == job["id"]

    with caplog.at_level(logging.WARNING, logger="agentcenter.services.radar_prepare"):
        radar_prepare.handle_job(store, Settings(mode="debug", llm_model=""), claimed)

    lines = [r.getMessage() for r in caplog.records if "withheld" in r.getMessage()]
    assert lines and "reason=RuntimeError" in lines[0]
