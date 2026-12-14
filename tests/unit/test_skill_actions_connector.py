"""skill_actions 커넥터 측 보안 계약 테스트 — skills_dir 무시,
claim_token 패스스루, commit_sha 검증, 트리/멤버 상한, 심볼릭 링크
디렉터리 거부, 상대 경로 보고, tarball 캡.

서버 측 계약은 tests/unit/test_skill_actions.py(서버 에이전트 소유)가
커버한다 — 여기서는 커넥터만 검증하고 네트워크/git은 모킹한다."""

from __future__ import annotations

import io
import logging
import tarfile
from pathlib import Path

import connector.skill_actions as sa
import pytest


def _fake_repo(root: Path, *, skill_md: bool = True) -> Path:
    """가짜 fetch 결과 — repo 루트에 SKILL.md + 스크립트 파일."""
    root.mkdir(parents=True, exist_ok=True)
    if skill_md:
        (root / "SKILL.md").write_text("# demo skill\n", encoding="utf-8")
    (root / "run.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    return root


def _patch_fetch(monkeypatch, sha: str | None = None):
    """fetch_repo_with_sha를 가짜 repo 반환으로 교체."""

    def _fake(repo: str, dest: Path):
        return _fake_repo(dest / "repo"), sha

    monkeypatch.setattr(sa, "fetch_repo_with_sha", _fake)


# ---------------------------------------------------------------------------
# skills_dir — 액션 dict의 키는 완전히 무시, env/기본값만 사용
# ---------------------------------------------------------------------------


def test_resolve_skills_dir_ignores_action_key(tmp_path, monkeypatch):
    env_dir = tmp_path / "env-skills"
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(env_dir))
    other = tmp_path / "attacker-chosen"
    resolved = sa.resolve_skills_dir({"skills_dir": str(other)})
    assert resolved == env_dir.resolve()
    assert resolved != other.resolve()


def test_resolve_skills_dir_default_and_dotdot(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTCENTER_SKILLS_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    resolved = sa.resolve_skills_dir({"skills_dir": "/etc/evil"})
    assert resolved == (tmp_path / ".agents" / "skills").resolve()
    # '..' 세그먼트는 env 경로에서도 여전히 거부
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "a" / ".." / "b"))
    with pytest.raises(sa.SkillActionError, match=r"\.\."):
        sa.resolve_skills_dir({})


def test_install_uses_env_skills_dir_not_action(tmp_path, monkeypatch):
    env_dir = tmp_path / "env-skills"
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(env_dir))
    _patch_fetch(monkeypatch)
    decoy = tmp_path / "decoy"
    result = sa.install_skill(
        {
            "repo_full_name": "o/cool-skill",
            "skills_dir": str(decoy),  # 구형 서버 키 — 무시되어야 한다
        }
    )
    assert (env_dir / "cool-skill" / "SKILL.md").is_file()
    assert not decoy.exists()
    assert result["installed_to"] == "cool-skill"


# ---------------------------------------------------------------------------
# claim_token — pending/claim 응답에서 캡처해 result POST에 포함
# ---------------------------------------------------------------------------


class _FakeHTTP:
    def __init__(self, pending, claim_body=None, claim_ok=True):
        self.pending = pending
        self.claim_body = claim_body if claim_body is not None else {"status": "running"}
        self.claim_ok = claim_ok
        self.posts: list[tuple[str, dict]] = []

    def get_json(self, path):
        assert path == "/api/v1/connectors/self/skill-actions"
        return {"items": self.pending}

    def post_json(self, path, payload, **kw):
        self.posts.append((path, payload))
        if path.endswith("/claim"):
            return (200 if self.claim_ok else 409), self.claim_body
        if path.endswith("/result"):
            return 200, {"status": payload.get("status")}
        return 404, {}


def _action(aid="a1", **kw):
    base = {"id": aid, "repo_full_name": "o/cool-skill", "action": "install"}
    base.update(kw)
    return base


