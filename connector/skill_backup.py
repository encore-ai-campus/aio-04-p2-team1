"""Bounded local recovery records. Reads files only; never executes Skill content."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_BYTES = 40 * 1024 * 1024
MAX_FILES = 2000


def check_streams(path: Path) -> None:
    """Track A's NTFS stream guard; never silently drop alternate stream data."""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    class StreamData(ctypes.Structure):
        _fields_ = [("size", ctypes.c_longlong), ("name", wintypes.WCHAR * 296)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    first, nxt, close = kernel.FindFirstStreamW, kernel.FindNextStreamW, kernel.FindClose
    first.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(StreamData), wintypes.DWORD]
    first.restype = wintypes.HANDLE
    nxt.argtypes = [wintypes.HANDLE, ctypes.POINTER(StreamData)]
    nxt.restype = wintypes.BOOL
    close.argtypes = [wintypes.HANDLE]
    data = StreamData()
    handle = first(str(path), 0, ctypes.byref(data), 0)
    if handle == ctypes.c_void_p(-1).value:
        if ctypes.get_last_error() == 38:
            return
        raise ValueError("stream enumeration unavailable")
    try:
        while True:
            if data.name != "::$DATA":
                raise ValueError("alternate data stream is not allowed")
            if not nxt(handle, ctypes.byref(data)):
                if ctypes.get_last_error() != 38:
                    raise ValueError("stream enumeration failed")
                break
    finally:
        close(handle)


def checked(root: Path, path: Path) -> Path:
    """Reject links/reparse points before resolving an approved-root descendant."""
    root, path = root.absolute(), path.absolute()
    path.relative_to(root)
    for entry in [path, *path.parents]:
        if entry.exists() or entry.is_symlink():
            info = entry.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("links and reparse points are not allowed")
    path.resolve().relative_to(root.resolve())
    return path


def atomic_json(root: Path, path: Path, value: dict[str, Any]) -> None:
    checked(root, path)
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if len(text.encode("utf-8")) > 1024 * 1024:
        raise ValueError("recovery metadata exceeds limit")
    # Short sibling name: target name + uuid suffix pushed deep receipt paths past
    # Windows MAX_PATH (260); a fixed 21-char sibling name keeps the temp path short.
    temp = path.with_name("." + uuid.uuid4().hex[:16] + ".tmp")
    with temp.open("x", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    checked(root, path)
    os.replace(temp, path)


def read_json(root: Path, path: Path) -> dict[str, Any]:
    checked(root, path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("invalid recovery metadata file")
    if info.st_size > 1024 * 1024:
        raise ValueError("recovery metadata exceeds limit")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("invalid recovery metadata")
    return value


def inventory(root: Path, tree: Path) -> list[dict[str, Any]]:
    checked(root, tree)
    if not tree.is_dir():
        raise ValueError("recovery tree missing")
    check_streams(tree)
    result, total = [], 0
    started = time.monotonic()

    def fail(error: OSError) -> None:
        raise error

    for folder, dirs, files in os.walk(tree, followlinks=False, onerror=fail):
        if time.monotonic() - started > 30 or len(result) + len(dirs) + len(files) > MAX_FILES:
            raise ValueError("recovery tree exceeds limit")
        for name in dirs:
            directory = checked(root, Path(folder) / name)
            check_streams(directory)
            result.append({"path": directory.relative_to(tree).as_posix(), "kind": "directory"})
        for name in files:
            path = checked(root, Path(folder) / name)
            check_streams(path)
            before = path.stat()
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ValueError("special files and hardlinks are not allowed")
            total += before.st_size
            if len(result) >= MAX_FILES or total > MAX_BYTES:
                raise ValueError("recovery tree exceeds limit")
            digest = hashlib.sha256()
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_ino, opened.st_dev) != (before.st_ino, before.st_dev):
                    raise ValueError("recovery tree changed")
                size = 0
                while data := stream.read(65536):
                    size += len(data)
                    if size > before.st_size or time.monotonic() - started > 30:
                        raise ValueError("recovery file changed")
                    digest.update(data)
            checked(root, path)
            check_streams(path)
            after = path.stat()
            if (before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
            ) or size != before.st_size:
                raise ValueError("recovery file changed")
            result.append(
                {
                    "path": path.relative_to(tree).as_posix(),
                    "size": size,
                    "sha256": digest.hexdigest(),
                }
            )
    return sorted(result, key=lambda item: item["path"])


def copy_verified(root: Path, source: Path, target: Path, expected: list[dict[str, Any]]) -> None:
    """Copy only the validated inventory; retain incomplete staging on failure."""
    import shutil

    for item in expected:
        src = checked(root, source / item["path"])
        dst = checked(root, target / item["path"])
        if item.get("kind") == "directory":
            dst.mkdir(parents=True, exist_ok=True)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=False)
    if inventory(root, source) != expected or inventory(root, target) != expected:
        raise ValueError("recovery integrity mismatch")


