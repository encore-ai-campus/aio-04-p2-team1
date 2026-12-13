"""English/Chinese translations of local Skill descriptions (korean-content-v2 extension).

One generation job produces description_ko/usage_ko plus description_en/description_zh in a
single model call; GET /skills items gain a ``translations`` object:

    "translations": {
      "en": {"state": "ready", "basis": "original|generated", "text": "...", "reason": null},
      "zh": {"state": "ready", "basis": "generated", "text": "...", "reason": null}
    }

Reads never call a model. Invalidation reuses the Korean lifecycle: the row is bound to the
package digest, so a changed package is stale with source_changed_since_generation.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient
from radar_gate_helpers import connect_seeded
from test_korean_generation import SKILL_MD, _collector_report, _inspection, _request
from test_local_skills import _cookie, _seed, _skill, _source, _sync, _sync_body

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.llm.provider import FakeProvider
from agentcenter.services import korean_generation as kg
from agentcenter.store.db import Store

D1 = "a" * 64
D2 = "b" * 64
EN = "A demo skill that formats Markdown tables."
ZH = "一个用于格式化 Markdown 表格的演示技能。"


# ---------------------------------------------------------------- attach (reads only)


class StrictStore:
    """Only the list read is allowed; every other attribute access fails."""

    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows

    def list_local_korean_latest(self, organization_id: str, *, config_version: str):
        return [r for r in self._rows if r.get("organization_id", "org1") == organization_id]

    def find_radar_skill_korean_by_digest(self, organization_id, package_sha256, config_version):
        return None

    def __getattr__(self, name: str):  # pragma: no cover - failure path
        raise AssertionError(f"unexpected store access: {name}")


def _row(**over: Any) -> dict[str, Any]:
    return {"id": "r1", "machine_id": "m1", "source_id": "claude", "name": "demo",
            "package_sha256": D1, "status": "completed",
            "description_ko": "마크다운 표를 정리하는 데모 스킬입니다.",
            "description_en": EN, "description_zh": ZH, **over}


def _item(**over: Any) -> dict[str, Any]:
    return {"machine_id": "m1", "source_id": "claude", "name": "demo",
            "package_sha256": D1, "description": "마크다운 표를 정리하는 스킬입니다.", **over}


@pytest.fixture(autouse=True)
def _no_assets(monkeypatch):
    """No catalog Asset matches in attach unit tests (exact-digest lookup returns nothing)."""
    monkeypatch.setattr(kg, "_asset_match_content", lambda _store, _org, _digest: None)


def _attach(rows, items, org: str = "org1"):
    store = StrictStore(rows)
    kg.attach_korean(store, org, items)  # type: ignore[arg-type]
    return [i["translations"] for i in items]


def test_generated_translations_bound_to_current_package():
    [t] = _attach([_row()], [_item()])
    assert t["en"] == {"state": "ready", "basis": "generated", "text": EN, "reason": None}
    assert t["zh"] == {"state": "ready", "basis": "generated", "text": ZH, "reason": None}


def test_english_original_is_ready_without_any_generation():
    [t] = _attach([], [_item(description="Formats Markdown tables nicely.")])
    assert t["en"]["state"] == "ready" and t["en"]["basis"] == "original"
    assert t["en"]["text"] == "Formats Markdown tables nicely." and t["en"]["reason"] is None
    # zh has no original and no generation: not ready, reason explains why.
    assert t["zh"]["state"] == "missing" and t["zh"]["text"] is None
    assert t["zh"]["reason"] == "not_generated"


def test_chinese_original_is_ready_without_any_generation():
    [t] = _attach([], [_item(description="一个格式化表格的演示技能。")])
    assert t["zh"] == {"state": "ready", "basis": "original",
                       "text": "一个格式化表格的演示技能。", "reason": None}
    assert t["en"]["state"] == "missing" and t["en"]["reason"] == "not_generated"


def test_english_original_wins_over_generated_text():
    [t] = _attach([_row()], [_item(description="Formats Markdown tables nicely.")])
    assert t["en"]["basis"] == "original"
    assert t["zh"]["basis"] == "generated" and t["zh"]["state"] == "ready"


def test_changed_package_is_stale():
    [t] = _attach([_row(package_sha256=D2)], [_item()])
    for lang in ("en", "zh"):
        assert t[lang]["state"] == "stale" and t[lang]["text"] is None
        assert t[lang]["reason"] == "source_changed_since_generation"


def test_missing_package_hash():
    [t] = _attach([], [_item(package_sha256="", description="테이블 정리 스킬입니다.")])
    assert t["en"]["reason"] == "package_hash_unavailable"
    assert t["zh"]["reason"] == "package_hash_unavailable"


@pytest.mark.parametrize(
    ("status", "reason"),
    [("reading", "generation_in_progress"), ("queued", "generation_in_progress"),
     ("running", "generation_in_progress"), ("failed", "generation_failed")],
)
def test_pending_and_failed_states_carry_reasons(status, reason):
    [t] = _attach([_row(status=status)], [_item()])
    for lang in ("en", "zh"):
        assert t[lang]["state"] == status and t[lang]["text"] is None
        assert t[lang]["reason"] == reason


def test_completed_row_missing_translation_text_is_not_ready():
    [t] = _attach([_row(description_en="", description_zh="")], [_item()])
    for lang in ("en", "zh"):
        assert t[lang]["state"] != "ready" and t[lang]["text"] is None
        assert t[lang]["reason"] is not None


def test_rows_of_other_machine_or_organization_are_not_reused():
    rows = [_row(machine_id="m2"), _row(organization_id="org2")]
    [t] = _attach(rows, [_item()])
    assert t["en"]["basis"] == "none" and t["en"]["reason"] == "not_generated"
    assert t["zh"]["text"] is None


# ---------------------------------------------------------------- generation job


@pytest.fixture()
def make_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    stores: list[Store] = []

    def _make(**over):
        db = tmp_path / f"tr{len(stores)}.db"
        store = Store(db)
        stores.append(store)
        settings = Settings(**{"mode": "debug", "db_path": db, "llm_model": "fake-model", **over})
        return store, create_app(settings=settings, store=store), settings

    yield _make
    for store in stores:
        store.close()


GOOD = {
    "description_ko": "Markdown 표를 정리하는 데모 스킬입니다. 표 형식을 일정하게 맞춰 줍니다.",
    "description_en": EN,
    "description_zh": ZH,
    "usage_ko": (
        "## 설치 방법\n\n다음 명령으로 전역 설치합니다.\n\n"
        "```bash\nnpx table-skill install --global\n```\n\n"
        "관리자 권한(root)으로 실행하지 마세요."
    ),
    "unverified": [],
}


def test_one_model_call_produces_all_languages():
    provider = FakeProvider([GOOD])
    out = kg.generate_details(provider, source_text="# Demo\nUse it.", source_kind="skill_md",
                              budget=None)
    assert len(provider.calls) == 1
    assert "description_en" in provider.calls[0]["system"]
    assert "description_zh" in provider.calls[0]["system"]
    assert out["description_en"] == EN and out["description_zh"] == ZH


def test_oversized_translation_is_dropped_not_truncated():
    provider = FakeProvider([{**GOOD, "description_en": "x" * (kg.DESCRIPTION_MAX_CHARS + 1)}])
    out = kg.generate_details(provider, source_text="# Demo\nUse it.", source_kind="skill_md",
                              budget=None)
    assert out["description_en"] == ""
    assert "description_en_invalid_text" in out["validation_reasons"]


def test_generation_flow_exposes_translations_in_skills_list(make_env, monkeypatch):
    provider = FakeProvider([GOOD])
    monkeypatch.setattr(kg, "_make_provider", lambda _settings: provider)
    store, app, settings = make_env(korean_private_skills="allow")
    oid, mid, _cid, cred, op, vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    with TestClient(app) as c:
        row = _skill("demo", package_sha256=digest, description="테이블을 정리하는 스킬입니다.")
        row["inspection"] = _inspection(digest)
        assert _sync(c, cred, _sync_body(_source("claude", [row]))).status_code == 200
        r = c.post("/api/v1/skills/korean-content/generate", json=_request(mid, digest),
                   headers=_cookie(op))
        # sync가 자동 접수 — 수동 POST는 활성 행 재사용.
        assert r.status_code == 200 and r.json()["created"] is False
        req_id = r.json()["request"]["request_id"]
        req = store.get_local_korean(req_id)
        _collector_report(c, cred, req["read_op_id"], SKILL_MD, digest, digest)
        req = store.get_local_korean(req_id)
        job = store.get_job(req["job_id"])
        kg.handle_skill_job(store, settings, job)
        req = store.get_local_korean(req_id)
        assert req["status"] == "completed"
        assert req["description_en"] == EN and req["description_zh"] == ZH

        item = next(i for i in c.get("/api/v1/skills", headers=_cookie(vw)).json()["items"]
                    if i["name"] == "demo")
        assert item["translations"]["en"] == {"state": "ready", "basis": "generated",
                                              "text": EN, "reason": None}
        assert item["translations"]["zh"] == {"state": "ready", "basis": "generated",
                                              "text": ZH, "reason": None}
    assert len(provider.calls) == 1  # one call per skill, all languages


def test_translations_become_stale_when_package_changes(make_env, monkeypatch):
    provider = FakeProvider([GOOD])
    monkeypatch.setattr(kg, "_make_provider", lambda _settings: provider)
    store, app, settings = make_env(korean_private_skills="allow")
    oid, mid, _cid, cred, op, vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    with TestClient(app) as c:
        row = _skill("demo", package_sha256=digest, description="테이블을 정리하는 스킬입니다.")
        row["inspection"] = _inspection(digest)
        assert _sync(c, cred, _sync_body(_source("claude", [row]))).status_code == 200
        req_id = c.post("/api/v1/skills/korean-content/generate", json=_request(mid, digest),
                        headers=_cookie(op)).json()["request"]["request_id"]
        req = store.get_local_korean(req_id)
        _collector_report(c, cred, req["read_op_id"], SKILL_MD, digest, digest)
        req = store.get_local_korean(req_id)
        kg.handle_skill_job(store, settings, store.get_job(req["job_id"]))

        # 검사 결과 없이 digest만 변경 — stale 판정만 검증한다. 자동 재생성이 켜져 있으면
        # sync가 새 digest의 생성을 곧장 접수해 상태가 reading이 되므로(의도된 동작 —
        # korean_generation._check_inspection 주석 참조), 여기서는 스위치를 꺼 자동 접수를 막는다.
        settings.korean_private_skills = "deny"
        row2 = _skill("demo", package_sha256=D2, description="테이블을 정리하는 스킬입니다.")
        assert _sync(c, cred, _sync_body(_source("claude", [row2]))).status_code == 200
        item = next(i for i in c.get("/api/v1/skills", headers=_cookie(vw)).json()["items"]
                    if i["name"] == "demo")
        assert item["translations"]["en"]["state"] == "stale"
        assert item["translations"]["en"]["reason"] == "source_changed_since_generation"
        assert item["translations"]["en"]["text"] is None


# ---------------------------------------------------------------- migration


def test_migration_28_fresh_and_upgrade(tmp_path):
    db = tmp_path / "m.db"
    store = Store(db)
    names = {
        r["name"]
        for r in store._conn.execute("PRAGMA table_info(local_skill_korean_content)").fetchall()
    }
    assert {"description_en", "description_zh"} <= names
    assert any(m["version"] == 28 and m["name"] == "local_korean_translations"
               for m in store.schema_migrations())
    store.close()

    raw = sqlite3.connect(db)
    raw.execute("ALTER TABLE local_skill_korean_content DROP COLUMN description_en")
    raw.execute("ALTER TABLE local_skill_korean_content DROP COLUMN description_zh")
    raw.execute("DELETE FROM schema_migrations WHERE version=28")
    raw.commit()
    raw.close()

    upgraded = Store(db)
    names = {
        r["name"]
        for r in upgraded._conn.execute(
            "PRAGMA table_info(local_skill_korean_content)").fetchall()
    }
    assert {"description_en", "description_zh"} <= names
    upgraded.close()

def test_japanese_is_not_chinese():
    from agentcenter.services.korean_generation import is_chinese_text

    assert is_chinese_text("日本語の説明です") is False
    assert is_chinese_text("这是一个中文描述的测试") is True
