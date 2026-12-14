"""Own metadata/vector fixtures only; no model, scanner or Skill execution."""

import copy
import hashlib
import uuid

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services import skill_candidates as service
from agentcenter.services.extractor import ExtractedFile
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.services.skill_package import package_snapshot, valid_package_metadata
from agentcenter.services.skill_search_math import BM25F
from agentcenter.store.db import Store


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "fixture-only")
    store = Store(tmp_path / "candidates.db")
    org = store.create_organization("Candidate fixtures")["id"]
    foreign = store.create_organization("Foreign")["id"]
    user = store.upsert_oidc_user("https://fixture.invalid", "viewer")
    store.ensure_membership(org, user["id"], role="viewer")
    token = "fixture-session-" + uuid.uuid4().hex
    store.create_session(user["id"], hash_token(token), org_id=org)
    app = create_app(Settings(mode="debug", db_path=tmp_path / "candidates.db"), store=store)
    yield store, org, foreign, app, {"Cookie": f"{SESSION_COOKIE}={token}"}
    store.close()


def version(store, org, name, *, text="", content=b"fixture", package=True, source_id=""):
    asset = store.create_asset(
        organization_id=org, name=name, asset_type="skill", source_id=source_id
    )
    manifest = {"description": text}
    if package:
        manifest["skill_package"] = package_snapshot([ExtractedFile("SKILL.md", content)])
    row = store.create_asset_version(
        asset_id=asset["id"],
        source_ref=uuid.uuid4().hex,
        content_hash=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
        manifest=manifest,
    )
    return asset, row


def test_keyword_search_is_scoped_and_no_translated_or_embedding_claims(env):
    store, org, foreign, _app, _headers = env
    _asset, target = version(store, org, "백업 복구", package=False)
    version(store, org, "unrelated", package=False)
    version(store, foreign, "백업 복구", package=False)
    result = service.search_candidates(store, org, query="백업")
    assert [r["version_id"] for r in result["items"]] == [target["id"]]
    assert result["model_execution"] is False and result["service_catalog_eligible"] is False
    row = result["items"][0]
    assert row["channels"]["keyword"]["raw_score"] > 0
    assert row["channels"]["keyword"]["model"] is None
    assert row["exact_duplicate"] is None and row["functional_duplicate"] == "unverified"
    assert "semantic_embedding" not in row["rule_evidence"]["reasons"]
    assert service.search_candidates(store, org, query="missing")["items"] == []


def test_exact_content_is_separate_from_legacy_identity_and_keyword_score(env):
    store, org, _foreign, _app, _headers = env
    _a, source = version(store, org, "alpha")
    _b, same = version(store, org, "unrelated")
    _c, different = version(store, org, "alpha alternate", content=b"different")
    result = service.search_candidates(store, org, source_version_id=source["id"])
    assert source["id"] not in {r["version_id"] for r in result["items"]}
    first = result["items"][0]
    assert first["version_id"] == same["id"] and first["exact_duplicate"] is True
    assert first["legacy_identity_match"] is False
    assert first["channels"]["keyword"]["raw_score"] == 0
    assert first["channels"]["keyword"]["rank"] is None
    assert (
        next(r for r in result["items"] if r["version_id"] == different["id"])["exact_duplicate"]
        is False
    )
    group = result["exact_duplicate_group"]
    recommendation = service.recommend_representative(
        store, org, group["version_ids"], group_kind=group["group_kind"]
    )
    assert recommendation["exact_content_group"] is True
    assert recommendation["service_representative_version_id"] is None
    assert recommendation["service_catalog_eligible"] is False
    assert recommendation["automatic_actions"] == []


def test_latest_versions_only_and_explicit_corpus_limit(env, monkeypatch):
    store, org, _foreign, _app, _headers = env
    asset, old = version(store, org, "backup old")
    new = store.create_asset_version(asset_id=asset["id"], source_ref="new", content_hash="new")
    version(store, org, "backup other")
    version(store, org, "backup third")
    monkeypatch.setattr(service, "MAX_ASSETS", 2)
    result = service.search_candidates(store, org, query="backup", limit=1)
    assert result["corpus_truncated"] is True and result["result_truncated"] is True
    assert result["corpus_assets_examined"] == 2
    ids = {r["id"] for r in store.latest_asset_versions([asset["id"]]).values()}
    assert ids == {new["id"]} and old["id"] not in ids


