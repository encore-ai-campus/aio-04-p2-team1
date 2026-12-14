"""안전한 압축 해제 — zip/tar(.gz) 경로·링크·한도 검증 (17 §6, UT-015).

계약:
- 지원 형식: .zip, .tar, .tar.gz, .tgz — 확장자로 판별, 그 외는
  ExtractionError("unsupported_format")(호출부가 일반 파일로 처리).
- 경로 안전: 절대 경로·`..`·드라이브 문자(C:)·UNC(\\\\)·백슬래시·
  예약 디바이스명(CON, PRN, AUX, NUL, COM1-9, LPT1-9)·NUL 바이트 거부.
- 링크/특수 파일: tar의 symlink/hardlink/device, zip의 unix mode
  심볼릭 링크·비정규 파일 거부 — 절대 해제하지 않는다.
- 한도: 파일 수·총 해제 바이트·압축비(파일별+전체)·경로 깊이·경과 시간.
  초과 시 즉시 중단하고 부분 결과를 반환하지 않는다.
- 반환은 메모리 내 ExtractedFile 목록 — max_total_bytes로 상한이
  정해지므로 디스크 쓰기 없이 안전하다. 디스크 추출이 필요한 경우는
  스토리 단계에서 승인 루트+containment 검사를 추가한다.
- 이 모듈은 해제된 내용을 절대 실행하지 않는다 — 비신뢰 데이터 경계.
"""

from __future__ import annotations

import posixpath
import stat
import tarfile
import time
import zipfile
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

# Windows 예약 디바이스명 — 확장자가 붙어도 예약(C:\\NUL.txt도 예약).
_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_ZIP_EXTS = (".zip",)
_TAR_EXTS = (".tar", ".tar.gz", ".tgz")


