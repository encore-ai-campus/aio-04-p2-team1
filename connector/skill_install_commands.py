"""Change-operation Skill install executor.

The server never ships package bytes with a command; the caller supplies a ``stage``
callable that materialises the reviewed package on disk. Immediately before the local
write the executor requests a write grant and sends the staged package hash
(``skill-package-content-v1`` framing). If the grant is refused, nothing is written.

This module does not poll the local collector queues and does not touch collector
state. It only speaks the command protocol: list -> claim -> authorize-write ->
local install -> results.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import os
import re
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

PACKAGE_POLICY = "skill-package-content-v1"
MAX_FILES = 10000
MAX_TOTAL_BYTES = 200 * 1024 * 1024
MAX_PER_CYCLE = 10

# (staging, name) or (staging, name, skill_source_id) for a personal install.
Stager = Callable[[dict[str, Any]], "tuple[Path, str] | tuple[Path, str, str]"]


class InstallCommandError(Exception):
    """The package cannot be installed safely; nothing was written."""


def _walk_package(root: Path, *, allow_empty: bool = False) -> list[tuple[str, Path]]:
    root = Path(root)
    if not root.is_dir():
        raise InstallCommandError("staging root is not a directory")
    if root.is_symlink():
        raise InstallCommandError("staging root is a symlink")
    entries: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in dirnames:
            sub_dir = base / name
            # Windows junctions are not symlinks but still redirect outside the tree.
            if sub_dir.is_symlink() or getattr(sub_dir, "is_junction", lambda: False)():
                raise InstallCommandError("staging tree contains a symlink")
        for name in filenames:
            path = base / name
            if path.is_symlink():
                raise InstallCommandError("staging tree contains a symlink")
            if not stat.S_ISREG(path.lstat().st_mode):
                raise InstallCommandError("staging tree contains a special file")
            rel = path.relative_to(root).as_posix()
            if rel.startswith("/") or ".." in rel.split("/"):
                raise InstallCommandError("unsafe package path")
            entries.append((rel, path))
    if not entries and not allow_empty:
        raise InstallCommandError("staging tree is empty")
    if len(entries) > MAX_FILES:
        raise InstallCommandError("package has too many files")
    return sorted(entries, key=lambda item: item[0].encode("utf-8"))


def _canonical(entries: list[tuple[str, Path]]) -> list[tuple[str, Path]]:
    """Strip only a shared transport wrapper, mirroring the server policy."""
    paths = [rel for rel, _ in entries]
    while paths and "SKILL.md" not in paths and all("/" in p for p in paths):
        tops = {p.split("/", 1)[0] for p in paths}
        if len(tops) != 1:
            break
        entries = [(rel.split("/", 1)[1], path) for rel, path in entries]
        paths = [rel for rel, _ in entries]
    if "SKILL.md" not in paths:
        raise InstallCommandError("package has no SKILL.md")
    return entries


def package_inventory(root: Path) -> tuple[str, list[dict[str, Any]]]:
    """Return ``(package_sha256, inventory)`` for the staged package.

    The framing is identical to ``agentcenter.services.skill_package`` so the hash the
    connector sends equals the hash the approval was recorded against.
    """
    entries = _canonical(_walk_package(root))
    inventory: list[dict[str, Any]] = []
    total = 0
    for rel, path in entries:
        data = path.read_bytes()
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise InstallCommandError("package exceeds the size limit")
        inventory.append(
            {"path": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        )
    inventory.sort(key=lambda item: item["path"].encode("utf-8"))
    digest = hashlib.sha256(PACKAGE_POLICY.encode() + b"\x00")
    for item in inventory:
        name = item["path"].encode("utf-8")
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(int(item["size"]).to_bytes(8, "big"))
        digest.update(bytes.fromhex(str(item["sha256"])))
    return digest.hexdigest(), inventory


def tree_hash(root: Path) -> str:
    """Stable hash of an installed directory (results evidence).

    Unlike :func:`package_inventory` this does not require ``SKILL.md`` or a canonical
    package root: it must also describe a pre-existing or empty target so ``before``
    and ``after`` evidence stay comparable.
    """
    root = Path(root)
    if not root.is_dir():
        return "absent"
    entries = _walk_package(root, allow_empty=True)
    digest = hashlib.sha256(b"skill-installed-tree-v1\x00")
    for rel, path in entries:
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _resolve_name(name: str) -> str:
    """Single safe directory name, same character set as the server's skill names."""
    clean = str(name or "").strip()
    if not _SKILL_NAME_RE.fullmatch(clean) or clean.endswith("."):
        raise InstallCommandError("invalid skill name")
    return clean