def save_backup(root: Path, skill: Path, *, remove: bool) -> dict[str, Any]:
    checked(root, skill)
    files = inventory(root, skill)
    backup_id = uuid.uuid4().hex
    record = checked(root, root / ".backups" / backup_id)
    record.mkdir(parents=True, exist_ok=False)
    data = {
        "backup_id": backup_id,
        "name": skill.name,
        "original_enabled": skill.parent == root,
        "files": files,
        "created_at": datetime.now(UTC).isoformat(),
        "state": "preparing",
    }
    if remove:
        content = checked(root, root / ".trash" / f"{skill.name}-{backup_id}")
        content.parent.mkdir(parents=True, exist_ok=True)
    else:
        content = checked(root, record / "content")
        content.mkdir()
    data["content"] = content.relative_to(root).as_posix()
    atomic_json(root, record / "manifest.json", data)
    if remove:
        if inventory(root, skill) != files:
            raise ValueError("Skill changed before removal")
        checked(root, skill).rename(checked(root, content))
        if inventory(root, content) != files:
            raise ValueError("removed Skill integrity mismatch; recovery data retained")
    else:
        copy_verified(root, skill, content, files)
    data["state"] = "ready"
    atomic_json(root, record / "manifest.json", data)
    result = {
        "backup_id": backup_id,
        "name": skill.name,
        "file_count": sum(item.get("kind") != "directory" for item in files),
        "original_enabled": data["original_enabled"],
    }
    if remove:
        result["trashed"] = content.name
    return result


def load_backup(root: Path, backup_id: str) -> tuple[dict[str, Any], Path]:
    if not re.fullmatch(r"[0-9a-f]{32}", backup_id):
        raise ValueError("invalid backup_id")
    record = root / ".backups" / backup_id
    data = read_json(root, record / "manifest.json")
    if data.get("state") != "ready" or data.get("backup_id") != backup_id:
        raise ValueError("backup is incomplete")
    name = data.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError("invalid recovery name")
    expected_paths = {f".backups/{backup_id}/content", f".trash/{name}-{backup_id}"}
    if data.get("content") not in expected_paths:
        raise ValueError("invalid recovery content path")
    content = checked(root, root / data["content"])
    if inventory(root, content) != data.get("files"):
        raise ValueError("backup integrity mismatch")
    return data, content


def restore_backup(root: Path, backup_id: str, *, confirmed: bool) -> dict[str, Any]:
    if confirmed is not True:
        raise ValueError("restore confirmation required")
    data, content = load_backup(root, backup_id)
    name = data["name"]
    active = checked(root, root / name)
    target = checked(root, root / ".disabled" / name)
    if active.exists() or target.exists():
        raise ValueError("restore conflicts with an existing Skill")
    stage = checked(root, root / ".backups" / ("restore-" + uuid.uuid4().hex))
    stage.mkdir()
    copy_verified(root, content, stage, data["files"])
    target.parent.mkdir(parents=True, exist_ok=True)
    if checked(root, active).exists() or checked(root, target).exists():
        raise ValueError("restore target changed")
    stage.rename(target)
    return {"restored": name, "backup_id": backup_id, "enabled": False}


