"""skill-integrity-v2 — collector-side git upstream evidence (Python).

Own fixtures only. Repos are synthetic file layouts — the git binary is never
executed, matching the collector's read-only file parsing. See
docs/skill-integrity-v2.json.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from connector import skill_inventory as si
from connector.skill_git import upstream_evidence

COMMIT = "6e83444ffacecd38b93d1be8381967de84a427f6"


def _make_repo(
    root: Path,
    *,
    remote: str = "https://github.com/owner/demo.git",
    branch: str | None = "main",
    packed: bool = False,
    detached: bool = False,
) -> Path:
    """최소한의 `.git` 레이아웃을 손으로 만든다 — git 실행 없이."""
    gitdir = root / ".git"
    gitdir.mkdir(parents=True)
    (gitdir / "config").write_text(
        '[core]\n\tbare = false\n[remote "origin"]\n'
        f"\turl = {remote}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
    )
    if detached:
        (gitdir / "HEAD").write_text(f"{COMMIT}\n")
    else:
        assert branch is not None
        (gitdir / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
        if packed:
            (gitdir / "packed-refs").write_text(
                f"# pack-refs with: peeled fully-peeled sorted\n{COMMIT} refs/heads/{branch}\n"
            )
        else:
            ref = gitdir / "refs" / "heads" / branch
            ref.parent.mkdir(parents=True, exist_ok=True)
            ref.write_text(f"{COMMIT}\n")
    return root


def test_evidence_for_skill_in_repo_subdir(tmp_path):
    repo = _make_repo(tmp_path / "clone")
    skill = repo / "skills" / "demo"
    skill.mkdir(parents=True)
    ev = upstream_evidence(skill)
    assert ev == {
        "evidence": "git-metadata-v1",
        "remote_url": "https://github.com/owner/demo.git",
        "commit": COMMIT,
        "subpath": "skills/demo",
    }


def test_evidence_at_repo_root_has_dot_subpath(tmp_path):
    repo = _make_repo(tmp_path / "clone")
    ev = upstream_evidence(repo)
    assert ev is not None and ev["subpath"] == "."


def test_symlinked_skill_dir_resolves_into_clone(tmp_path):
    """실제 레이아웃: ~/.claude/skills/<name> → 심링크 → clone 안의 디렉터리."""
    repo = _make_repo(tmp_path / "anthropics-skills")
    real = repo / "skills" / "claude-api"
    real.mkdir(parents=True)
    links = tmp_path / ".claude" / "skills"
    links.mkdir(parents=True)
    alias = links / "claude-api"
    try:
        alias.symlink_to(real)
    except OSError:
        pytest.skip("symlink privilege unavailable on this host")
    ev = upstream_evidence(alias)
    assert ev is not None
    assert ev["subpath"] == "skills/claude-api"
    assert ev["commit"] == COMMIT


def test_packed_refs_fallback(tmp_path):
    repo = _make_repo(tmp_path / "clone", packed=True)
    ev = upstream_evidence(repo)
    assert ev is not None and ev["commit"] == COMMIT


def test_detached_head(tmp_path):
    repo = _make_repo(tmp_path / "clone", detached=True)
    ev = upstream_evidence(repo)
    assert ev is not None and ev["commit"] == COMMIT


def test_gitfile_worktree(tmp_path):
    """`.git`이 파일인 worktree — gitdir 포인터를 따라간다."""
    real_gitdir = tmp_path / "gitdirs" / "wt"
    real_gitdir.mkdir(parents=True)
    (real_gitdir / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/owner/demo.git\n'
    )
    (real_gitdir / "HEAD").write_text(f"{COMMIT}\n")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {real_gitdir}\n")
    ev = upstream_evidence(wt)
    assert ev is not None and ev["commit"] == COMMIT and ev["subpath"] == "."


def test_no_git_anywhere_returns_none(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert upstream_evidence(plain) is None


def test_unborn_branch_returns_none(tmp_path):
    repo = tmp_path / "clone"
    gitdir = repo / ".git"
    gitdir.mkdir(parents=True)
    (gitdir / "config").write_text('[remote "origin"]\n\turl = https://github.com/o/d.git\n')
    (gitdir / "HEAD").write_text("ref: refs/heads/main\n")  # loose도 packed도 없음
    assert upstream_evidence(repo) is None


def test_missing_origin_returns_none(tmp_path):
    repo = tmp_path / "clone"
    gitdir = repo / ".git"
    gitdir.mkdir(parents=True)
    (gitdir / "config").write_text('[remote "upstream"]\n\turl = https://github.com/o/d.git\n')
    (gitdir / "HEAD").write_text(f"{COMMIT}\n")
    assert upstream_evidence(repo) is None


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/owner/demo.git", "https://github.com/owner/demo.git"),
        ("https://token@github.com/owner/demo.git", "https://github.com/owner/demo.git"),
        ("https://user:pw@github.com/owner/demo.git", "https://github.com/owner/demo.git"),
        ("git@github.com:owner/demo.git", "git@github.com:owner/demo.git"),  # scp 계정명은 유지
    ],
)
def test_userinfo_is_stripped_before_reporting(tmp_path, url, expected):
    repo = _make_repo(tmp_path / "clone", remote=url)
    ev = upstream_evidence(repo)
    assert ev is not None
    assert ev["remote_url"] == expected
    assert "token" not in ev["remote_url"] and "pw" not in ev["remote_url"]


def test_nearest_git_wins_for_nested_clones(tmp_path):
    outer = _make_repo(tmp_path / "outer", remote="https://github.com/o/outer.git")
    inner = _make_repo(outer / "vendor" / "inner", remote="https://github.com/o/inner.git")
    inner_skill = inner / "skills" / "x"
    inner_skill.mkdir(parents=True)
    ev = upstream_evidence(inner_skill)
    assert ev is not None
    assert ev["remote_url"] == "https://github.com/o/inner.git"
    assert ev["subpath"] == "skills/x"


def test_head_ref_path_traversal_is_rejected(tmp_path):
    repo = tmp_path / "clone"
    gitdir = repo / ".git"
    gitdir.mkdir(parents=True)
    (gitdir / "config").write_text('[remote "origin"]\n\turl = https://github.com/o/d.git\n')
    (gitdir / "HEAD").write_text("ref: ../../etc/passwd\n")
    assert upstream_evidence(repo) is None


# ---- package_digest `.git` 제외 (서버/Rust byte parity) ---------------------


def test_digest_excludes_dotgit_tree(tmp_path):
    from agentcenter.services.extractor import ExtractedFile
    from agentcenter.services.skill_package import package_snapshot

    files = {"SKILL.md": b"---\nname: demo\n---\nx", "run.sh": b"echo hi"}
    root = tmp_path / "demo"
    root.mkdir()
    for rel, data in files.items():
        (root / rel).write_bytes(data)
    gitdir = root / ".git" / "objects" / "ab"
    gitdir.mkdir(parents=True)
    (gitdir / "cafe").write_bytes(b"object bytes that must not be hashed")
    (root / ".git" / "config").write_text("[core]\n\tbare = false\n")
    (root / ".git" / "HEAD").write_text(f"{COMMIT}\n")

    server = package_snapshot([ExtractedFile(p, d) for p, d in files.items()])
    assert si.package_digest(root) == server["package_sha256"]


def test_digest_excludes_dotgit_gitfile(tmp_path):
    root = tmp_path / "demo"
    root.mkdir()
    (root / "SKILL.md").write_bytes(b"---\nname: demo\n---\nx")
    (root / ".git").write_text("gitdir: /elsewhere\n")
    assert si.package_digest(root) is not None


def test_scan_row_includes_upstream_only_when_present(tmp_path):
    repo = _make_repo(tmp_path / "clone")
    skill = repo / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"---\nname: demo\n---\nx")
    row = si.scan_skill_dir(skill, enabled=True, relpath="demo")
    assert row["upstream"]["commit"] == COMMIT
    assert row["upstream"]["subpath"] == "skills/demo"

    plain = tmp_path / "plain"
    plain.mkdir()
    row2 = si.scan_skill_dir(plain, enabled=True, relpath="plain")
    assert "upstream" not in row2


def test_scan_source_through_symlinked_child_reports_evidence(tmp_path):
    """소스 디렉터리의 자식이 심링크여도 evidence가 실린다 — 실제 ~/.claude 레이아웃."""
    repo = _make_repo(tmp_path / "clone")
    real = repo / "skills" / "demo"
    real.mkdir(parents=True)
    (real / "SKILL.md").write_bytes(b"---\nname: demo\n---\nx")
    source = tmp_path / "source"
    source.mkdir()
    try:
        os.symlink(real, source / "demo")
    except OSError:
        pytest.skip("symlink privilege unavailable on this host")
    reachable, rows = si.scan_source(source)
    assert reachable and len(rows) == 1
    assert rows[0]["upstream"]["subpath"] == "skills/demo"


# ---- commondir + 심볼릭 링크 방어 + 캡 --------------------------------------


def test_linked_worktree_reads_commondir_config_and_refs(tmp_path):
    """연결된 worktree: config/refs는 공통 gitdir에, HEAD는 worktree gitdir에."""
    main_gitdir = tmp_path / "main" / ".git"
    (main_gitdir / "refs" / "heads").mkdir(parents=True)
    (main_gitdir / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/owner/demo.git\n'
    )
    (main_gitdir / "refs" / "heads" / "main").write_text(f"{COMMIT}\n")
    wt_gitdir = main_gitdir / "worktrees" / "wt"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "commondir").write_text("../..\n")
    (wt_gitdir / "HEAD").write_text("ref: refs/heads/main\n")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_gitdir}\n")
    ev = upstream_evidence(wt)
    assert ev is not None
    assert ev["commit"] == COMMIT
    assert ev["remote_url"] == "https://github.com/owner/demo.git"


def test_symlinked_metadata_files_are_skipped_fail_closed(tmp_path):
    """config가 유효한 파일을 가리키는 심볼릭 링크여도 따라가지 않는다 —
    링크를 읽으면 증거가 '성공적으로' 만들어지므로 None이 fail-closed의 증거다."""
    repo = _make_repo(tmp_path / "clone")
    elsewhere = tmp_path / "elsewhere-config"
    elsewhere.write_text('[remote "origin"]\n\turl = https://github.com/o/d.git\n')
    try:
        (repo / ".git" / "config").unlink()
        (repo / ".git" / "config").symlink_to(elsewhere)
    except OSError:
        pytest.skip("symlink privilege unavailable on this host")
    assert upstream_evidence(repo) is None


def test_symlinked_dotgit_dir_is_rejected(tmp_path):
    real = tmp_path / "realgit"
    real.mkdir()
    (real / "config").write_text('[remote "origin"]\n\turl = https://github.com/o/d.git\n')
    (real / "HEAD").write_text(f"{COMMIT}\n")
    repo = tmp_path / "clone"
    repo.mkdir()
    try:
        (repo / ".git").symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlink privilege unavailable on this host")
    assert upstream_evidence(repo) is None


def test_packed_refs_over_scan_cap_returns_none(tmp_path):
    repo = _make_repo(tmp_path / "clone", packed=True)
    packed = repo / ".git" / "packed-refs"
    # 주석 라인으로 16MB를 채우고 끝에 목표 ref를 둔다 — 상한 초과로 읽히지 않아야 한다.
    filler = "#" + "x" * 98 + "\n"
    with packed.open("w") as fh:
        written = 0
        while written < 17 * 1024 * 1024:
            fh.write(filler)
            written += len(filler)
        fh.write(f"{COMMIT} refs/heads/main\n")
    assert upstream_evidence(repo) is None


def test_percent_in_url_does_not_drop_evidence(tmp_path):
    """percent-encoding을 포함한 URL — configparser interpolation에 걸리면 안 된다."""
    repo = _make_repo(tmp_path / "clone", remote="https://github.com/owner/demo%20x.git")
    ev = upstream_evidence(repo)
    assert ev is not None
    assert ev["remote_url"] == "https://github.com/owner/demo%20x.git"


def test_strip_userinfo_preserves_host_port_verbatim():
    from connector.skill_git import _strip_userinfo

    assert _strip_userinfo("https://user@github.com:8443/o/d.git") == "https://github.com:8443/o/d.git"
    assert _strip_userinfo("https://user:pw@github.com/o/d.git") == "https://github.com/o/d.git"
    assert _strip_userinfo("https://github.com/o/d.git") == "https://github.com/o/d.git"
    assert _strip_userinfo("git@github.com:o/d.git") == "git@github.com:o/d.git"
    # 이중 @ — 마지막 @까지가 userinfo(WHATWG 의미)라 벗기면 안전하다.
    assert _strip_userinfo("https://a@b@github.com/o/d.git") == "https://github.com/o/d.git"
    assert _strip_userinfo("https://user@/o/d.git") is None  # host가 비면 malformed
