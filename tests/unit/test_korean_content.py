"""Small own-fixture coverage of read-only content and static validation."""

import copy
import hashlib
import json
import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.api.routers.radar import _summary_lines
from agentcenter.config import Settings
from agentcenter.radar import pipeline
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services import korean_content as content
from agentcenter.services import readme_analysis
from agentcenter.services.korean_contract import Violation, decode, validate_content
from agentcenter.store.catalog_domain import analysis as analysis_store
from agentcenter.store.db import Store

LINES = [
    "사용자가 직접 도구의 설정을 확인합니다.",
    "명령과 옵션을 원문 그대로 유지합니다.",
    "파일 업로드와 자동 실행을 금지합니다.",
]
USAGE = "사용자가 직접 `tool --safe` 명령을 사용합니다. 파일 업로드를 금지합니다."


@pytest.fixture()
def env(tmp_path, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("external generation or artifact read is forbidden")

    for name in ("_tr_mymemory", "_chat_json", "translate_lines_en", "translate_lines_ko"):
        monkeypatch.setattr(pipeline, name, forbidden)
    monkeypatch.setattr(readme_analysis, "run_readme_analysis", forbidden)
    monkeypatch.setattr(readme_analysis, "resolve_readme_input", forbidden)
    monkeypatch.setenv("AGENTCENTER_API_KEY", "fixture-only")
    store = Store(tmp_path / "content.db")
    org = store.create_organization("Owned content")["id"]
    foreign = store.create_organization("Foreign")["id"]
    user = store.upsert_oidc_user("https://fixture.invalid", "content-viewer")
    store.ensure_membership(org, user["id"], role="viewer")
    token = "content-" + uuid.uuid4().hex
    store.create_session(user["id"], hash_token(token), org_id=org)
    from radar_gate_helpers import connect_owned

    connect_owned(store, org, user["id"])
    app = create_app(Settings(mode="debug", db_path=tmp_path / "content.db"), store=store)
    yield store, org, foreign, app, {"Cookie": f"{SESSION_COOKIE}={token}"}
    store.close()


def asset_version(store, org, source):
    asset = store.create_asset(organization_id=org, name="fixture", asset_type="skill")
    version = store.create_asset_version(
        asset_id=asset["id"],
        source_ref="a" * 40,
        content_hash=hashlib.sha256(b"archive").hexdigest(),
        manifest={"readme": {"text": source}},
    )
    return asset, version


def analysis(store, org, version, **over):
    values = {
        "organization_id": org,
        "asset_version_id": version["id"],
        "status": "completed",
        "source_hash": version["content_hash"],
        "summary": json.dumps(
            {"text": "\n".join(LINES), "usage_ko": USAGE, "fields": {"purpose": LINES[0]}},
            ensure_ascii=False,
        ),
        "translation": USAGE,
        "model_version": "stored+analysis=" + content.ANALYSIS_CONFIG_VERSION,
    }
    values.update(over)
    return store.create_readme_analysis(**values)


@pytest.mark.parametrize(
    "source",
    [
        "Do not upload files. Use `tool --safe`.",
        "禁止上传文件。请使用 `tool --safe`。",
        "사용자가 직접 `tool --safe` 명령을 사용하며 파일 업로드를 금지합니다.",
    ],
)
def test_existing_results_are_displayable_but_not_semantically_approved(env, source):
    store, org, _foreign, app, headers = env
    asset, version = asset_version(store, org, source)
    saved = analysis(store, org, version)
    before = store._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    with TestClient(app) as client:
        r = client.get(f"/api/v1/assets/{asset['id']}/korean-content", headers=headers)
        assert r.status_code == 200
        result = r.json()
        assert result["analysis_id"] == saved["id"]
        assert result["generation_status"] == "completed"
        assert result["summary_ko"] == LINES and result["usage_ko"] == USAGE
        assert (
            result["review_status"] == "needs_review"
            and result["semantic_fidelity"] == "unverified"
        )
        assert result["service_catalog_eligible"] is False
        assert result["source_text_sha256"] == hashlib.sha256(source.encode()).hexdigest()
        assert result["archive_sha256"] == version["content_hash"]
        assert "generation_text_hash_binding_unverified" in result["validation_reasons"]
        assert result["model_execution"] is False and result["external_api_called"] is False
        assert store._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == before


def test_latest_failure_and_stale_result_are_preserved(env, monkeypatch):
    # Identical clock readings and reverse-sorted random IDs must not change insertion order.
    monkeypatch.setattr(analysis_store, "_now", lambda: datetime(2026, 12, 10, tzinfo=UTC))
    ids = iter(["z" * 32, "a" * 32, "0" * 32])
    monkeypatch.setattr(analysis_store, "_new_id", lambda: next(ids))
    store, org, _foreign, _app, _headers = env
    asset, version = asset_version(store, org, "Do not upload. Use `tool --safe`.")
    analysis(store, org, version, source_hash="outdated")
    assert content.get_asset_content(store, org, asset["id"])["content_state"] == "stale"
    failed = analysis(store, org, version, status="failed")
    result = content.get_asset_content(store, org, asset["id"])
    assert result["analysis_id"] == failed["id"] and result["content_state"] == "failed"
    analysis(store, org, version, summary='{"text": "a", "text": "b"}')
    assert (
        "stored_summary_invalid_json"
        in content.get_asset_content(store, org, asset["id"])["validation_reasons"]
    )


def test_missing_source_or_result_never_fetches_artifact(env):
    store, org, _foreign, _app, _headers = env
    asset, _version = asset_version(store, org, None)
    result = content.get_asset_content(store, org, asset["id"])
    assert result["content_state"] == "missing" and result["source_text_sha256"] is None
    assert "inline_source_unavailable" in result["validation_reasons"]


def test_language_fallback_shape_and_command_checks():
    source = "Do not upload files. Use `tool --safe` and --dry-run."
    result = content.evaluate_content(
        source=source,
        summary=LINES[:2],
        usage="업로드합니다.",
        translation=source,
        generation_status="completed",
        binding="matched",
    )
    assert result["content_state"] == "original_fallback"
    assert {
        "summary_three_items",
        "usage_protected_tokens_missing",
        "negative_marker_missing",
        "usage_option_missing",
    } <= set(result["validation_reasons"])
    invalid = content.evaluate_content(source=None, summary=["\ud800"] * 3, usage={})
    json.dumps(invalid, ensure_ascii=False).encode("utf-8")
    assert invalid["validation_status"] == "issues"


def test_read_paths_are_authorized_and_do_not_translate(env):
    store, org, foreign, app, headers = env
    asset, _own = asset_version(store, org, "owned source")
    foreign_asset, foreign_version = asset_version(store, foreign, "private foreign source")
    snapshot = store.save_radar_snapshot("claude", "2026-12-09", {})
    source = "Do not upload files.\r\nUse `tool --safe`."
    store.add_radar_item(
        snapshot,
        {
            "rank": 1,
            "repo_full_name": "owner/fixture",
            "readme_excerpt": source,
            "description": "fixture",
            "content_hash": pipeline.content_hash("fixture", source),
            "summary_en": "one\ntwo\nthree",
            "summary_zh": "一\n二\n三",
            "summary_ko": "\n".join(LINES),
            "summary_status": "ok",
        },
    )
    with TestClient(app) as client:
        assert client.get(f"/api/v1/assets/{asset['id']}/korean-content").status_code in (401, 403)
        assert (
            client.get(
                f"/api/v1/assets/{foreign_asset['id']}/korean-content", headers=headers
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v1/assets/{asset['id']}/korean-content?version_id={foreign_version['id']}",
                headers=headers,
            ).status_code
            == 404
        )
        r = client.get("/api/v1/radar/korean-content?repo=owner/fixture", headers=headers)
        assert r.status_code == 200
        assert r.json()["source_scope"] == "sanitized_readme_excerpt"
        assert r.json()["source_binding"] == "matched" and r.json()["usage_ko"] is None
        assert r.json()["current_prompt_sha256"] and r.json()["generation_prompt_sha256"] is None
        assert (
            client.get(
                "/api/v1/radar/korean-content?repo=missing/repo", headers=headers
            ).status_code
            == 404
        )
        assert _summary_lines({"summary_en": "한국어 원문"}, "en", translate=True) == [
            "한국어 원문"
        ]


def contract_fixture():
    source = {
        "text": "Do not upload files. Use `tool --safe`.",
        "commands": ["tool --safe"],
        "protected_literals": ["--safe"],
        "constraints": [{"id": "c1", "kind": "must_not", "quote": "Do not upload files."}],
    }
    payload = {
        "usage_ko": USAGE,
        "usage_evidence_ids": ["e1"],
        "summary_ko": LINES,
        "key_features": [{"text_ko": LINES[0], "evidence_ids": ["e1"]}],
        "categories": ["inspection"],
        "commands": [{"literal": "tool --safe", "evidence_id": "e1"}],
        "constraints": [
            {
                "id": "c1",
                "kind": "must_not",
                "source_quote": "Do not upload files.",
                "translation_ko": "파일 업로드를 금지합니다.",
                "evidence_id": "e1",
            }
        ],
        "evidence": [
            {"id": "e1", "char_start": 0, "char_end": len(source["text"]), "quote": source["text"]}
        ],
        "omissions": [],
    }
    return source, payload


def test_stored_analysis_fields_are_exposed_with_bounds(env):
    store, org, _foreign, app, headers = env
    asset, version = asset_version(store, org, "Do not upload files. Use `tool --safe`.")
    fields = {
        "purpose": LINES[0],
        "features": ["파일 검사", "보고서 생성"],
        "prerequisites": [],
        "install_scope": "사용자 범위",
        "config_items": ["config.toml"],
        "code_notes": "",
        "permissions": ["파일 읽기"],
        "constraints": ["업로드 금지"],
        "license": "MIT",
    }
    analysis(
        store,
        org,
        version,
        summary=json.dumps(
            {"text": "\n".join(LINES), "usage_ko": USAGE, "fields": fields},
            ensure_ascii=False,
        ),
    )
    with TestClient(app) as client:
        result = client.get(
            f"/api/v1/assets/{asset['id']}/korean-content", headers=headers
        ).json()
    assert result["analysis_fields"]["features"] == ["파일 검사", "보고서 생성"]
    assert result["analysis_fields"]["permissions"] == ["파일 읽기"]
    assert result["analysis_fields"]["license"] == "MIT"
    assert result["analysis_fields"]["prerequisites"] == []
    assert result["analysis_fields"]["code_notes"] in (None, "")
    states = result["detail_field_states"]
    assert states["features"] == "korean_present"
    assert states["license"] == "language_unverified"
    assert states["prerequisites"] == "missing"
    assert "license_invalid_text" not in result["validation_reasons"]


def test_oversized_analysis_field_is_dropped_not_truncated(env):
    store, org, _foreign, app, headers = env
    asset, version = asset_version(store, org, "source")
    fields = {"purpose": "p", "license": "x" * 9000}
    analysis(
        store,
        org,
        version,
        summary=json.dumps({"text": "t", "fields": fields}, ensure_ascii=False),
    )
    with TestClient(app) as client:
        result = client.get(
            f"/api/v1/assets/{asset['id']}/korean-content", headers=headers
        ).json()
    assert result["analysis_fields"]["license"] is None
    assert "license_invalid_text" in result["validation_reasons"]
    assert result["detail_field_states"]["license"] == "missing"


def test_track_a_static_contract_reuse_still_requires_semantic_review():
    source, payload = contract_fixture()
    assert validate_content(source, decode(json.dumps(payload))) == ["semantic_fidelity_unverified"]
    for field, value in (
        ("summary_ko", LINES[:2]),
        ("commands", []),
        ("usage_ko", "업로드합니다. `tool --safe` --safe"),
    ):
        changed = copy.deepcopy(payload)
        changed[field] = value
        with pytest.raises(Violation):
            validate_content(source, changed)
    with pytest.raises(Violation):
        decode('{"x":NaN}')
    with pytest.raises(Violation):
        decode("{" * 9)


def test_radar_details_read_stored_reason_list() -> None:
    """레이더 상세 생성 기록의 저장 사유 목록도 목록으로 읽는다 — 빈 목록이 잘못된 JSON 사유로
    바뀌지 않고, 저장된 사유는 그대로 이어진다."""
    from agentcenter.services.korean_content import _radar_content_with_details

    row = {"readme_excerpt": "", "summary_en": "", "summary_zh": "", "summary_ko": ""}
    base = {"status": "completed", "source_text": "", "usage_ko": "", "description_ko": ""}
    empty = _radar_content_with_details(row, {**base, "validation_reasons_json": "[]"})
    assert "stored_validation_invalid_json" not in empty["validation_reasons"]
    kept = _radar_content_with_details(
        row, {**base, "validation_reasons_json": '["source_truncated"]'}
    )
    assert "source_truncated" in kept["validation_reasons"]
    broken = _radar_content_with_details(row, {**base, "validation_reasons_json": "{}"})
    assert "stored_validation_invalid_json" in broken["validation_reasons"]