def test_profile_never_reads_stored_embeddings(env, monkeypatch):
    store, org, _foreign, _app, _headers = env
    _a, source = version(store, org, "backup")
    version(store, org, "backup alternate")
    original = service.similarity_profile
    seen = []

    def observed(v, a):
        assert "embedding" not in v
        seen.append(True)
        return original(v, a)

    monkeypatch.setattr(service, "similarity_profile", observed)
    assert service.search_candidates(store, org, source_version_id=source["id"])["items"]
    assert seen


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"query": " "},
        {"query": "!!!"},
        {"query": "x" * 2001},
        {"query": "x", "limit": 0},
        {"query": "x", "limit": True},
        {"query": "x", "limit": 21},
        {"query": "x", "method": "unknown"},
        {"query": "x", "source_version_id": "some-id"},
    ],
)
def test_search_validation(env, kwargs):
    with pytest.raises(service.CandidateError):
        service.search_candidates(env[0], env[1], **kwargs)


def test_review_ties_are_stable_and_similarity_does_not_create_exact_groups(env):
    store, org, _foreign, _app, _headers = env
    _a, left = version(store, org, "same", content=b"left")
    _b, right = version(store, org, "same", content=b"right")
    ids = [left["id"], right["id"]]
    first = service.recommend_representative(store, org, ids)
    assert first == service.recommend_representative(store, org, list(reversed(ids)))
    assert first["recommended_version_id"] == min(ids)
    assert first["exact_content_group"] is False
    with pytest.raises(service.CandidateError):
        service.recommend_representative(store, org, ids, group_kind="exact")


