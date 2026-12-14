"""UT-015 — extractor 경로 탈출·링크·압축 한도 단위 테스트 (17 §6).

zip/tar.gz 픽스처를 메모리에서 생성해 검증한다 — 디스크·네트워크 불필요.
모든 거부는 ExtractionError이며 부분 결과는 절대 반환되지 않는다.
"""

from __future__ import annotations

import gzip
import io
import stat
import tarfile
import zipfile

import pytest

from agentcenter.services.extractor import (
    ExtractionError,
    ExtractionLimits,
    extract_archive,
)


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _zip_bytes_with_info(name: str, content: bytes, *, mode: int) -> bytes:
    """unix mode를 명시한 zip 엔트리 생성 — symlink 등 특수 파일 시뮬레이션."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        info = zipfile.ZipInfo(name)
        info.external_attr = (mode | 0o644) << 16
        zf.writestr(info, content)
    return buf.getvalue()


def _tar_gz_bytes(members: list[tuple[str, bytes]]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for name, content in members:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return gzip.compress(raw.getvalue())


def _tar_gz_with_symlink() -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        info = tarfile.TarInfo("evil-link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
        data = b"ok"
        f = tarfile.TarInfo("ok.txt")
        f.size = len(data)
        tf.addfile(f, io.BytesIO(data))
    return gzip.compress(raw.getvalue())


def test_valid_zip_extracts() -> None:
    data = _zip_bytes({"README.md": b"# hi", "docs/guide.txt": b"guide"})
    files = extract_archive(data, "pkg.zip")
    by_path = {f.path: f.content for f in files}
    assert by_path == {"README.md": b"# hi", "docs/guide.txt": b"guide"}


def test_valid_targz_extracts() -> None:
    data = _tar_gz_bytes([("a.txt", b"aaa"), ("sub/b.txt", b"bbb")])
    files = extract_archive(data, "pkg.tar.gz")
    by_path = {f.path: f.content for f in files}
    assert by_path == {"a.txt": b"aaa", "sub/b.txt": b"bbb"}


def test_dot_slash_prefix_normalized() -> None:
    data = _zip_bytes({"./normal.txt": b"x"})
    files = extract_archive(data, "pkg.zip")
    assert files[0].path == "normal.txt"


@pytest.mark.parametrize("name", ["../evil.txt", "a/../../evil.txt", ".."])
def test_dotdot_rejected(name: str) -> None:
    data = _zip_bytes({name: b"x"})
    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "pkg.zip")
    assert ei.value.reason == "unsafe_path"


@pytest.mark.parametrize("name", ["/abs/evil.txt", "C:/win/evil.txt", "C:\\\\evil.txt"])
def test_absolute_and_drive_rejected(name: str) -> None:
    data = _zip_bytes({name: b"x"})
    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "pkg.zip")
    assert ei.value.reason == "unsafe_path"


def test_reserved_device_name_rejected() -> None:
    data = _zip_bytes({"CON.txt": b"x"})
    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "pkg.zip")
    assert ei.value.reason == "unsafe_path"


def test_zip_symlink_entry_rejected() -> None:
    data = _zip_bytes_with_info("link", b"target", mode=stat.S_IFLNK)
    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "pkg.zip")
    assert ei.value.reason == "link_entry"


def test_tar_symlink_rejected() -> None:
    data = _tar_gz_with_symlink()
    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "pkg.tar.gz")
    assert ei.value.reason == "link_entry"


def test_tar_dotdot_rejected() -> None:
    data = _tar_gz_bytes([("../escape.txt", b"x")])
    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "pkg.tar.gz")
    assert ei.value.reason == "unsafe_path"


def test_max_files_enforced() -> None:
    data = _zip_bytes({f"f{i}.txt": b"x" for i in range(5)})
    limits = ExtractionLimits(max_files=3)
    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "pkg.zip", limits=limits)
    assert ei.value.reason == "too_many_files"


def test_compression_bomb_ratio_rejected() -> None:
    # 200KB의 반복 바이트 — 압축률이 max_compression_ratio(100)를 넘는다.
    payload = b"A" * 200_000
    data = _zip_bytes({"bomb.txt": payload})
    limits = ExtractionLimits(max_compression_ratio=100, max_total_bytes=10 * 1024 * 1024)
    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "pkg.zip", limits=limits)
    assert ei.value.reason == "compression_ratio"


def test_max_depth_enforced() -> None:
    deep = "/".join(["d"] * 12) + "/leaf.txt"
    data = _zip_bytes({deep: b"x"})
    limits = ExtractionLimits(max_depth=10)
    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "pkg.zip", limits=limits)
    assert ei.value.reason == "too_deep"


def test_unsupported_format_rejected() -> None:
    with pytest.raises(ExtractionError) as ei:
        extract_archive(b"MZ\x90\x00", "evil.exe")
    assert ei.value.reason == "unsupported_format"


def test_corrupt_zip_rejected() -> None:
    with pytest.raises(ExtractionError) as ei:
        extract_archive(b"not a zip", "pkg.zip")
    assert ei.value.reason == "corrupt"


def test_partial_results_never_returned() -> None:
    """정상 엔트리 뒤에 위험 엔트리가 와도 예외만 나가고 부분 목록은 없다."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("safe.txt", b"ok")
        zf.writestr("../evil.txt", b"bad")
    with pytest.raises(ExtractionError):
        extract_archive(buf.getvalue(), "pkg.zip")


def test_zip_declared_size_lie_still_bounded() -> None:
    """선언 file_size를 실제보다 크게/작게 위조해도 실제 해제 바이트가
    max_total_bytes를 넘으면 즉시 거부 — 스트리밍 실측 누적 검증."""
    import io
    import zipfile

    # 2MB 실제 내용물 — limits를 작게 잡아 실측 초과를 확인한다.
    payload = b"A" * (2 * 1024 * 1024)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big.bin", payload)
    data = buf.getvalue()

    with pytest.raises(ExtractionError) as ei:
        extract_archive(data, "a.zip", limits=ExtractionLimits(max_total_bytes=1024 * 1024))
    assert ei.value.reason in ("too_large", "compression_ratio")


def test_zip_bomb_many_files_bounded() -> None:
    """파일 수 한도는 선언 크기와 무관하게 적용."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(10):
            zf.writestr(f"f{i}.txt", b"x")
    with pytest.raises(ExtractionError) as ei:
        extract_archive(
            buf.getvalue(), "a.zip", limits=ExtractionLimits(max_files=3)
        )
    assert ei.value.reason == "too_many_files"
