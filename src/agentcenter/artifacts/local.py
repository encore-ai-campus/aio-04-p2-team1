"""로컬 파일시스템 ArtifactStore — 승인 루트 하위 content-addressed 저장.

storage_key 형식: `{organization_id}/{sha256[:2]}/{sha256}` — 내용 주소
지정 + 조직 접두어. 17_운영_보안_가이드 §6 요구를 구현한다:

- 승인 루트(root)만 허용 — 절대 경로·`..`·빈 컴포넌트·백슬래시 거부.
- 경로의 모든 기존 컴포넌트에 심볼릭 링크가 없는지 lstat으로 검사하고,
  resolve() 결과가 승인 루트 내부인지 재확인한다(is_relative_to).
- organization_id 불일치 storage_key는 ArtifactDenied — 라우터가
  artifact_refs.organization_id를 검증하더라도 저장소 계층이 한 번 더 막는다.
- read는 내용의 sha256이 키 접미사와 일치하는지 검증 — 불일치 시
  ArtifactIntegrityError(조용한 손상 전파 금지).
- put은 같은 디렉터리의 임시 파일에 쓰고 os.replace로 원자 교체한다.
  content-addressed이므로 동일 키 동시 put은 같은 내용 — 교체가 안전하다.

알려진 한계(후속 스펙에서 검토): 디렉터리 컴포넌트 검사와 open 사이의
TOCTOU 창은 남는다(최종 컴포넌트는 O_NOFOLLOW로 완화). 하드링크는 식별
불가 — 다중 테넌트 배포 시 파일시스템 감사로 보완한다.
"""

from __future__ import annotations

import hashlib
import os
import stat
import uuid
from pathlib import Path
from typing import Any

from .base import ArtifactDenied, ArtifactIntegrityError, ArtifactNotFound

# O_NOFOLLOW — 최종 컴포넌트가 심볼릭 링크면 open 실패(존재하지 않는
# 플랫폼에서는 0으로 폴백).
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _os_path(path: Path) -> str:
    """OS 호출용 경로 문자열 — Windows에서는 확장 길이 경로 접두사를 붙인다.

    LongPathsEnabled=0 호스트에서 깊은 승인 루트 아래 대상 경로가 MAX_PATH(260)를
    넘으면 open/replace/unlink가 실패한다. 경로 검증(_resolve: 조직 접두어, `..`,
    심볼릭 링크, 루트 내부 확인)은 접두사 없는 Path로 끝낸 뒤 OS 호출에만 쓴다.
    """
    text = str(path)
    if os.name != "nt" or not path.is_absolute() or text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):  # UNC \\server\share\...
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _check_org_id(organization_id: str) -> None:
    if (
        not organization_id
        or "/" in organization_id
        or "\\" in organization_id
        or organization_id in (".", "..")
    ):
        raise ArtifactDenied("invalid organization_id for artifact storage")


