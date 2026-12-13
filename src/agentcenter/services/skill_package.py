"""Non-executing package identity, compatible with Track A's content-v1 hash."""

from __future__ import annotations

import hashlib
import unicodedata
from typing import Any

from .extractor import ExtractedFile, ExtractionError, _check_relpath

PACKAGE_POLICY = "skill-package-content-v1"


def _path_key(path: str) -> str:
    checked = _check_relpath(path, max_depth=32)
    for part in path.split("/"):
        _check_relpath(part, max_depth=1)
    if any(
        ":" in p or p.endswith((".", " ")) or any(ord(c) < 32 for c in p) for p in path.split("/")
    ):
        raise ExtractionError("skill_package", "unsafe cross-platform package path")
    if checked != path or unicodedata.normalize("NFC", path) != path:
        raise ExtractionError("skill_package", "ambiguous package path")
    return path.casefold()


def inventory_digest(inventory: list[dict[str, Any]]) -> str:
    """Hash canonical metadata with the same domain as a full package snapshot."""
    digest = hashlib.sha256(PACKAGE_POLICY.encode() + b"\x00")
    for item in inventory:
        name = item["path"].encode("utf-8")
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(item["size"].to_bytes(8, "big"))
        digest.update(bytes.fromhex(item["sha256"]))
    return digest.hexdigest()


def valid_package_metadata(package: Any) -> bool:
    """Verify stored inventory consistency; this does not rescan artifact bytes."""
    if not isinstance(package, dict) or package.get("policy") != PACKAGE_POLICY:
        return False
    files = package.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 10000:
        return False
    seen = set()
    try:
        for item in files:
            path, size, digest = item["path"], item["size"], item["sha256"]
            if (
                not isinstance(path, str)
                or len(path) > 4096
                or _check_relpath(path, max_depth=32) != path
                or unicodedata.normalize("NFC", path) != path
                or type(size) is not int
                or not 0 <= size <= 200 * 1024 * 1024
                or not isinstance(digest, str)
                or len(digest) != 64
                or digest.lower() != digest
                or len(bytes.fromhex(digest)) != 32
            ):
                return False
            key = _path_key(path)
            if key in seen:
                return False
            seen.add(key)
        if any(
            "/".join(key.split("/")[:i]) in seen
            for key in seen
            for i in range(1, len(key.split("/")))
        ):
            return False
        return (
            any(item["path"] == "SKILL.md" for item in files)
            and files == sorted(files, key=lambda item: item["path"].encode("utf-8"))
            and inventory_digest(files) == package.get("package_sha256")
        )
    except (KeyError, TypeError, ValueError, ExtractionError):
        return False


def canonical_skill_files(files: list[ExtractedFile]) -> list[ExtractedFile]:
    """Strip only a shared transport wrapper; retain every package file."""
    paths = [f.path for f in files]
    for path in paths:
        if _check_relpath(path, max_depth=32) != path:
            raise ExtractionError("skill_package", "non-canonical package path")
    while paths and "SKILL.md" not in paths and all("/" in p for p in paths):
        if len({p.split("/", 1)[0] for p in paths}) != 1:
            break
        paths = [p.split("/", 1)[1] for p in paths]
    if "SKILL.md" not in paths:
        raise ExtractionError("skill_package", "a single explicit Skill package root is required")
    return [ExtractedFile(path, file.content) for path, file in zip(paths, files, strict=True)]


def _is_git_metadata_path(path: str) -> bool:
    """skill-integrity-v2 — `.git` 컴포넌트를 가진 경로는 패키지 내용이 아니다.

    git은 `.git`을 tree에 넣지 못하고 GitHub도 그런 tree를 거부하므로
    아카이브에는 절대 없다 — 카탈로그/import digest는 실질적으로 변하지
    않는다. 이 제외는 git clone인 로컬 스킬의 collector digest가 객체
    저장소 전체를 해시하는 무의미한 계산을 막는다(어차피 아무것과도
    매치될 수 없었다). 컬렉터 양쪽 구현과 byte parity를 유지해야 한다."""
    return ".git" in path.split("/")


def package_snapshot(files: list[ExtractedFile]) -> dict[str, Any]:
    """Hash canonical package bytes without executing any file."""
    files = canonical_skill_files(files)
    files = [f for f in files if not _is_git_metadata_path(f.path)]
    paths = [f.path for f in files]
    inventory = []
    seen: set[str] = set()
    for path, file in zip(paths, files, strict=True):
        key = _path_key(path)
        if key in seen:
            raise ExtractionError("skill_package", "ambiguous package path")
        seen.add(key)
        inventory.append(
            {
                "path": path,
                "size": len(file.content),
                "sha256": hashlib.sha256(file.content).hexdigest(),
            }
        )
    for key in seen:
        parts = key.split("/")
        if any("/".join(parts[:i]) in seen for i in range(1, len(parts))):
            raise ExtractionError("skill_package", "file/directory collision")
    inventory.sort(key=lambda item: item["path"].encode("utf-8"))
    return {
        "policy": PACKAGE_POLICY,
        "package_sha256": inventory_digest(inventory),
        "files": inventory,
        "file_count": len(inventory),
        "total_bytes": sum(item["size"] for item in inventory),
    }
