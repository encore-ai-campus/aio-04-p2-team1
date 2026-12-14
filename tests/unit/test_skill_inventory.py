"""skill_inventory 커넥터 측 테스트 — 스캔 규약(enabled/.disabled/hidden/
.trash), frontmatter 파싱, sync 해시 스로틀, payload의 skill_md 제외,
AGENTCENTER_SKILL_DIRS 파싱."""

from __future__ import annotations

import json
import os
from pathlib import Path

import connector.skill_inventory as si

_SKILL_MD = """---
name: demo
description: 데모 스킬
version: 1.2.3
allowed-tools: [Read, Bash]
tags:
- alpha
- beta
---
# Demo
본문 내용
"""


def _make_skill(root: Path, name: str, md: str | None = _SKILL_MD) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    if md is not None:
        (d / "SKILL.md").write_text(md, encoding="utf-8")
    (d / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    return d


def _src(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    root.mkdir()
    _make_skill(root, "alpha")
    _make_skill(root, "beta", md="# no frontmatter\n")
    _make_skill(root / ".disabled", "gamma")
    _make_skill(root / ".trash", "old-one")
    _make_skill(root / ".hidden-dir", "secret")
    (root / "not-a-dir.txt").write_text("x", encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# scan_source — enabled/.disabled/dot-dir 규약
# ---------------------------------------------------------------------------


def test_scan_source_enabled_disabled_hidden_trash(tmp_path):
    root = _src(tmp_path)
    reachable, skills = si.scan_source(root)
    assert reachable is True
    by_name = {s["name"]: s for s in skills}
    assert set(by_name) == {"alpha", "beta", "gamma"}
    assert by_name["alpha"]["enabled"] is True
    assert by_name["alpha"]["relpath"] == "alpha"
    assert by_name["gamma"]["enabled"] is False
    assert by_name["gamma"]["relpath"] == ".disabled/gamma"
    # dot-dir/.trash/파일은 스캔되지 않는다
    assert "old-one" not in by_name and "secret" not in by_name


def test_scan_source_missing_dir_unreachable(tmp_path):
    reachable, skills = si.scan_source(tmp_path / "nope")
    assert reachable is False and skills == []


def test_scan_skill_dir_payload_fields(tmp_path):
    root = _src(tmp_path)
    row = si.scan_skill_dir(root / "alpha", enabled=True, relpath="alpha")
    assert row["description"] == "데모 스킬"
    assert row["version"] == "1.2.3"
    assert row["allowed_tools"] == ["Read", "Bash"]
    assert row["frontmatter"]["tags"] == ["alpha", "beta"]
    assert row["has_skill_md"] is True
    assert row["parse_error"] is None
    assert row["file_count"] >= 2
    assert row["size_bytes"] > 0
    assert row["mtime"]
    # 서버는 SKILL.md 원문을 저장하지 않는다 — payload에 없어야 한다
    assert "skill_md" not in row


def test_scan_skill_dir_no_skill_md(tmp_path):
    d = tmp_path / "plain"
    d.mkdir()
    (d / "a.txt").write_text("x", encoding="utf-8")
    row = si.scan_skill_dir(d, enabled=True, relpath="plain")
    assert row["has_skill_md"] is False
    assert row["description"] == ""
    assert row["parse_error"] is None


# ---------------------------------------------------------------------------
# license 필드 — 있음/없음/64자 초과 절단
# ---------------------------------------------------------------------------


def test_scan_skill_dir_license_present(tmp_path):
    md = "---\nname: demo\nlicense: MIT\n---\nbody\n"
    d = _make_skill(tmp_path, "licensed", md=md)
    row = si.scan_skill_dir(d, enabled=True, relpath="licensed")
    assert row["license"] == "MIT"


def test_scan_skill_dir_license_missing_or_no_frontmatter(tmp_path):
    d = _make_skill(tmp_path, "nolicense", md="---\nname: demo\n---\nbody\n")
    row = si.scan_skill_dir(d, enabled=True, relpath="nolicense")
    assert row["license"] == ""
    d2 = tmp_path / "plain"
    d2.mkdir()
    (d2 / "a.txt").write_text("x", encoding="utf-8")
    row2 = si.scan_skill_dir(d2, enabled=True, relpath="plain")
    assert row2["license"] == ""


def test_scan_skill_dir_license_truncated_at_64(tmp_path):
    long_license = "A" * 80
    md = f"---\nlicense: {long_license}\n---\nbody\n"
    d = _make_skill(tmp_path, "longlic", md=md)
    row = si.scan_skill_dir(d, enabled=True, relpath="longlic")
    assert row["license"] == "A" * 64
    assert len(row["license"]) == 64

def test_frontmatter_bad_utf8_reports_parse_error(tmp_path):
    d = tmp_path / "bad"
    d.mkdir()
    (d / "SKILL.md").write_bytes(b"\xff\xfe\x00binary")
    row = si.scan_skill_dir(d, enabled=True, relpath="bad")
    assert row["has_skill_md"] is True
    assert row["parse_error"] == "SKILL.md is not utf-8 text"


# ---------------------------------------------------------------------------
# frontmatter 파싱 — 관대 파싱
# ---------------------------------------------------------------------------


def test_parse_frontmatter_variants():
    fm, err = si._parse_frontmatter(
        "---\nkey: value\nlist1:\n- a\n- b\ninline: [x, y]\nempty:\n---\nbody"
    )
    assert err is None
    assert fm["key"] == "value"
    assert fm["list1"] == ["a", "b"]
    assert fm["inline"] == ["x", "y"]
    assert fm["empty"] == []


def test_parse_frontmatter_block_scalars():
    fm, err = si._parse_frontmatter(
        "---\nname: ponytail\ndescription: >\n  first line\n  second line\n\n  third\n"
        "notes: |\n  keep\n  lines\nversion: 1.0.0\ntags:\n- a\n---\nbody"
    )
    assert err is None
    assert fm["description"] == "first line second line third"
    assert fm["notes"] == "keep\nlines"
    assert fm["version"] == "1.0.0"
    assert fm["tags"] == ["a"]
    assert si._fm_str(fm, "description") == "first line second line third"


def test_parse_frontmatter_no_block():
    fm, err = si._parse_frontmatter("# just markdown\n")
    assert fm == {} and err is None


# ---------------------------------------------------------------------------
# env 파싱
# ---------------------------------------------------------------------------


def test_parse_skill_dirs_env_default(monkeypatch, tmp_path):
    monkeypatch.delenv(si.SKILL_DIRS_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    dirs = si.parse_skill_dirs_env()
    assert set(dirs) == {"agents", "claude", "codex", "devin", "project"}
    assert dirs["agents"] == tmp_path / ".agents" / "skills"
    assert dirs["project"] == tmp_path / ".devin" / "skills"


def test_parse_skill_dirs_env_override(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    sep = os.pathsep
    raw = sep.join([f"mine={a}", str(b)])
    dirs = si.parse_skill_dirs_env(raw)
    assert dirs["mine"] == a
    assert "b" in dirs  # bare path → 디렉터리명


# ---------------------------------------------------------------------------
# SkillInventorySync — 해시 스로틀 + POST 계약
# ---------------------------------------------------------------------------


class _FakeHTTP:
    def __init__(self, status: int = 200):
        self.posts: list[tuple[str, dict]] = []
        self.status = status

    def post_json(self, path, payload, **kw):
        self.posts.append((path, payload))
        return self.status, {"skills": 2}


def test_sync_once_posts_and_throttles(tmp_path):
    root = _src(tmp_path)
    http = _FakeHTTP()
    syncer = si.SkillInventorySync(http, dirs={"test": root})
    first = syncer.sync_once()
    assert first["synced"] is True and first["skills"] == 2
    assert http.posts[0][0] == "/api/v1/connectors/self/skills/sync"
    payload = http.posts[0][1]
    src = payload["sources"][0]
    assert src["id"] == "test" and src["reachable"] is True
    assert all("skill_md" not in s for s in src["skills"])
    # 변경 없음 → 두 번째 호출은 POST하지 않는다
    second = syncer.sync_once()
    assert second["synced"] is False
    assert len(http.posts) == 1


def test_sync_once_resyncs_on_change(tmp_path):
    root = _src(tmp_path)
    http = _FakeHTTP()
    syncer = si.SkillInventorySync(http, dirs={"test": root})
    syncer.sync_once()
    # 스킬 추가 → 해시 변경 → 재POST
    _make_skill(root, "delta")
    third = syncer.sync_once()
    assert third["synced"] is True
    assert len(http.posts) == 2


def test_sync_once_http_failure_no_hash_update(tmp_path):
    root = _src(tmp_path)
    http = _FakeHTTP(status=500)
    syncer = si.SkillInventorySync(http, dirs={"test": root})
    out = syncer.sync_once()
    assert out["synced"] is False and out["status"] == 500
    # 실패 시 해시가 갱신되지 않아 다음 호출도 재시도한다
    http.status = 200
    out2 = syncer.sync_once()
    assert out2["synced"] is True
    assert len(http.posts) == 2


def test_sync_payload_json_serializable(tmp_path):
    root = _src(tmp_path)
    http = _FakeHTTP()
    syncer = si.SkillInventorySync(http, dirs={"test": root})
    syncer.sync_once()
    json.dumps(http.posts[0][1], ensure_ascii=False)  # 직렬화 가능해야 함