def test_representative_uses_current_report_metadata_not_license_or_claimed_official_flag(env):
    store, org, _foreign, _app, _headers = env
    _a, left = version(store, org, "first")
    _b, right = version(store, org, "second")
    stale = store.create_scan_report(
        organization_id=org,
        asset_version_id=left["id"],
        content_hash="stale",
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(stale["id"], status="completed", risk="low", completeness="complete")
    valid = store.create_scan_report(
        organization_id=org,
        asset_version_id=right["id"],
        content_hash=right["content_hash"],
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(valid["id"], status="completed", risk="low", completeness="complete")
    result = service.recommend_representative(store, org, [left["id"], right["id"]])
    assert result["recommended_version_id"] == right["id"]
    assert result["service_catalog_eligible"] is False
    assert all(r["service_catalog_eligible"] is False for r in result["members"])
    assert "verified_official_source" in result["unavailable_criteria"]
    newest = store.create_scan_report(
        organization_id=org,
        asset_version_id=right["id"],
        content_hash=right["content_hash"],
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(newest["id"], status="failed", risk="unknown", completeness="unknown")
    later = service.recommend_representative(store, org, [left["id"], right["id"]])
    assert not any(r["matching_complete_low_risk_scan"] for r in later["members"])


@pytest.mark.parametrize(
    "mutation",
    [
        lambda p: p.update(package_sha256="0" * 64),
        lambda p: p.update(policy="other"),
        lambda p: p.update(files=[]),
        lambda p: p["files"][0].update(size=True),
        lambda p: p["files"][0].update(path="../SKILL.md"),
        lambda p: p["files"][0].update(sha256="bad"),
    ],
)
def test_corrupted_package_metadata_never_counts_as_exact(mutation):
    package = package_snapshot([ExtractedFile("SKILL.md", b"fixture")])
    assert valid_package_metadata(package)
    broken = copy.deepcopy(package)
    mutation(broken)
    assert not valid_package_metadata(broken)
    assert (
        service.exact_content(
            {"manifest": {"skill_package": package}}, {"manifest": {"skill_package": broken}}
        )
        is None
    )


def vector(values, *, model="fixture-model", dimension=None):
    return {
        "vector": values,
        "model": model,
        "dimension": dimension or len(values),
        "input_hash": hashlib.sha256(b"own fixture").hexdigest(),
    }


def test_fixture_vector_and_rrf_scores_preserve_channels():
    semantic = service.vector_scores(vector([1, 0]), {"a": vector([1, 0]), "b": vector([0, 1])})
    assert semantic == {"a": 1, "b": 0}
    fused = service.fuse_scores({"a": 2.5, "b": 1.0, "outside": 99}, semantic, {"a", "b"})
    top = fused["hybrid_evidence"][0]
    assert top["id"] == "a" and top["fusion_score"] == pytest.approx(2 / 61)
    assert top["channels"]["keyword"] == {"rank": 1, "raw_score": 2.5}
    assert top["channels"]["embedding"] == {"rank": 1, "raw_score": 1.0}
    assert "outside" not in fused["hybrid"]
    docs = [
        {"id": "a", "name": "백업 복구", "description": "", "body": ""},
        {"id": "b", "name": "unrelated", "description": "", "body": ""},
    ]
    assert BM25F(docs).scores({"name": "백업", "description": "", "body": ""})["a"] > 0


@pytest.mark.parametrize(
    "bad",
    [
        vector([0, 0]),
        vector([float("nan"), 0]),
        vector([float("inf"), 0]),
        vector([1e308, 1e308]),
        vector([1, 0], model="different"),
        vector([1, 0, 0]),
        vector([1, 0], dimension=3),
        vector([True, 0]),
    ],
)
def test_invalid_vectors_never_fall_back(bad):
    with pytest.raises(service.CandidateError):
        service.vector_scores(vector([1, 0]), {"a": bad})


def domain_counts(store):
    return tuple(
        store._conn.execute(
            "SELECT (SELECT COUNT(*) FROM assets),(SELECT COUNT(*) FROM asset_versions),"
            " (SELECT COUNT(*) FROM scan_reports),(SELECT COUNT(*) FROM change_operations),"
            " (SELECT COUNT(*) FROM conflicts)"
        ).fetchone()
    )


def test_api_permissions_validation_unavailable_and_no_domain_writes(env):
    store, org, foreign, app, headers = env
    _a, own = version(store, org, "backup")
    _b, other = version(store, foreign, "foreign-secret")
    before = domain_counts(store)
    with TestClient(app) as client:
        assert client.get("/api/v1/skill-candidates?query=backup").status_code in (401, 403)
        result = client.get("/api/v1/skill-candidates?query=backup", headers=headers)
        assert result.status_code == 200 and result.json()["items"][0]["version_id"] == own["id"]
        for method in ("semantic", "hybrid"):
            unavailable = client.get(
                f"/api/v1/skill-candidates?query=backup&method={method}", headers=headers
            )
            assert unavailable.status_code == 503
            details = unavailable.json()["error"]["details"]
            assert details["items"] == [] and details["fallback_used"] is False
        hidden = client.get(
            f"/api/v1/skill-candidates?source_version_id={other['id']}", headers=headers
        )
        assert hidden.status_code == 404 and "foreign-secret" not in hidden.text
        for body in ({"version_ids": [own["id"], other["id"]]}, {"version_ids": [other["id"]]}):
            assert (
                client.post(
                    "/api/v1/skill-candidates/representative", json=body, headers=headers
                ).status_code
                == 404
            )
        for body in (
            {"version_ids": []},
            {"version_ids": [own["id"], own["id"]]},
            {"version_ids": [own["id"]], "group_kind": []},
            {"version_ids": [own["id"]], "service_catalog_eligible": True},
        ):
            assert (
                client.post(
                    "/api/v1/skill-candidates/representative", json=body, headers=headers
                ).status_code
                == 422
            )
        for query in ("", "?query=x&limit=0", "?query=x&limit=20.5", "?query=x&method=bad"):
            assert (
                client.get("/api/v1/skill-candidates" + query, headers=headers).status_code == 422
            )
        assert (
            client.post(
                "/api/v1/skill-candidates/representative", content=b"{", headers=headers
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/skill-candidates/representative", content=b"x" * 16385, headers=headers
            ).status_code
            == 413
        )
        allowed = client.post(
            "/api/v1/skill-candidates/representative",
            json={"version_ids": [own["id"]]},
            headers=headers,
        )
        assert allowed.status_code == 200 and allowed.json()["service_catalog_eligible"] is False
        after = domain_counts(store)
        assert before == after


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, "invalid"])
def test_invalid_fusion_scores_are_rejected(bad):
    with pytest.raises(service.CandidateError, match="search score"):
        service.fuse_scores({"a": bad}, {"a": 0.5}, {"a"})


def test_keyword_failure_cannot_become_mock_success(env, monkeypatch):
    _store, _org, _foreign, app, headers = env

    def broken(_self, _query):
        raise RuntimeError("fixture keyword failure")

    monkeypatch.setattr(service.BM25F, "scores", broken)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert (
            client.get("/api/v1/skill-candidates?query=backup", headers=headers).status_code == 500
        )
