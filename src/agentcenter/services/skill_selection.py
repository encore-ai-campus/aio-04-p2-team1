"""Explicit pinned Skill selection for the existing import worker."""

import re

from .extractor import ExtractedFile, ExtractionError, _check_relpath
from .skill_package import canonical_skill_files


def validate_selection(
    store, source_url, ref, skill_path=None, radar_repo=None, expected_package_sha256=None
):
    from .skill_review import _pinned_origin

    if skill_path is None and radar_repo is None and expected_package_sha256 is None:
        return {}
    if (
        not isinstance(skill_path, str)
        or not 0 < len(skill_path) <= 512
        or not isinstance(radar_repo, str)
        or len(radar_repo) > 201
        or not re.fullmatch(r"[0-9a-f]{40}", ref or "")
        or not _pinned_origin(source_url, radar_repo, ref)
    ):
        raise ValueError("selected import requires a pinned GitHub archive and Skill path")
    if skill_path != ".":
        if _check_relpath(skill_path, max_depth=32) != skill_path:
            raise ValueError("noncanonical Skill path")
        for part in skill_path.split("/"):
            _check_relpath(part, max_depth=1)
            if ":" in part or part.endswith((".", " ")) or any(ord(c) < 32 for c in part):
                raise ValueError("unsafe Skill path")
    if store.radar_repo_latest(radar_repo) is None:
        raise ValueError("selected repository is not in Radar")
    if expected_package_sha256 is not None and (
        not isinstance(expected_package_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_package_sha256)
    ):
        raise ValueError("invalid expected package hash")
    return {
        "skill_path": skill_path,
        "radar_repo": radar_repo,
        **({"expected_package_sha256": expected_package_sha256} if expected_package_sha256 else {}),
    }


def select_files(files: list[ExtractedFile], skill_path: str) -> tuple[list[ExtractedFile], str]:
    if skill_path == ".":
        canonical = canonical_skill_files(files)
        prefix = files[0].path[: -len(canonical[0].path)].rstrip("/") if files else ""
        return canonical, prefix or "."
    prefix = skill_path + "/"

    def _match(current: list[ExtractedFile]) -> list[ExtractedFile] | None:
        if not any(f.path == prefix + "SKILL.md" for f in current):
            return None
        return [
            ExtractedFile(f.path[len(prefix) :], f.content)
            for f in current
            if f.path.startswith(prefix)
        ]

    selected = _match(files)
    transport = ""
    if selected is None:
        # GitHub archive의 transport root(repo-sha/ 등)는 정확히 한 단계다.
        # 그 이상의 공통 디렉터리는 저장소 내용이므로 벗기지 않는다 —
        # 명시적 subtree 선택이 wrapper 탐색으로 다른 경로에 도달하는 것을 막는다.
        paths = [f.path for f in files]
        if paths and all("/" in p for p in paths):
            roots = {p.split("/", 1)[0] for p in paths}
            if len(roots) == 1:
                transport = roots.pop() + "/"
                stripped = [
                    ExtractedFile(f.path[len(transport) :], f.content) for f in files
                ]
                selected = _match(stripped)
    if selected is None:
        raise ExtractionError("skill_path", "selected Skill root with SKILL.md not found")
    return selected, (transport + prefix).rstrip("/")