def _safe_tree_hash(root: Path) -> str:
    try:
        return tree_hash(root)
    except (InstallCommandError, OSError):
        return ""


def _occupied(skills_dir: Path, name: str) -> bool:
    """An active or disabled Skill with this name already exists (or is a link/file)."""
    for path in (skills_dir / name, skills_dir / ".disabled" / name):
        if path.exists() or path.is_symlink():
            return True
    return False


MAX_PACKAGE_BYTES = 3 * 1024 * 1024


class ServerPackageStager:
    """Stage the approved package from ``GET /api/v1/commands/{id}/package``.

    Extracts the server's canonical zip into a private temp dir without executing
    anything. Rejects absolute/parent paths, links, duplicate (case-folded) names and
    size limits. The runner re-hashes the staged tree and the server re-checks that
    hash at authorize-write, so a tampered download cannot be installed.
    """

    def __init__(self, http: Any, *, workdir: str | os.PathLike[str] | None = None) -> None:
        self._http = http
        self._workdir = Path(workdir) if workdir else None
        self._temps: list[Path] = []

    def __call__(self, command: dict[str, Any]) -> tuple[Path, str]:
        command_id = str(command.get("id") or "")
        get = getattr(self._http, "get_json", None)
        data = get(f"/api/v1/commands/{command_id}/package") if get else None
        if not isinstance(data, dict) or not isinstance(data.get("archive_b64"), str):
            raise InstallCommandError("package unavailable from server")
        try:
            raw = base64.b64decode(data["archive_b64"], validate=True)
        except (binascii.Error, ValueError) as e:
            raise InstallCommandError("package encoding invalid") from e
        if len(raw) > MAX_PACKAGE_BYTES:
            raise InstallCommandError("package exceeds the size limit")
        root = Path(tempfile.mkdtemp(prefix="skill-stage-", dir=self._workdir))
        self._temps.append(root)
        self._extract(raw, root)
        source = data.get("skill_source_id")
        if isinstance(source, str) and source:
            # Personal install (radar-install-v1): the server names the consented source.
            return root, _resolve_name(str(data.get("name") or "")), source
        return root, _resolve_name(str(data.get("name") or ""))

    @staticmethod
    def _extract(raw: bytes, root: Path) -> None:
        seen: set[str] = set()
        total = 0
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_FILES:
                    raise InstallCommandError("package has too many files")
                for info in infos:
                    name = info.filename
                    parts = name.rstrip("/").split("/")
                    mode = (info.external_attr >> 16) & 0o170000
                    if (
                        not name
                        or name.startswith("/")
                        or "\\" in name
                        or any(p in ("", ".", "..") or ":" in p for p in parts)
                        or mode == 0o120000  # symlink entry
                    ):
                        raise InstallCommandError("unsafe package path")
                    if info.is_dir():
                        continue
                    key = name.casefold()
                    if key in seen:
                        raise InstallCommandError("duplicate package path")
                    seen.add(key)
                    total += info.file_size
                    if total > MAX_TOTAL_BYTES:
                        raise InstallCommandError("package exceeds the size limit")
                    dest = root.joinpath(*parts)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as src, dest.open("xb") as out:
                        shutil.copyfileobj(src, out)
        except (zipfile.BadZipFile, OSError) as e:
            raise InstallCommandError(f"package archive invalid: {e}") from e

    def cleanup(self) -> None:
        while self._temps:
            shutil.rmtree(self._temps.pop(), ignore_errors=True)