class ExtractionError(Exception):
    """추출 거부/실패 — reason이 호출부 분류·로그 코드다.

    reason: unsupported_format | unsafe_path | link_entry | too_many_files |
    too_large | compression_ratio | too_deep | timeout | corrupt"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


@dataclass(frozen=True)
class ExtractedFile:
    """해제된 파일 1건 — relpath는 아카이브 내 상대 경로(/ 구분)."""

    path: str
    content: bytes


@dataclass(frozen=True)
class ExtractionLimits:
    """추출 한도 — 호출부(설정)가 조정 가능, 기본값은 17 §6 파일럿 기준."""

    max_files: int = 10_000
    max_total_bytes: int = 200 * 1024 * 1024
    max_compression_ratio: int = 100
    max_depth: int = 10
    max_time_seconds: float = 120.0


@dataclass
class _Budget:
    """추출 진행 중 누적 한도 — 파일 수·총 바이트·경과 시간."""

    limits: ExtractionLimits
    files: int = 0
    total_bytes: int = 0
    started: float = field(default_factory=time.monotonic)

    def check_time(self) -> None:
        if time.monotonic() - self.started > self.limits.max_time_seconds:
            raise ExtractionError("timeout", "extraction exceeded time limit")

    def add_file_count(self) -> None:
        """파일 수·시간만 검사 — 크기 미신뢰 형식(zip)에서 선언 크기 없이 사용."""
        self.check_time()
        self.files += 1
        if self.files > self.limits.max_files:
            raise ExtractionError("too_many_files", "archive file count limit exceeded")

    def add_file(self, size: int, compressed_size: int | None) -> None:
        self.check_time()
        self.files += 1
        if self.files > self.limits.max_files:
            raise ExtractionError("too_many_files", "archive file count limit exceeded")
        self.total_bytes += size
        if self.total_bytes > self.limits.max_total_bytes:
            raise ExtractionError("too_large", "extracted size limit exceeded")
        # 압축비 — compressed_size=None이면 멤버별 비율을 알 수 없는 형식
        # (tar)이라 총량 비율 검사를 호출부에 맡긴다.
        if (
            compressed_size is not None
            and size > 0
            and size > self.limits.max_compression_ratio * max(compressed_size, 1)
        ):
            raise ExtractionError("compression_ratio", "file compression ratio limit exceeded")


def _check_relpath(name: str, *, max_depth: int) -> str:
    """아카이브 멤버명을 안전한 상대 경로로 정규화 — 위반 시 ExtractionError.

    반환값은 / 구분 정규 경로. 디렉터리 항목 판별은 호출부가 끝의 /
    유무로 한다(여기서는 파일명만 다룬다)."""
    if not name or "\x00" in name:
        raise ExtractionError("unsafe_path", "empty or NUL-containing member name")
    if "\\" in name:
        raise ExtractionError("unsafe_path", f"backslash in member name: {name!r}")
    # 절대 경로 — POSIX / 와 Windows 드라이브·UNC(//)를 모두 거부.
    if name.startswith("/"):
        raise ExtractionError("unsafe_path", f"absolute path: {name!r}")
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        raise ExtractionError("unsafe_path", f"drive-letter path: {name!r}")
    # ./ 접두는 허용하되 정규화 — 중간의 ./ 와 // 는 posixpath가 정리한다.
    normalized = posixpath.normpath(name)
    if normalized in (".", ""):
        raise ExtractionError("unsafe_path", f"empty member path: {name!r}")
    parts = normalized.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ExtractionError("unsafe_path", f"path escapes archive root: {name!r}")
    if len(parts) > max_depth:
        raise ExtractionError("too_deep", f"path depth limit exceeded: {name!r}")
    # 예약 디바이스명 — 마지막 컴포넌트의 확장자 제거 후 대문자 비교.
    leaf = parts[-1]
    stem = leaf.split(".", 1)[0].upper()
    if stem in _RESERVED_NAMES:
        raise ExtractionError("unsafe_path", f"reserved device name: {name!r}")
    return normalized


def _zip_unix_mode(info: zipfile.ZipInfo) -> int | None:
    """zip 엔트리의 unix mode 비트 — creator가 unix가 아니면 None."""
    mode = (info.external_attr >> 16) & 0xFFFF
    # 상위 파일 유형 비트가 없으면(0이거나 DOS attr만) 판별 불가 → None.
    if mode == 0 or stat.S_IFMT(mode) == 0:
        return None
    return mode


def _detect_format(filename: str) -> str:
    name = filename.lower()
    if name.endswith(".zip"):
        return "zip"
    if name.endswith(".tar.gz") or name.endswith(".tgz"):
        return "tar.gz"
    if name.endswith(".tar"):
        return "tar"
    return "unsupported"


def extract_archive(
    data: bytes,
    filename: str,
    *,
    limits: ExtractionLimits | None = None,
) -> list[ExtractedFile]:
    """아카이브 bytes를 안전하게 해제해 파일 목록을 반환한다.

    실패 시 ExtractionError — 부분 결과는 절대 반환하지 않는다(호출부는
    추출 실패 시 자산을 등록하지 않는다, spec Edge Cases)."""
    lim = limits or ExtractionLimits()
    fmt = _detect_format(filename)
    if fmt == "unsupported":
        raise ExtractionError("unsupported_format", f"unsupported archive: {filename}")
    budget = _Budget(limits=lim)
    try:
        if fmt == "zip":
            return _extract_zip(data, budget)
        return _extract_tar(data, fmt, budget)
    except ExtractionError:
        raise
    except (
        zipfile.BadZipFile,
        tarfile.TarError,
        OSError,
        EOFError,
        RuntimeError,
        NotImplementedError,
    ) as e:
        # RuntimeError/NotImplementedError — 암호화 zip·미지원 압축 way 등
        # 라이브러리가 던지는 거부를 corrupt로 수렴시킨다(재시도 소모 방지).
        raise ExtractionError("corrupt", f"archive is corrupt: {type(e).__name__}") from e


def _extract_zip(data: bytes, budget: _Budget) -> list[ExtractedFile]:
    out: list[ExtractedFile] = []
    with zipfile.ZipFile(BytesIO(data)) as zf:
        for info in zf.infolist():
            budget.check_time()
            name = info.filename
            # 디렉터리 항목은 파일로 반환하지 않는다(빈 디렉터리는 무의미).
            if name.endswith("/"):
                continue
            rel = _check_relpath(name, max_depth=budget.limits.max_depth)
            mode = _zip_unix_mode(info)
            if mode is not None:
                kind = stat.S_IFMT(mode)
                if kind == stat.S_IFLNK:
                    raise ExtractionError("link_entry", f"symlink entry: {name!r}")
                if kind not in (stat.S_IFREG, stat.S_IFDIR):
                    raise ExtractionError("link_entry", f"special file entry: {name!r}")
            # 선언 크기(info.file_size/compress_size)는 공격자 조작 가능 —
            # 파일 수만 세고, 총 해제량은 실제 읽은 바이트로 실시간 누적해
            # 차단한다(zip 폭탄 대응). 선언값 신뢰 검사도 _read_zip_member가
            # 실측 불일치로 corrupt 처리한다.
            budget.add_file_count()
            content = _read_zip_member(zf, info, budget, archive_size=len(data))
            out.append(ExtractedFile(path=rel, content=content))
    return out


def _read_zip_member(
    zf: zipfile.ZipFile, info: zipfile.ZipInfo, budget: _Budget, *, archive_size: int
) -> bytes:
    """zip 멤버를 스트리밍 해제 — 실제 바이트를 누적하며 총량·압축비를
    실시간 검사한다. 선언 크기를 믿지 않으므로 헤더 위조 폭탄도 차단."""
    chunks: list[bytes] = []
    got = 0
    with zf.open(info) as fh:
        while True:
            budget.check_time()
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            got += len(chunk)
            if budget.total_bytes + got > budget.limits.max_total_bytes:
                raise ExtractionError("too_large", "extracted size limit exceeded")
            # 총 압축비 — 실제 누적 해제량/아카이브 크기 기준(선언값이 아니라 실측).
            if budget.total_bytes + got > budget.limits.max_compression_ratio * archive_size:
                raise ExtractionError("compression_ratio", "total compression ratio exceeded")
            chunks.append(chunk)
    # 선언 file_size와 실측 불일치 — 헤더 위조 또는 손상 아카이브.
    if got != info.file_size:
        raise ExtractionError("corrupt", f"member size mismatch: {info.filename!r}")
    budget.total_bytes += got
    return b"".join(chunks)


def _extract_tar(data: bytes, fmt: str, budget: _Budget) -> list[ExtractedFile]:
    out: list[ExtractedFile] = []
    # tar는 멤버별 압축 크기를 기록하지 않는다 — 전체 아카이브 크기를
    # 분모로 써 총 압축비를 추정한다(폭탄은 총량에서 걸린다).
    archive_size = max(len(data), 1)
    tar_ctx = (
        tarfile.open(fileobj=BytesIO(data), mode="r:gz")
        if fmt == "tar.gz"
        else tarfile.open(fileobj=BytesIO(data), mode="r:")
    )
    with tar_ctx as tf:
        for member in tf:
            budget.check_time()
            if member.isdir():
                continue
            if member.issym() or member.islnk() or member.isdev():
                raise ExtractionError("link_entry", f"link/device entry: {member.name!r}")
            if not member.isfile():
                raise ExtractionError("link_entry", f"special file entry: {member.name!r}")
            rel = _check_relpath(member.name, max_depth=budget.limits.max_depth)
            # 멤버별 압축 크기는 tar에 없다 — 총 해제량/아카이브 크기 비율로
            # 총 압축비를 추정한다(폭탄은 총량에서 걸린다).
            budget.add_file(member.size, None)
            if budget.total_bytes > budget.limits.max_compression_ratio * archive_size:
                raise ExtractionError("compression_ratio", "total compression ratio exceeded")
            fh: Any = tf.extractfile(member)
            if fh is None:
                raise ExtractionError("corrupt", f"cannot read member: {member.name!r}")
            content = fh.read()
            if len(content) != member.size:
                raise ExtractionError("corrupt", f"member size mismatch: {member.name!r}")
            out.append(ExtractedFile(path=rel, content=content))
    return out
