#!/usr/bin/env python3
"""Generate package_digest golden vectors from the Python reference implementation.

Run from the repository root:
    python3 v2/collector/crates/ac-skills/tests/generate_package_digest_golden.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unicodedata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(REPO_ROOT))

from connector.skill_inventory import PACKAGE_MAX_BYTES, package_digest  # noqa: E402

OUT = Path(__file__).with_name("package_digest_golden.json")
SKILL = {"op": "file", "path": "SKILL.md", "hex": b"x".hex()}
NFD_KOREAN = unicodedata.normalize("NFD", "docs/안내.md")
DEEP_PATH = "/".join(["d"] * 32 + ["too-deep.txt"])
UNICODE17_CASEFOLD_UPPER = "\U00016ea0"
UNICODE17_CASEFOLD_LOWER = "\U00016ebb"


def file(path: str, data: bytes) -> dict:
    return {"op": "file", "path": path, "hex": data.hex()}


CASES = [
    {
        "name": "minimal",
        "ops": [SKILL],
    },
    {
        "name": "nested_unicode_nfc",
        "ops": [
            file("SKILL.md", b"---\nname: demo\n---\n"),
            file("scripts/run.sh", b"echo never executed\n"),
            file("docs/안내.md", "korean name\n".encode()),
            file("bin/blob.bin", bytes(range(256))),
        ],
    },
    {
        "name": "utf8_byte_sort_order",
        "ops": [
            SKILL,
            file("z.txt", b"z"),
            file("a.txt", b"a"),
            file("dir/B.txt", b"upper"),
            file("dir/b2.txt", b"lower"),
            file("é.txt", "e acute".encode()),
        ],
    },
    {
        "name": "symlink_file_is_unavailable",
        "ops": [
            SKILL,
            {"op": "symlink", "path": "link.md", "target": "SKILL.md"},
        ],
    },
    {
        "name": "symlink_dir_is_unavailable",
        "ops": [
            SKILL,
            file("real/inside.txt", b"inside"),
            {"op": "symlink", "path": "dir-link", "target": "real"},
        ],
    },
    {
        "name": "hardlink_is_unavailable",
        "ops": [
            SKILL,
            {"op": "hardlink", "path": "copy.md", "target": "SKILL.md"},
        ],
    },
    {
        "name": "non_nfc_filename_is_unavailable",
        "ops": [SKILL, file(NFD_KOREAN, b"nfd")],
    },
    {
        "name": "depth_over_32_is_unavailable",
        "ops": [SKILL, file(DEEP_PATH, b"deep")],
    },
    {
        "name": "too_many_files_is_unavailable",
        "ops": [
            SKILL,
            {"op": "repeat_file", "pattern": "bulk/{i}.txt", "count": 2000, "hex": b"x".hex()},
        ],
    },
    {
        "name": "total_size_over_limit_is_unavailable",
        "ops": [
            SKILL,
            {"op": "sparse_file", "path": "big.bin", "size": PACKAGE_MAX_BYTES + 1},
        ],
    },
    {
        "name": "missing_skill_md_is_unavailable",
        "ops": [file("README.md", b"no skill root")],
    },
    # skill-integrity-v2 — `.git` 경로는 패키지 내용이 아니다. 아래 3개 케이스의
    # 기대 digest는 `.git` 없는 동일 트리의 digest와 같아야 한다(객체 저장소
    # 바이트가 결과에 섞이면 안 된다).
    {
        "name": "dotgit_tree_is_excluded",
        "ops": [
            SKILL,
            file("run.sh", b"echo hi\n"),
            file(".git/config", b"[core]\n\tbare = false\n"),
            file(".git/HEAD", b"ref: refs/heads/main\n"),
            file(".git/objects/ab/cafe", b"object bytes must not be hashed"),
        ],
    },
    {
        "name": "dotgit_gitfile_is_excluded",
        "ops": [SKILL, file(".git", b"gitdir: /elsewhere\n")],
    },
    {
        "name": "dotgit_symlink_is_excluded",
        # `.git` 이름의 심볼릭 링크 — 제외가 링크 거부보다 먼저라 digest는 계산된다.
        "ops": [SKILL, {"op": "symlink", "path": ".git", "target": "elsewhere"}],
    },
    {
        "name": "casefold_collision_is_unavailable",
        "requires_case_sensitive": True,
        "ops": [SKILL, file("straße.txt", b"one"), file("strasse.txt", b"two")],
    },
    {
        "name": "unicode17_casefold_collision_is_unavailable",
        "requires_case_sensitive": True,
        "ops": [
            SKILL,
            file(f"{UNICODE17_CASEFOLD_UPPER}.txt", b"upper"),
            file(f"{UNICODE17_CASEFOLD_LOWER}.txt", b"lower"),
        ],
    },
    {
        "name": "control_character_path_is_unavailable",
        "ops": [SKILL, file("bad\nname.txt", b"control")],
    },
    {
        "name": "trailing_dot_path_is_unavailable",
        "ops": [SKILL, file("bad.", b"dot")],
    },
    {
        "name": "trailing_space_path_is_unavailable",
        "ops": [SKILL, file("bad ", b"space")],
    },
    {
        "name": "colon_path_is_unavailable",
        "ops": [SKILL, file("bad:name.txt", b"colon")],
    },
    {
        "name": "file_directory_case_collision_is_unavailable",
        "requires_case_sensitive": True,
        "ops": [SKILL, file("a", b"file"), file("A/b", b"child")],
    },
]


def materialize(root: Path, ops: list[dict]) -> None:
    for op in ops:
        kind = op["op"]
        if kind == "file":
            path = root / op["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(bytes.fromhex(op["hex"]))
        elif kind == "sparse_file":
            path = root / op["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as fh:
                fh.truncate(int(op["size"]))
        elif kind == "repeat_file":
            data = bytes.fromhex(op["hex"])
            for i in range(int(op["count"])):
                path = root / op["pattern"].replace("{i}", str(i))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        elif kind == "symlink":
            path = root / op["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(op["target"], path)
        elif kind == "hardlink":
            path = root / op["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            os.link(root / op["target"], path)
        else:
            raise ValueError(f"unknown op: {kind}")


def filesystem_is_case_sensitive(root: Path) -> bool:
    probe = root / "case-probe"
    probe.mkdir()
    (probe / "a").write_bytes(b"one")
    (probe / "A").write_bytes(b"two")
    return len(list(probe.iterdir())) == 2


def main() -> None:
    generated = {"format": "package-digest-golden-v1", "cases": []}
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        case_sensitive = filesystem_is_case_sensitive(tmp)
        for index, case in enumerate(CASES):
            root = tmp / f"case-{index}"
            root.mkdir()
            # case-insensitive filesystem은 충돌 이름을 하나로 접으므로 참조 구현이
            # 두 파일을 동시에 관측할 수 없다. 이 경우 None은 package_digest의
            # 명시적 충돌 규칙에서 온다(케이스 지원 플랫폼에서는 실제로 실행해 검증).
            collapsed_by_filesystem = case.get("requires_case_sensitive") and not case_sensitive
            if not collapsed_by_filesystem:
                materialize(root, case["ops"])
            expected = None if collapsed_by_filesystem else package_digest(root)
            generated["cases"].append({**case, "expected": expected})
    OUT.write_text(json.dumps(generated, ensure_ascii=False, indent=2) + "\n")
    print(f"wrote {OUT} ({len(generated['cases'])} cases)")


if __name__ == "__main__":
    main()