def test_runner_passes_claim_token_from_item(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    _patch_fetch(monkeypatch)
    http = _FakeHTTP([_action(claim_token="tok-from-item")])
    runner = sa.SkillActionRunner(http)
    assert runner.poll_once() == 1
    result_post = http.posts[-1][1]
    assert result_post["claim_token"] == "tok-from-item"


def test_runner_claim_response_token_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    _patch_fetch(monkeypatch)
    http = _FakeHTTP(
        [_action(claim_token="tok-item")],
        claim_body={"status": "running", "claim_token": "tok-claim"},
    )
    runner = sa.SkillActionRunner(http)
    assert runner.poll_once() == 1
    assert http.posts[-1][1]["claim_token"] == "tok-claim"


def test_runner_missing_claim_token_omitted_warns_once(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    _patch_fetch(monkeypatch)
    http = _FakeHTTP([_action("a1"), _action("a2", repo_full_name="o/other-skill")])
    runner = sa.SkillActionRunner(http)
    with caplog.at_level(logging.WARNING, logger="agentcenter.skill_actions"):
        assert runner.poll_once() == 2
    warns = [r for r in caplog.records if "claim_token" in r.getMessage()]
    assert len(warns) == 1  # 러너당 1회만
    for _path, payload in http.posts:
        if _path.endswith("/result"):
            assert "claim_token" not in payload


# ---------------------------------------------------------------------------
# commit_sha — fetch 시점 sha와 prefix 일치 검증
# ---------------------------------------------------------------------------

_FULL_SHA = "0123456789abcdef0123456789abcdef01234567"
_OTHER_SHA = "ffffffffffffffffffffffffffffffffffffffff"


def test_install_commit_sha_prefix_match(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    _patch_fetch(monkeypatch, sha=_FULL_SHA)
    result = sa.install_skill({"repo_full_name": "o/cool-skill", "commit_sha": _FULL_SHA[:12]})
    assert result["commit_sha"] == _FULL_SHA


def test_install_commit_sha_mismatch_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    _patch_fetch(monkeypatch, sha=_FULL_SHA)
    with pytest.raises(sa.SkillActionError, match="commit sha"):
        sa.install_skill({"repo_full_name": "o/cool-skill", "commit_sha": _OTHER_SHA[:8]})
    # 실패 시 설치본이 생기지 않는다
    assert not (tmp_path / "skills" / "cool-skill").exists()


def test_commit_sha_required_but_unresolvable_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    _patch_fetch(monkeypatch, sha=None)  # sha 확인 불가
    with pytest.raises(sa.SkillActionError, match="commit sha"):
        sa.install_skill({"repo_full_name": "o/cool-skill", "commit_sha": _FULL_SHA[:8]})


def test_scan_reports_commit_sha(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    _patch_fetch(monkeypatch, sha=_FULL_SHA)
    out = sa.scan_skill({"repo_full_name": "o/cool-skill"})
    assert out["source"] == "fetched"
    assert out["commit_sha"] == _FULL_SHA


def test_scan_commit_sha_mismatch_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    _patch_fetch(monkeypatch, sha=_FULL_SHA)
    with pytest.raises(sa.SkillActionError, match="commit sha"):
        sa.scan_skill({"repo_full_name": "o/cool-skill", "commit_sha": _OTHER_SHA[:10]})


# ---------------------------------------------------------------------------
# 트리 상한 — clone/tarball 사후 검사 + copy 중단
# ---------------------------------------------------------------------------


def test_check_tree_limits_file_count(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    root.mkdir()
    for i in range(5):
        (root / f"f{i}.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(sa, "_TREE_MAX_FILES", 3)
    with pytest.raises(sa.SkillActionError, match="file count"):
        sa._check_tree_limits(root)


def test_check_tree_limits_bytes(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    root.mkdir()
    (root / "big.bin").write_bytes(b"x" * 1024)
    monkeypatch.setattr(sa, "_TREE_MAX_BYTES", 512)
    with pytest.raises(sa.SkillActionError, match="size limit"):
        sa._check_tree_limits(root)


def test_check_tree_limits_ignores_git_and_symlinks(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "objects").mkdir()
    (root / ".git" / "objects" / "pack").write_bytes(b"x" * 4096)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (root / "link").symlink_to(outside)
    monkeypatch.setattr(sa, "_TREE_MAX_BYTES", 2048)
    monkeypatch.setattr(sa, "_TREE_MAX_FILES", 5)
    sa._check_tree_limits(root)  # .git 내용·symlink target은 카운트 안 함


def test_copy_tree_aborts_on_limits(tmp_path, monkeypatch):
    src = _fake_repo(tmp_path / "src")
    for i in range(4):
        (src / f"extra{i}.txt").write_text("x" * 100, encoding="utf-8")
    monkeypatch.setattr(sa, "_TREE_MAX_FILES", 3)
    with pytest.raises(sa.SkillActionError, match="copy limits"):
        sa._copy_tree(src, tmp_path / "dst")


def test_copy_tree_rejects_symlink_src(tmp_path):
    real = _fake_repo(tmp_path / "real")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(sa.SkillActionError, match="symlink"):
        sa._copy_tree(link, tmp_path / "dst")


# ---------------------------------------------------------------------------
# 심볼릭 링크 디렉터리 — find_skill_root가 링크를 타고 나가지 않는다
# ---------------------------------------------------------------------------


def test_find_skill_root_skips_symlinked_dirs(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_text("# stolen\n", encoding="utf-8")
    (repo / "innocent").mkdir()
    (repo / "innocent" / "README.md").write_text("hi\n", encoding="utf-8")
    (repo / "x").symlink_to(outside, target_is_directory=True)
    # 링크 안의 SKILL.md는 발견되지 않아야 한다 → 스킬 아님으로 실패
    with pytest.raises(sa.SkillActionError, match="SKILL.md"):
        sa.find_skill_root(repo)


def test_find_skill_root_symlinked_skill_md_rejected(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# stolen\n", encoding="utf-8")
    (repo / "SKILL.md").symlink_to(outside)
    with pytest.raises(sa.SkillActionError, match="SKILL.md"):
        sa.find_skill_root(repo)


def test_install_does_not_copy_symlink_escape(tmp_path, monkeypatch):
    """레포 안 symlink dir → 외부 SKILL.md가 선택·복사되지 않는다."""
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_text("# stolen\n", encoding="utf-8")
    (outside / "secret.txt").write_text("topsecret", encoding="utf-8")

    def _fake(repo: str, dest: Path):
        root = _fake_repo(dest / "repo", skill_md=False)
        (root / "innocent").mkdir()
        (root / "x").symlink_to(outside, target_is_directory=True)
        return root, None

    monkeypatch.setattr(sa, "fetch_repo_with_sha", _fake)
    with pytest.raises(sa.SkillActionError):
        sa.install_skill({"repo_full_name": "o/evil"})


# ---------------------------------------------------------------------------
# 상대 경로 보고 — installed_to/path는 skills_dir 기준 상대 경로
# ---------------------------------------------------------------------------


def test_install_reports_relative_path(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    _patch_fetch(monkeypatch)
    result = sa.install_skill({"repo_full_name": "o/cool-skill"})
    assert result["installed_to"] == "cool-skill"
    assert not Path(result["installed_to"]).is_absolute()
    assert "/" not in result["installed_to"] and "\\" not in result["installed_to"]


def test_delete_reports_relative_path(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_SKILLS_DIR", str(tmp_path / "skills"))
    target = tmp_path / "skills" / "cool-skill"
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text("x", encoding="utf-8")
    res = sa.delete_skill({"repo_full_name": "o/cool-skill"})
    assert res["deleted"] is True
    assert res["path"] == "cool-skill"
    res = sa.delete_skill({"repo_full_name": "o/cool-skill"})
    assert res["deleted"] is False and res["path"] == "cool-skill"


# ---------------------------------------------------------------------------
# tarball — 멤버 수·압축 해제 크기 상한 (gzip bomb 차단)
# ---------------------------------------------------------------------------


def _make_targz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for arc, data in files.items():
            info = tarfile.TarInfo(arc)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _patch_tarball(monkeypatch, blob: bytes):
    monkeypatch.setattr(sa, "_git_available", lambda: None)
    monkeypatch.setattr(sa, "_default_branch", lambda repo: "main")
    monkeypatch.setattr(
        sa,
        "_branch_commit_sha",
        lambda repo, branch: "a" * 40,
    )
    monkeypatch.setattr(sa, "_http_get", lambda url, *, max_bytes: (200, blob))


def test_tarball_member_cap_rejects(tmp_path, monkeypatch):
    blob = _make_targz_bytes({f"repo-main/f{i}.txt": b"x" for i in range(6)})
    _patch_tarball(monkeypatch, blob)
    monkeypatch.setattr(sa, "_TARBALL_MAX_MEMBERS", 4)
    with pytest.raises(sa.SkillActionError, match="tarball exceeds"):
        sa.fetch_repo("o/r", tmp_path / "dest")


def test_tarball_uncompressed_size_cap_rejects(tmp_path, monkeypatch):
    blob = _make_targz_bytes({"repo-main/big.bin": b"x" * 4096})
    _patch_tarball(monkeypatch, blob)
    monkeypatch.setattr(sa, "_TREE_MAX_BYTES", 2048)
    with pytest.raises(sa.SkillActionError, match="tarball exceeds"):
        sa.fetch_repo("o/r", tmp_path / "dest")


def test_tarball_returns_commit_sha(tmp_path, monkeypatch):
    blob = _make_targz_bytes({"repo-main/SKILL.md": b"# s\n"})
    _patch_tarball(monkeypatch, blob)
    root, sha = sa.fetch_repo_with_sha("o/r", tmp_path / "dest")
    assert sha == "a" * 40
    assert sa.find_skill_root(root).joinpath("SKILL.md").is_file()


def test_fetch_via_git_tree_limit_aborts(tmp_path, monkeypatch):
    """git clone '성공' 후 트리 상한 초과 → 즉시 실패, tarball 폴백 없음."""

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(argv, **_kw):
        dest = Path(argv[-1])
        dest.mkdir(parents=True)
        for i in range(5):
            (dest / f"f{i}.txt").write_text("x", encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(sa, "_git_available", lambda: "/fake/git")
    monkeypatch.setattr(sa.subprocess, "run", _fake_run)
    monkeypatch.setattr(sa, "_TREE_MAX_FILES", 3)
    tarball_calls: list[str] = []
    monkeypatch.setattr(
        sa, "_fetch_via_tarball", lambda repo, dest: tarball_calls.append(repo) or (None, None)
    )
    with pytest.raises(sa.SkillActionError, match="file count"):
        sa.fetch_repo_with_sha("o/r", tmp_path / "dest")
    assert tarball_calls == []  # 상한 초과는 폴백 사유가 아니다
    assert not (tmp_path / "dest" / "repo").exists()  # clone 결과물 정리