class SkillInstallCommandRunner:
    """Poll the connector command queue and install approved Skills.

    ``http`` must provide ``get_json(path)`` and ``post_json(path, payload, *,
    idempotency_key=None)`` returning ``(status_code, body)``, like
    ``connector.collector_common.CollectorHTTP``.
    """

    def __init__(
        self,
        http: Any,
        connector_id: str,
        skills_dir: str | os.PathLike[str] | None,
        *,
        stage: Stager | None = None,
        purpose: str = "apply",
        step_key: str = "install",
        source_dirs: dict[str, str | os.PathLike[str]] | None = None,
        after_install: Callable[[], Any] | None = None,
    ) -> None:
        self._http = http
        self._connector_id = str(connector_id or "")
        # skills_dir: default target for packages that name no source (catalog path).
        self._skills_dir = Path(skills_dir) if skills_dir else None
        self._stage = stage
        self._purpose = purpose
        self._step_key = step_key
        # radar-install-v1 R3: sources a package may name (AGENTCENTER_SKILL_INSTALL_SOURCES).
        self._source_dirs = {k: Path(v) for k, v in (source_dirs or {}).items()}
        self._after_install = after_install

    def _get(self, path: str) -> dict[str, Any] | None:
        get = getattr(self._http, "get_json", None)
        if get is None:
            return None
        data = get(path)
        return data if isinstance(data, dict) else None

    def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        """Call ``post_json`` with the adapter's keyword (connector CollectorHTTP)."""
        post = getattr(self._http, "post_json", None)
        if post is None:
            return 0, None
        code, body = post(path, payload, idempotency_key=idempotency_key)
        return code, body if isinstance(body, dict) else None

    def poll_once(self) -> dict[str, Any]:
        data = self._get(f"/api/v1/connectors/{self._connector_id}/commands")
        items = (data or {}).get("items")
        if not isinstance(items, list):
            return {"done": 0, "failed": 0, "blocked": 0, "results": []}
        counts = {"done": 0, "failed": 0, "blocked": 0}
        details: list[dict[str, Any]] = []
        handled = 0
        for row in items:
            if handled >= MAX_PER_CYCLE:
                break
            if not isinstance(row, dict):
                continue
            if str(row.get("action") or "") != "install":
                continue
            if str(row.get("status") or "") != "queued":
                continue
            command_id = str(row.get("id") or "")
            if not command_id:
                continue
            handled += 1
            try:
                outcome = self.run_command(row)
            finally:
                cleanup = getattr(self._stage, "cleanup", None)
                if callable(cleanup):
                    cleanup()
            details.append(outcome)
            key = str(outcome.get("status") or "blocked")
            if key in counts:
                counts[key] += 1
        return {**counts, "results": details}

    def run_command(self, command: dict[str, Any]) -> dict[str, Any]:
        command_id = str(command.get("id") or "")
        code, claim = self._post(f"/api/v1/commands/{command_id}/claim", {})
        if code != 200 or not claim:
            # Claim 실패는 우리 fence가 아니다 — 다른 주체가 소유하므로 보고하지 않는다.
            return {"command_id": command_id, "status": "blocked", "reason": f"claim_{code}"}
        if self._stage is None:
            return self._report_failure(
                command, claim, reason="no_stager", detail="no stager is configured"
            )
        try:
            staged = self._stage(command)
            staging, name = staged[0], staged[1]
            source = staged[2] if len(staged) > 2 else ""
            name = _resolve_name(name)
            staging = Path(staging)
            package_sha256 = package_inventory(staging)[0]
        except (InstallCommandError, OSError) as e:
            # claim 뒤 구성 실패도 결과를 보고해야 command가 running에 남지 않는다.
            return self._report_failure(
                command, claim, reason="stage_failed", detail=str(e)
            )
        skills_dir = self._source_dirs.get(source) if source else self._skills_dir
        if skills_dir is None:
            # 허용 목록 밖 소스(또는 기본 소스 미설정) — 쓰기 0건으로 멈춘다.
            return {
                **self._report_failure(
                    command,
                    claim,
                    reason="source_not_allowed",
                    detail=f"install source {source or '(default)'} is not allowed here",
                    name=name,
                ),
                "package_sha256": package_sha256,
            }
        target = skills_dir / name
        if _occupied(skills_dir, name):
            # 기존 Skill(활성·비활성)은 사용자 승인 없이 덮어쓰거나 지우지 않는다.
            # grant를 요청하기 전에 멈추므로 쓰기 0건, skipped로 보고한다.
            unchanged = _safe_tree_hash(target)
            return {
                **self._report_failure(
                    command,
                    claim,
                    reason="target_exists",
                    detail=f"a Skill named {name} is already installed; not overwritten",
                    name=name,
                    before=unchanged,
                    after=unchanged,
                ),
                "package_sha256": package_sha256,
            }

        auth_code, auth = self._post(
            f"/api/v1/commands/{command_id}/authorize-write",
            {
                "fencing_token": claim.get("fencing_token"),
                "plan_hash": command.get("payload_hash") or "",
                "purpose": self._purpose,
                "step_key": self._step_key,
                "expected_configuration_hash": claim.get("expected_configuration_hash") or "",
                "recovery_epoch": claim.get("recovery_epoch"),
                "package_sha256": package_sha256,
            },
        )
        # 실패 증거의 before는 쓰기 전에 잰다 — 쓰기 후에 재면 before가 사라진다.
        before = _safe_tree_hash(target)
        grant_id = str((auth or {}).get("grant_id") or "")
        if auth_code != 200:
            # 게시·해시 거절 — grant가 없으므로 쓰기는 0건, before와 after가 같다.
            error = ((auth or {}).get("error") or {}) if isinstance(auth, dict) else {}
            reason = str(error.get("code") or f"authorize_{auth_code}")
            return {
                **self._report_failure(
                    command,
                    claim,
                    reason=reason,
                    detail=f"authorize-write refused: {reason}",
                    name=name,
                    before=before,
                    after=before,
                ),
                "package_sha256": package_sha256,
            }

        try:
            self._install(staging, target, package_sha256)
            after = tree_hash(target)
        except (InstallCommandError, OSError) as e:
            # grant는 발급됐지만 쓰기가 실패했다 — grant를 소비하며 실패를 보고한다.
            return {
                **self._report_failure(
                    command,
                    claim,
                    reason="install_failed",
                    detail=str(e),
                    name=name,
                    before=before,
                    after=_safe_tree_hash(target),
                    grant_id=grant_id,
                ),
                "package_sha256": package_sha256,
            }

        if self._after_install is not None:
            # 설치 직후 인벤토리 1회 강제 동기화 — 확인 단계가 다음 주기를 기다리지 않게.
            try:
                self._after_install()
            except Exception:  # noqa: BLE001, S110 — sync failure never undoes the install
                pass
        result_code = self._submit(
            command_id,
            claim,
            status="succeeded",
            detail=f"installed {name}",
            name=name,
            before=before,
            after=after,
            grant_id=grant_id,
            verified=True,
        )
        return {
            "command_id": command_id,
            "status": "done" if result_code == 200 else "failed",
            "reason": "" if result_code == 200 else f"results_{result_code}",
            "grant_id": grant_id,
            "package_sha256": package_sha256,
            "installed_to": name,
        }

    def _submit(
        self,
        command_id: str,
        claim: dict[str, Any],
        *,
        status: str,
        detail: str,
        verified: bool,
        name: str = "",
        before: str = "",
        after: str = "",
        grant_id: str = "",
    ) -> int:
        """POST results — 성공·실패 보고의 본문을 한 곳에서 만든다."""

        def ref(kind: str) -> str:
            return f"skill:{name}:{kind}" if name else ""

        step: dict[str, Any] = {
            "step_key": self._step_key,
            "status": status,
            "detail": detail[:2000],
        }
        if grant_id:
            step["grant_id"] = grant_id
        code, _body = self._post(
            f"/api/v1/commands/{command_id}/results",
            {
                "fencing_token": claim.get("fencing_token"),
                "steps": [step],
                "before": {"configuration_hash": before, "ref": ref("before")},
                "after": {"configuration_hash": after, "ref": ref("after")},
                "requery": {
                    "configuration_hash": after,
                    "evidence_ref": ref("requery"),
                    "verified": verified,
                },
                "result_refs": [f"skill:{name}"] if name else [],
            },
            # 멱등 키는 명령 단위로 고정 — 같은 명령의 재전송을 replay로 만든다.
            idempotency_key=f"skill-install-{command_id}",
        )
        return code

    def _report_failure(
        self,
        command: dict[str, Any],
        claim: dict[str, Any],
        *,
        reason: str,
        detail: str,
        name: str = "",
        before: str = "",
        after: str = "",
        grant_id: str = "",
    ) -> dict[str, Any]:
        """설치를 멈춘 이유를 결과로 제출해 command를 running에서 끝낸다.

        grant 없이 쓴 실패 단계는 서버가 422로 거부하므로(원장 우회 차단), grant가
        없는 경로는 ``skipped`` 단계로 보고한다. 서버는 이를 재조회 미검증으로
        보아 target/operation을 failed로 수렴시킨다.
        """
        command_id = str(command.get("id") or "")
        code = self._submit(
            command_id,
            claim,
            status="failed" if grant_id else "skipped",
            detail=detail,
            verified=False,
            name=name,
            before=before,
            after=after,
            grant_id=grant_id,
        )
        return {
            "command_id": command_id,
            "status": "failed" if code == 200 else "blocked",
            "reason": reason,
            "detail": detail,
            "grant_id": grant_id,
            "reported": code == 200,
            "report_status": code,
        }

    @staticmethod
    def _install(staging: Path, target: Path, package_sha256: str) -> None:
        """Copy into a temp dir beside the target, re-verify the hash, then rename.

        Never removes an existing target: the rename happens only while the name is
        still free, so a concurrent install or a user-created Skill is not overwritten.
        """
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".skill-install-", dir=target.parent))
        try:
            for rel, path in _canonical(_walk_package(staging)):
                dest = tmp / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
            # 쓰기 직전 무결성 재검증 — 해시 계산 후 staging이 바뀌었으면 설치하지 않는다.
            if package_inventory(tmp)[0] != package_sha256:
                raise InstallCommandError("staged package changed after authorization")
            if target.exists() or target.is_symlink():
                raise InstallCommandError("install target appeared during install")
            os.rename(tmp, target)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