def receipt_path(root: Path, operation_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", operation_id):
        raise ValueError("invalid operation_id")
    return checked(
        root,
        root / ".skill-op-receipts" / (hashlib.sha256(operation_id.encode()).hexdigest() + ".json"),
    )


def metadata_sha256(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def observed_skill_state(root: Path, name: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
        raise ValueError("invalid observation name")
    active, disabled = checked(root, root / name), checked(root, root / ".disabled" / name)
    if active.exists() and disabled.exists():
        return {"name": name, "state": "conflict", "tree_sha256": None}
    target = active if active.exists() else disabled if disabled.exists() else None
    return {
        "name": name,
        "state": "active" if target == active else "disabled" if target else "absent",
        "tree_sha256": metadata_sha256({"files": inventory(root, target)}) if target else None,
    }


_REVIEW_RECORD = re.compile(r"[0-9a-f]{16}(?:[0-9a-f]{16})?\.json")


def review_folders(root: Path, operation_id: str) -> tuple[Path, Path]:
    """(current, legacy) reconciliation folders for one receipt.

    Current: ``.rv-<16hex>`` next to the receipt (short, Windows MAX_PATH safe).
    Legacy ``<64hex>.reviews`` (before 2026-12-10) is read only, never written.
    """
    receipt = receipt_path(root, operation_id)
    current = checked(root, receipt.parent / (".rv-" + receipt.stem[:16]))
    return current, receipt.with_suffix(".reviews")


def _review_entries(root: Path, operation_id: str) -> list[Path]:
    current, legacy = review_folders(root, operation_id)
    entries = list(current.iterdir()) if current.exists() else []
    try:
        if checked(root, legacy).exists():
            entries += list(legacy.iterdir())
    except OSError:
        # Legacy path may itself exceed MAX_PATH on deep roots: nothing readable there.
        pass
    return entries


def reconcile_receipt(root: Path, payload: dict, *, actor: str, reconcile_id: str) -> dict:
    if payload.get("confirmed") is not True:
        raise ValueError("manual reconciliation confirmation required")
    operation_id = str(payload.get("operation_id") or "")
    data = read_json(root, receipt_path(root, operation_id))
    if data.get("state") != "started" or metadata_sha256(data) != payload.get(
        "expected_receipt_sha256"
    ):
        raise ValueError("receipt changed or is not an unresolved operation")
    if not re.fullmatch(r"[0-9a-f]{64}", str(data.get("fingerprint") or "")):
        raise ValueError("receipt fingerprint invalid")
    if not isinstance(data.get("subject"), dict) or data["subject"].get("name") != payload.get(
        "name"
    ):
        raise ValueError("receipt subject unavailable or mismatched; manual inspection required")
    observation = observed_skill_state(root, str(payload.get("name") or ""))
    if (
        observation["state"] == "conflict"
        or observation["state"] != payload.get("expected_state")
        or observation["tree_sha256"] != payload.get("expected_tree_sha256")
    ):
        raise ValueError("observed state changed; inspect again")
    note = payload.get("note")
    if not isinstance(note, str) or not 1 <= len(note.strip()) <= 1000:
        raise ValueError("manual review note required")
    folder = review_folders(root, operation_id)[0]
    if len(_review_entries(root, operation_id)) >= 100:
        raise ValueError("reconciliation history limit")
    folder.mkdir(exist_ok=True)
    record = {
        "id": uuid.uuid4().hex[:16],
        "operation_id": operation_id,
        "reconcile_operation_id": reconcile_id,
        "receipt_sha256": metadata_sha256(data),
        "observation": observation,
        "actor": actor,
        "note": note.strip(),
        "created_at": datetime.now(UTC).isoformat(),
        "resolution": "acknowledged_observed_state",
        "original_operation_outcome": "unknown",
        "automatic_actions": [],
    }
    # Recheck immediately before recording; never rewrite the original execution receipt.
    if (
        metadata_sha256(read_json(root, receipt_path(root, operation_id)))
        != record["receipt_sha256"]
        or observed_skill_state(root, observation["name"]) != observation
    ):
        raise ValueError("receipt or filesystem changed during reconciliation")
    atomic_json(root, folder / (record["id"] + ".json"), record)
    return {
        "reconciliation": record,
        "original_receipt_preserved": True,
        "original_operation_outcome": "unknown",
        "service_catalog_eligible": False,
    }


def receipt_reconciliation(root: Path, operation_id: str, data: dict) -> dict | None:
    entries = _review_entries(root, operation_id)
    if len(entries) > 100:
        raise ValueError("reconciliation history limit")
    rows = [read_json(root, entry) for entry in entries if _REVIEW_RECORD.fullmatch(entry.name)]
    if not rows:
        return None
    latest = max(rows, key=lambda r: (r.get("created_at", ""), r.get("id", "")))
    observation = latest.get("observation")
    if (
        latest.get("operation_id") != operation_id
        or latest.get("receipt_sha256") != metadata_sha256(data)
        or not isinstance(observation, dict)
        or observed_skill_state(root, observation.get("name", "")) != observation
    ):
        return None
    return latest
