"""Package identity and registration boundary tests, no external execution."""

import hashlib

import pytest

from agentcenter.services.extractor import ExtractedFile, ExtractionError
from agentcenter.services.skill_package import package_snapshot
from agentcenter.services.skill_registration import registration_status


def test_package_order_wrapper_and_archive_independence():
    files = [ExtractedFile("SKILL.md", b"hello"), ExtractedFile("lib/a.py", b"data")]
    expected = package_snapshot(files)
    assert package_snapshot(list(reversed(files))) == expected
    assert (
        package_snapshot([ExtractedFile("repo-sha/" + f.path, f.content) for f in files])
        == expected
    )
    assert package_snapshot([*files, ExtractedFile("extra", b"")]) != expected
    assert package_snapshot([files[0], ExtractedFile("lib/a.py", b"changed")]) != expected
    assert package_snapshot([files[0], ExtractedFile("lib/b.py", b"data")]) != expected


@pytest.mark.parametrize("path", [
    "../bad", "/bad", "C:/bad", "a\\b", "NUL", "a:stream", "lib/a:stream", "CON/x",
])
def test_package_rejects_unsafe_paths(path):
    with pytest.raises(ExtractionError):
        package_snapshot([ExtractedFile("SKILL.md", b"x"), ExtractedFile(path, b"x")])


@pytest.mark.parametrize(
    "paths",
    [
        ["SKILL.md", "skill.md"],
        ["SKILL.md", "x", "x/y"],
        ["SKILL.md", "x", "x"],
        ["one/SKILL.md", "two/SKILL.md"],
    ],
)
def test_package_rejects_ambiguous_paths(paths):
    with pytest.raises(ExtractionError):
        package_snapshot([ExtractedFile(path, b"x") for path in paths])


@pytest.mark.parametrize(
    "manifest",
    [
        None,
        "{",
        "[]",
        [],
        {
            "service_catalog_eligible": True,
            "license": "MIT",
            "mode": "Live",
            "skill_package": {"package_sha256": "a" * 64},
        },
    ],
)
def test_manifest_cannot_grant_service_approval(manifest):
    result = registration_status({"manifest": manifest, "source_ref": "a" * 40})
    assert result["service_catalog_eligible"] is False
    assert "service_approval_unavailable" in result["registration_block_reasons"]


def test_hash_domain_is_not_archive_sha256():
    result = package_snapshot([ExtractedFile("SKILL.md", b"x")])
    assert result["package_sha256"] != hashlib.sha256(b"x").hexdigest()
    assert result["files"] == [
        {"path": "SKILL.md", "size": 1, "sha256": hashlib.sha256(b"x").hexdigest()}
    ]