class LocalArtifactStore:
    """승인 루트 하위에 org/{sha[:2]}/{sha256} 로 blob을 저장한다."""

    def __init__(self, root: Path | str) -> None:
        root_path = Path(root)
        # 승인 루트 자체가 심볼릭 링크면 경계 자체가 흔들린다 — 기동 거부.
        if root_path.is_symlink():
            raise ValueError(f"artifact root must not be a symlink: {root_path}")
        # 존재하지 않아도 resolve 가능(strict=False) — 생성은 put에서 지연.
        self._root = root_path.resolve()

    @property
    def root(self) -> Path:
        return self._root

    # ---- 내부 경로 해석 ----

    def _resolve(self, organization_id: str, storage_key: str) -> Path:
        """storage_key → 승인 루트 내부 Path. 모든 우회 시도는 ArtifactDenied."""
        _check_org_id(organization_id)
        if (
            not storage_key
            or storage_key.startswith(("/", "\\"))
            or "\\" in storage_key
            or "\x00" in storage_key
        ):
            raise ArtifactDenied("invalid storage_key")
        parts = storage_key.split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise ArtifactDenied("storage_key escapes approved root")
        # 조직 접두어 강제 — 다른 조직 키는 존재 여부도 드러내지 않는다.
        if not storage_key.startswith(f"{organization_id}/"):
            raise ArtifactDenied("storage_key organization mismatch")

        target = self._root.joinpath(*parts)
        # 방어 심층: 정규화 후에도 루트 내부인지 확인.
        try:
            resolved = target.resolve(strict=False)
        except OSError as e:
            raise ArtifactDenied("storage_key cannot be resolved") from e
        if resolved != self._root and self._root not in resolved.parents:
            raise ArtifactDenied("storage_key escapes approved root")

        # 경로상 기존 컴포넌트의 심볼릭 링크 검사 — 디렉터리든 파일이든.
        # 확장 길이 경로로 lstat해 깊은 루트에서도 검사를 건너뛰지 않는다.
        cur = self._root
        for part in parts:
            cur = cur / part
            try:
                info = os.lstat(_os_path(cur))
            except (FileNotFoundError, NotADirectoryError):
                break  # 더 깊은 컴포넌트는 존재할 수 없다
            except OSError as e:
                raise ArtifactDenied("storage path cannot be inspected") from e
            if stat.S_ISLNK(info.st_mode):
                raise ArtifactDenied("storage path contains a symlink")
        return target

    def _make_parents(self, directory: Path) -> None:
        """mkdir(parents=True)와 같되 확장 길이 경로로 만든다(깊은 루트 대응)."""
        missing: list[Path] = []
        cur = directory
        while not os.path.isdir(_os_path(cur)) and cur.parent != cur:
            missing.append(cur)
            cur = cur.parent
        for item in reversed(missing):
            try:
                os.mkdir(_os_path(item))
            except FileExistsError:
                pass

    def path_for(self, organization_id: str, storage_key: str) -> Path:
        """검증된 경로 반환 — 스트리밍 등 구현체 내부/고급 용도 전용.

        반환된 Path를 호출부가 임의로 재조합하면 안 된다(TOCTOU)."""
        return self._resolve(organization_id, storage_key)

    # ---- ArtifactStore ----

    def put(self, organization_id: str, data: bytes, *, media_type: str = "") -> dict[str, Any]:
        _check_org_id(organization_id)
        digest = hashlib.sha256(data).hexdigest()
        storage_key = f"{organization_id}/{digest[:2]}/{digest}"
        target = self._resolve(organization_id, storage_key)
        self._make_parents(target.parent)

        tmp = target.parent / f".t-{uuid.uuid4().hex[:16]}"
        fd = os.open(_os_path(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(_os_path(tmp), _os_path(target))
        except BaseException:
            try:
                os.unlink(_os_path(tmp))
            except OSError:  # 이미 없거나 지울 수 없음 — 원래 예외를 우선한다
                pass
            raise
        return {
            "storage_key": storage_key,
            "sha256": digest,
            "size_bytes": len(data),
            "media_type": media_type,
        }

    def _open_verified(self, organization_id: str, storage_key: str) -> tuple[Path, int]:
        """검증된 경로 + 파일 디스크립터/크기를 연다.

        O_NOFOLLOW로 최종 컴포넌트의 심볼릭 링크 교체(TOCTOU)를 차단한다."""
        target = self._resolve(organization_id, storage_key)
        try:
            fd = os.open(_os_path(target), os.O_RDONLY | _O_NOFOLLOW)
        except FileNotFoundError as e:
            raise ArtifactNotFound(storage_key) from e
        except (IsADirectoryError, PermissionError, OSError) as e:
            # O_NOFOLLOW/ELOOP 등 — 링크/권한 문제는 존재 은닉을 위해 Denied.
            raise ArtifactDenied(storage_key) from e
        try:
            st = os.fstat(fd)
        except OSError:
            os.close(fd)
            raise
        if not _is_reg(st):
            os.close(fd)
            raise ArtifactNotFound(storage_key)
        return target, fd

    def read(self, organization_id: str, storage_key: str) -> bytes:
        _target, fd = self._open_verified(organization_id, storage_key)
        try:
            with os.fdopen(fd, "rb") as f:
                data = f.read()
        except OSError as e:
            raise ArtifactDenied(storage_key) from e
        # 키 접미사(=sha256)와 내용 해시 대조 — 부분 손상/오염 전파 차단.
        expected = storage_key.rsplit("/", 1)[-1]
        if hashlib.sha256(data).hexdigest() != expected:
            raise ArtifactIntegrityError(storage_key)
        return data

    def head(self, organization_id: str, storage_key: str) -> dict[str, Any]:
        _target, fd = self._open_verified(organization_id, storage_key)
        try:
            st = os.fstat(fd)
        finally:
            os.close(fd)
        return {
            "size_bytes": int(st.st_size),
            "sha256": storage_key.rsplit("/", 1)[-1],
            "storage_key": storage_key,
        }

    def delete(self, organization_id: str, storage_key: str) -> None:
        target = self._resolve(organization_id, storage_key)
        try:
            os.unlink(_os_path(target))
        except FileNotFoundError as e:
            raise ArtifactNotFound(storage_key) from e
        except IsADirectoryError as e:
            raise ArtifactDenied(storage_key) from e
        # 비어 있는 상위 디렉터리(sha[:2] 레벨)는 정리하지 않는다 —
        # 빈 디렉터리는 무해하고 path 재생성 비용이 삭제 이득보다 크다.


def _is_reg(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode)
