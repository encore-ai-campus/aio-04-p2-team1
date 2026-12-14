"""Archive redirects must preserve format without weakening extraction checks."""

import pytest

from agentcenter.services.catalog.importer import _import_filename


@pytest.mark.parametrize(
    ("final", "source", "content_type", "expected"),
    [
        (
            "https://codeload.github.com/o/r/zip/abc",
            "https://github.com/o/r/archive/abc.zip",
            "",
            "abc.zip",
        ),
        (
            "https://codeload.github.com/o/r/tar.gz/abc",
            "https://github.com/o/r/archive/abc.tar.gz",
            "application/octet-stream",
            "abc.tar.gz",
        ),
        ("https://example.com/file.zip", "https://example.com/old.tar", "", "file.zip"),
        (
            "https://codeload.github.com/o/r/zip/abc",
            "https://api.github.com/repos/o/r/zipball/abc",
            "application/zip; charset=binary",
            "abc.zip",
        ),
        (
            "https://example.com/readme.md",
            "https://example.com/readme.md",
            "text/plain",
            "readme.md",
        ),
    ],
)
def test_import_filename(final, source, content_type, expected):
    assert _import_filename(final, source, content_type) == expected
