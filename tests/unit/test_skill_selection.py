"""select_files: transport root와 명시적 subtree 선택의 분리."""

import pytest

from agentcenter.services.extractor import ExtractedFile, ExtractionError
from agentcenter.services.skill_selection import select_files


def _files(*paths: str) -> list[ExtractedFile]:
    return [ExtractedFile(path=p, content=b"x") for p in paths]


def test_explicit_subtree_strips_only_transport_root():
    files = _files(
        "repo-sha/skills/demo/SKILL.md",
        "repo-sha/skills/demo/run.sh",
        "repo-sha/skills/other/SKILL.md",
        "repo-sha/README.md",
    )
    selected, member_root = select_files(files, "skills/demo")
    assert [f.path for f in selected] == ["SKILL.md", "run.sh"]
    assert member_root == "repo-sha/skills/demo"


def test_repo_relative_path_without_transport_root():
    files = _files(
        "skills/demo/SKILL.md",
        "skills/demo/run.sh",
        "README.md",
    )
    selected, member_root = select_files(files, "skills/demo")
    assert [f.path for f in selected] == ["SKILL.md", "run.sh"]
    assert member_root == "skills/demo"


def test_does_not_descend_into_repo_dirs_looking_for_skill_path():
    # "demo"는 repo 루트에 없고 skills/ 아래에만 있다 — transport root
    # 한 단계만 벗기므로 skills/를 wrapper로 오인해 선택하면 안 된다.
    files = _files(
        "repo-sha/skills/demo/SKILL.md",
        "repo-sha/skills/demo/run.sh",
    )
    with pytest.raises(ExtractionError):
        select_files(files, "demo")


def test_missing_skill_path_fails_closed():
    files = _files("repo-sha/skills/demo/SKILL.md", "repo-sha/README.md")
    with pytest.raises(ExtractionError):
        select_files(files, "skills/missing")
