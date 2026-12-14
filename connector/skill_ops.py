"""로컬 스킬 관리 ops 실행기 — workmateboard skill_bridge ops부 포팅.

서버(/api/v1/connectors/self/skill-ops*)가 큐잉한 op를 커넥터
credential로 폴링해 이 머신의 스킬 디렉터리(AGENTCENTER_SKILL_DIRS와
동일 규약)에 실행하고 결과를 보고한다. 서버는 호스트 FS에 접근할 수
없으므로 모든 변경은 이 실행기를 통해서만 일어난다.

op 종류:

- ``set_enabled`` — ``<root>/.disabled/<name>`` 이동으로 활성/비활성 토글
- ``read_file`` — 스킬 내 파일 읽기(512KB, 텍스트만)
- ``write_file`` — 스킬 내 파일 쓰기(512KB, 기존 파일은 .bak 백업)
- ``install_git`` — https git clone → SKILL.md 포함 트리를 스킬로 설치
- ``upload`` — 파일 목록 payload로 스킬 설치(파일 수·합계 크기 상한)
- ``uninstall`` — ``<root>/.trash/<name>-<backup_id>`` 이동(삭제 아님)

경로 안전: 모든 쓰기/읽기는 ``_safe_join``/``_child_dir``/
``_valid_skill_name``으로 스킬 디렉터리 이탈(``..``, 절대경로,
심볼릭 링크)을 차단한다 — jobMate 원본과 동일 규칙.

외부 의존성: stdlib + git CLI 서브프로세스만 사용한다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from connector import skill_backup as recovery
from connector.skill_actions import _TREE_MAX_BYTES, _check_tree_limits
from connector.skill_inventory import SkillInventorySync, package_digest, parse_skill_dirs_env

logger = logging.getLogger("agentcenter.skill_ops")

GIT_TIMEOUT = 120.0
WRITE_MAX_BYTES = 512 * 1024
# read_file이 result에 싣는 content 상한 — 서버 result 본문 상한
# (1MB) 안에 JSON 이스케이프 확장(제어문자 \uXXXX 최대 6배)을 감안한
# 안전 마진. 초과분은 truncated 플래그와 함께 잘라 보고한다 —
# 상한 초과 파일이 result POST 413으로 op를 영구 queued에 묶는
# poison-pill을 방지한다.
RESULT_CONTENT_MAX_BYTES = 128 * 1024
# korean-content-v2 read_skill_doc — SKILL.md only, same bound as the server source limit.
SKILL_DOC_MAX_BYTES = 64 * 1024
UPLOAD_MAX_FILES = 200
UPLOAD_MAX_BYTES = 512 * 1024
# 스킬 디렉터리명 — 단일 경로 세그먼트만 허용(name 경로 탈출 차단).
_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")
# install_git 기본 허용 호스트 — 서버와 동일하게 env로 확장 가능.
_GIT_HOSTS_ENV = "AGENTCENTER_SKILL_GIT_HOSTS"
_DEFAULT_GIT_HOSTS = frozenset({"github.com"})
# pending 폴링 한 사이클 처리 상한 — 대량 큐가 수집 루프를 굶기지 않게.
_MAX_PENDING_PER_CYCLE = 10
# 서버 pending 응답의 op 목록 키 — 계약은 "ops", 구형/변형은 "items" 허용.
_PENDING_KEYS = ("ops", "items")


def _safe_join(root: Path, rel: str) -> Path | None:
    """스킬 디렉터리 내부 경로 해석 — 탈출/절대경로/.. 차단."""
    rel = rel.strip().replace("\\", "/")
    if not rel or rel.startswith("/") or "\x00" in rel:
        return None
    parts = PurePosixPath(rel).parts
    if not parts or any(seg in ("..", "") for seg in parts):
        return None
    base = root.resolve()
    target = (base / Path(*parts)).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def _valid_skill_name(name: str) -> bool:
    """스킬명 검증 — 경로 구분자/.. /빈 문자열/점 시작 이름 거부."""
    return bool(_SKILL_NAME_RE.fullmatch(name)) and not name.startswith(".")


def _child_dir(parent: Path, name: str) -> Path | None:
    """parent/name을 resolve해 parent 직속인지 확인 — 심볼릭 링크 이탈 차단."""
    base = parent.resolve()
    cand = (base / name).resolve()
    return cand if cand.parent == base else None


def _looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def _check_dir_size(root: Path) -> None:
    """디렉터리 트리의 총 바이트 상한 검사 — .git 팩 등 worktree
    검사(_check_tree_limits)가 제외하는 영역에 사용한다.
    심볼릭 링크는 따라가지 않고 lstat 크기만 더한다."""
    if not root.is_dir():
        return
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
            if total > _TREE_MAX_BYTES:
                raise ValueError("repo .git exceeds size limit")


def _tree_has_symlink(root: Path) -> bool:
    """트리 안에 심볼릭 링크가 하나라도 있으면 True — followlinks=False로
    링크 자체는 탐색하되 대상은 따라가지 않는다."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in dirnames + filenames:
            if os.path.islink(os.path.join(dirpath, name)):
                return True
    return False


def _allowed_git_hosts() -> set[str]:
    hosts = set(_DEFAULT_GIT_HOSTS)
    for h in os.environ.get(_GIT_HOSTS_ENV, "").split(","):
        h = h.strip().lower()
        if h:
            hosts.add(h)
    return hosts


class SkillOpsEngine:
    """스킬 디렉터리에 대한 op 실행 — 디렉터리 해석 + FS 변경만 담당.

    dirs는 ``{source_id: root}`` — scan과 동일 규약
    (parse_skill_dirs_env 결과). 모든 op 실패는 SkillOpsError 또는
    ValueError로 보고되고, 호출부가 result POST로 변환한다."""

    def __init__(self, dirs: dict[str, Path] | None = None) -> None:
        self._dirs = dirs if dirs is not None else parse_skill_dirs_env()

    # ---- 공통 탐색 -------------------------------------------------------

    def _find_skill_dir(self, source_id: str, name: str) -> Path | None:
        """(enabled/disabled 무관) 스킬 디렉터리 탐색 — 없으면 None."""
        root = self._dirs.get(source_id)
        if root is None or not _valid_skill_name(name):
            return None
        for sub in (root, root / ".disabled"):
            recovery.checked(root, sub / name)
            cand = _child_dir(sub, name)
            if cand is not None and cand.is_dir():
                return cand
        return None

    def _resolve_in_skill(self, skill_dir: Path, rel: str) -> Path | None:
        return _safe_join(skill_dir, rel)

    # ---- git -------------------------------------------------------------

    def _git(self, *args: str, cwd: Path | None = None) -> tuple[int, str]:
        git = shutil.which("git")
        if not git:
            return 127, "git not found"
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_ASKPASS"] = ""
        # LFS 포인터 파일의 대용량 smudge 다운로드를 막는다 — 스킬은
        # 코드/문서 트리이지 LFS 오브젝트 저장소가 아니다.
        env["GIT_LFS_SKIP_SMUDGE"] = "1"
        try:
            proc = subprocess.run(  # noqa: S603 - 고정 argv, url/ref는 서버 검증
                [git, *args],
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT,
                cwd=str(cwd) if cwd else None,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return 1, f"git failed: {type(e).__name__}"
        return proc.returncode, (proc.stderr or proc.stdout or "").strip()[:500]

    # ---- op 핸들러 ---------------------------------------------------------

    def _op_set_enabled(self, p: dict[str, Any]) -> dict[str, Any]:
        root = self._dirs.get(str(p.get("source_id") or ""))
        name = str(p.get("name") or "")
        enabled = p.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        if root is None:
            raise ValueError("unknown source_id")
        if not _valid_skill_name(name):
            raise ValueError("invalid skill name")
        disabled = root / ".disabled"
        recovery.checked(root, root / name)
        recovery.checked(root, disabled / name)
        if enabled:
            src = _child_dir(disabled, name)
            dst = _child_dir(root, name)
        else:
            src = _child_dir(root, name)
            dst = _child_dir(disabled, name)
        if src is None or dst is None:
            raise ValueError("skill path escapes source root")
        if not src.is_dir():
            raise ValueError(f"skill not found: {name}")
        if dst.exists():
            raise ValueError(f"target already exists: {dst.name}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        return {"moved": name, "enabled": enabled}

    def _op_read_file(self, p: dict[str, Any]) -> dict[str, Any]:
        skill = self._find_skill_dir(str(p.get("source_id") or ""), str(p.get("name") or ""))
        if skill is None:
            raise ValueError("skill not found")
        recovery.checked(self._dirs[str(p["source_id"])], skill / str(p.get("path") or ""))
        target = self._resolve_in_skill(skill, str(p.get("path") or ""))
        if target is None or not target.is_file():
            raise ValueError("invalid path or not a file")
        size = target.stat().st_size
        truncated = size > RESULT_CONTENT_MAX_BYTES
        # 상한까지만 읽는다 — 대형 파일을 통째로 메모리에 올리지 않는다.
        with target.open("rb") as f:
            data = f.read(RESULT_CONTENT_MAX_BYTES)
        if _looks_binary(data):
            raise ValueError("binary file")
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            if not truncated:
                raise ValueError("file is not utf-8 text") from None
            # 잘린 꼬리가 멀티바이트 경계에 걸렸을 수 있다 — 마지막
            # 최대 3바이트를 줄여가며 재시도하고, 그래도 실패하면
            # 파일 자체가 utf-8이 아닌 것으로 본다.
            content = ""
            for cut in range(1, 4):
                try:
                    content = data[:-cut].decode("utf-8")
                    break
                except UnicodeDecodeError:
                    continue
            else:
                raise ValueError("file is not utf-8 text") from None
        out: dict[str, Any] = {"content": content, "path": str(p.get("path"))}
        if truncated:
            out["truncated"] = True
            out["size_bytes"] = size
        return out

    def _op_read_skill_doc(self, p: dict[str, Any]) -> dict[str, Any]:
        """korean-content-v2: SKILL.md text only, with the package digest before and after.

        Read-only. No other file is read. The server refuses the text when either digest
        differs from the digest the user consented to, so a folder changing during the read
        is never translated under the old identity."""
        source_id = str(p.get("source_id") or "")
        name = str(p.get("name") or "")
        skill = self._find_skill_dir(source_id, name)
        if skill is None:
            raise ValueError("skill not found")
        before = package_digest(skill) or ""
        target = skill / "SKILL.md"
        recovery.checked(self._dirs[source_id], target)
        if target.is_symlink() or not target.is_file():
            raise ValueError("SKILL.md missing or not a regular file")
        with target.open("rb") as f:
            data = f.read(SKILL_DOC_MAX_BYTES)
        if _looks_binary(data):
            raise ValueError("SKILL.md is not a bounded text file")
        # 상한을 넘는 문서는 끝을 잘라 보낸다 — frontmatter·개요는 선두에 있어
        # 설명·사용법 생성에 충분하고, 잘린 꼬리 때문에 문서 전체를 번역 불가로
        # 버리는 것보다 낫다.
        truncated = target.stat().st_size > len(data)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as e:
            # 절단면의 멀티바이트 문자 절삭만 허용한다 — 파일을 끝까지 읽은
            # 경우라면 절단 artifact가 있을 수 없으므로 decode 실패는 비UTF-8 거부.
            if truncated and e.start >= len(data) - 4:
                text = data[: e.start].decode("utf-8")
            else:
                raise ValueError("SKILL.md is not utf-8 text") from None
        after = package_digest(skill) or ""
        return {
            "source_id": source_id,
            "name": name,
            "text": text,
            "bytes": len(data),
            "truncated": truncated,
            "package_sha256_before": before,
            "package_sha256_after": after,
        }

    def _op_write_file(self, p: dict[str, Any]) -> dict[str, Any]:
        skill = self._find_skill_dir(str(p.get("source_id") or ""), str(p.get("name") or ""))
        if skill is None:
            raise ValueError("skill not found")
        recovery.checked(self._dirs[str(p["source_id"])], skill / str(p.get("path") or ""))
        target = self._resolve_in_skill(skill, str(p.get("path") or ""))
        if target is None:
            raise ValueError("invalid path")
        content = str(p.get("content") or "")
        data = content.encode("utf-8")
        if len(data) > WRITE_MAX_BYTES:
            raise ValueError("content exceeds 512KB")
        backup = False
        if target.exists():
            # .bak가 심볼릭 링크면 copy2가 링크 대상을 따라가 임의
            # 파일을 덮어쓴다(설치된 git 스킬이 심링크를 심을 수 있음).
            # 링크 자체를 먼저 제거하고 일반 파일로 백업한다.
            bak = target.with_suffix(target.suffix + ".bak")
            # 심볼릭 링크·하드링크(nlink>1)는 copy2가 공유 inode/링크
            # 대상을 통해 의도하지 않은 파일을 변경한다 — 링크만 제거.
            if bak.is_symlink() or (bak.exists() and os.stat(bak).st_nlink > 1):
                bak.unlink()
            try:
                shutil.copy2(target, bak)
                backup = True
            except OSError as e:
                raise ValueError(f"backup failed: {type(e).__name__}") from e
        target.parent.mkdir(parents=True, exist_ok=True)
        # Replace the directory entry, never modify a shared hardlink inode in place.
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            staged = Path(stream.name)
        recovery.checked(self._dirs[str(p["source_id"])], target)
        if target.exists():
            shutil.copymode(target, staged)
        os.replace(staged, target)
        return {"written": str(p.get("path")), "backup": backup}

    def _op_install_git(self, p: dict[str, Any]) -> dict[str, Any]:
        root = self._dirs.get(str(p.get("source_id") or ""))
        url = str(p.get("url") or "")
        ref = str(p.get("ref") or "").strip()
        want_name = str(p.get("name") or "").strip()
        if root is None:
            raise ValueError("unknown source_id")
        if not url.startswith("https://"):
            raise ValueError("url must be https")
        # SSRF 방지 — git clone 대상 호스트를 allowlist로 재검증한다.
        # 내부망/루프백/메타데이터 호스트로의 clone을 여기서 차단한다.
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower()
        if host not in _allowed_git_hosts():
            raise ValueError("git host not allowed")
        if parsed.port not in (None, 443):
            raise ValueError("git port not allowed")
        # git 옵션 주입(ref 선행 '-') 차단 — 서버도 검증하지만 이중 방어.
        if ref and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", ref):
            raise ValueError("invalid ref")
        root.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="agentcenter-skill-"))
        try:
            args = ["clone", "--depth", "1", "--no-checkout"]
            if ref:
                args += ["--branch", ref]
            args += [url, str(tmp / "repo")]
            code, out = self._git(*args)
            if code != 0:
                raise ValueError(f"git clone failed: {out or f'exit {code}'}")
            repo_dir = tmp / "repo"
            # .git 팩 크기를 checkout 전에 실측 — worktree 구체화 전에
            # 과대 repo를 차단한다. (clone 다운로드 자체는 이미 발생했
            # 으므로 잔여 위험은 GIT_TIMEOUT×대역폭 — tmp는 finally에서
            # 항상 삭제된다.)
            _check_dir_size(repo_dir / ".git")
            code, out = self._git("checkout", cwd=repo_dir)
            if code != 0:
                raise ValueError(f"git checkout failed: {out or f'exit {code}'}")
            # 압축 해제/clone 트리 상한 — 대형 레포의 디스크 고갈 방지
            # (skill_actions._check_tree_limits와 동일 상한 공유).
            _check_tree_limits(repo_dir)
            # 심볼릭 링크가 포함된 트리는 설치하지 않는다 — 이후
            # write_file 등의 경로 해석을 우회할 통로가 될 수 있다.
            if _tree_has_symlink(repo_dir):
                raise ValueError("repo contains symbolic links")
            # SKILL.md 위치 탐색 — repo 루트 또는 단일 최상위 하위 디렉터리.
            skill_root = repo_dir if (repo_dir / "SKILL.md").is_file() else None
            if skill_root is None:
                subs = [
                    d
                    for d in repo_dir.iterdir()
                    if d.is_dir() and not d.name.startswith(".") and not d.is_symlink()
                ]
                with_md = [d for d in subs if (d / "SKILL.md").is_file()]
                if len(with_md) == 1:
                    skill_root = with_md[0]
            if skill_root is None:
                raise ValueError("no SKILL.md found in cloned repo")
            if want_name:
                if not _valid_skill_name(want_name):
                    raise ValueError("invalid skill name")
                name = want_name
            else:
                name = skill_root.name
                if not _valid_skill_name(name):
                    raise ValueError("invalid skill name")
            dest = root / name
            n = 2
            while dest.exists() or dest.is_symlink():
                dest = root / f"{name}-{n}"
                n += 1
            if skill_root == repo_dir:
                # repo 전체가 스킬 — .git을 제외하고 내용만 이동한다.
                dest.mkdir(parents=True, exist_ok=False)
                for item in repo_dir.iterdir():
                    if item.name == ".git":
                        continue
                    shutil.move(str(item), dest / item.name)
            else:
                shutil.move(str(skill_root), str(dest))
            return {"installed": dest.name, "source": "git"}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _op_upload(self, p: dict[str, Any]) -> dict[str, Any]:
        root = self._dirs.get(str(p.get("source_id") or ""))
        name = str(p.get("name") or "")
        files = p.get("files")
        if root is None or not name or not isinstance(files, list):
            raise ValueError("invalid upload payload")
        if not _valid_skill_name(name):
            raise ValueError("invalid skill name")
        if len(files) > UPLOAD_MAX_FILES:
            raise ValueError("too many files")
        dest_root = _child_dir(root, name)
        if dest_root is None:
            raise ValueError("skill path escapes source root")
        # dest_root 자체가 심볼릭 링크면 쓰지 않는다(경로 이탈 방지).
        if (root.resolve() / name).is_symlink():
            raise ValueError("skill path is a symlink")
        dest_root.mkdir(parents=True, exist_ok=True)
        written = 0
        total = 0
        for f in files:
            if not isinstance(f, dict):
                raise ValueError("invalid file entry")
            rel = str(f.get("path") or "")
            content = f.get("content")
            if not isinstance(content, str):
                raise ValueError("file content must be text")
            target = _safe_join(dest_root, rel)
            if target is None:
                raise ValueError(f"unsafe path: {rel[:80]}")
            data = content.encode("utf-8")
            total += len(data)
            if total > UPLOAD_MAX_BYTES:
                raise ValueError("upload exceeds 512KB")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written += 1
        return {"installed": name, "files": written}

    def _op_uninstall(self, p: dict[str, Any]) -> dict[str, Any]:
        skill = self._find_skill_dir(str(p.get("source_id") or ""), str(p.get("name") or ""))
        root = self._dirs.get(str(p.get("source_id") or ""))
        if skill is None or root is None:
            raise ValueError("skill not found")
        return recovery.save_backup(root, skill, remove=True)

    def _op_backup(self, p: dict[str, Any]) -> dict[str, Any]:
        skill = self._find_skill_dir(str(p.get("source_id") or ""), str(p.get("name") or ""))
        if skill is None:
            raise ValueError("skill not found")
        return recovery.save_backup(self._dirs[str(p["source_id"])], skill, remove=False)

    def _op_restore(self, p: dict[str, Any]) -> dict[str, Any]:
        root = self._dirs.get(str(p.get("source_id") or ""))
        if root is None:
            raise ValueError("unknown source_id")
        return recovery.restore_backup(
            root, str(p.get("backup_id") or ""), confirmed=p.get("confirmed") is True
        )

    def _op_list_backups(self, p: dict[str, Any]) -> dict[str, Any]:
        root = self._dirs.get(str(p.get("source_id") or ""))
        if root is None:
            raise ValueError("unknown source_id")
        folder = recovery.checked(root, root / ".backups")
        items = []
        if folder.is_dir():
            for record in sorted(folder.iterdir())[:201]:
                if not re.fullmatch(r"[0-9a-f]{32}", record.name):
                    continue
                try:
                    data, _content = recovery.load_backup(root, record.name)
                    items.append(
                        {
                            k: data[k]
                            for k in (
                                "backup_id",
                                "name",
                                "created_at",
                                "original_enabled",
                            )
                        }
                        | {
                            "state": "ready",
                            "restore_available": not (
                                recovery.checked(root, root / data["name"]).exists()
                                or recovery.checked(
                                    root, root / ".disabled" / data["name"]
                                ).exists()
                            ),
                        }
                    )
                except (OSError, ValueError):
                    items.append(
                        {"backup_id": record.name, "state": "invalid", "restore_available": False}
                    )
        return {"backups": items[:200], "truncated": len(items) > 200}

    def _op_recovery_status(self, p: dict[str, Any]) -> dict[str, Any]:
        root = self._dirs.get(str(p.get("source_id") or ""))
        if root is None:
            raise ValueError("unknown source_id")
        operation_id = str(p.get("operation_id") or "")
        backup_id = str(p.get("backup_id") or "")
        if not operation_id and not backup_id:
            raise ValueError("operation_id or backup_id required")
        result: dict[str, Any] = {
            "receipt_state": "not_requested",
            "backup_state": "not_requested",
            "restore_available": False,
            "manual_review_required": False,
            "automatic_actions": [],
            "service_catalog_eligible": False,
        }
        if operation_id:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", operation_id):
                raise ValueError("invalid operation_id")
            receipt = recovery.checked(
                root,
                root
                / ".skill-op-receipts"
                / (hashlib.sha256(operation_id.encode()).hexdigest() + ".json"),
            )
            result["operation_id"] = operation_id
            if not receipt.exists():
                result["receipt_state"] = "missing"
                result["manual_review_required"] = True
            else:
                try:
                    data = recovery.read_json(root, receipt)
                    if not re.fullmatch(
                        r"[0-9a-f]{64}", str(data.get("fingerprint") or "")
                    ) or data.get("operation_id") not in (None, operation_id):
                        raise ValueError("invalid receipt identity")
                    cached = data.get("result")
                    result["receipt_sha256"] = recovery.metadata_sha256(data)
                    subject = data.get("subject") or {}
                    if not isinstance(subject, dict):
                        raise ValueError("invalid receipt subject")
                    name = p.get("name") or subject.get("name")
                    if name:
                        if subject.get("name") and subject["name"] != name:
                            raise ValueError("receipt subject mismatch")
                        result["observation"] = recovery.observed_skill_state(root, name)
                    if data.get("state") == "done" and isinstance(cached, dict):
                        result["receipt_state"] = "completed"
                        found_id = cached.get("backup_id")
                        if backup_id and found_id and backup_id != found_id:
                            raise ValueError("receipt and backup mismatch")
                        backup_id = backup_id or str(found_id or "")
                    else:
                        result["receipt_state"] = "outcome_unknown"
                        result["manual_review_required"] = True
                        resolution = recovery.receipt_reconciliation(root, operation_id, data)
                        if resolution is not None:
                            result.update(
                                receipt_state="manually_reconciled",
                                manual_review_required=False,
                                reconciliation=resolution,
                                original_operation_outcome="unknown",
                            )
                except (OSError, ValueError):
                    result["receipt_state"] = "invalid"
                    result["manual_review_required"] = True
                    return result
        if backup_id:
            result["backup_id"] = backup_id
            try:
                data, _content = recovery.load_backup(root, backup_id)
                conflicts = (
                    recovery.checked(root, root / data["name"]).exists()
                    or recovery.checked(root, root / ".disabled" / data["name"]).exists()
                )
                result.update(
                    backup_state="ready",
                    name=data["name"],
                    restore_available=not conflicts,
                    restore_block_reasons=["target_exists"] if conflicts else [],
                    restore_requires_confirmation=True,
                    restore_enabled=False,
                )
            except (OSError, ValueError):
                result.update(
                    backup_state="invalid_or_incomplete",
                    manual_review_required=True,
                    restore_block_reasons=["backup_integrity_unverified"],
                )
        if result["manual_review_required"]:
            result["restore_available"] = False
            result.setdefault("restore_block_reasons", []).append("manual_reconciliation_required")
        return result

    def _op_reconcile(self, p: dict[str, Any]) -> dict[str, Any]:
        root = self._dirs.get(str(p.get("source_id") or ""))
        if root is None:
            raise ValueError("unknown source_id")
        return recovery.reconcile_receipt(
            root, p, actor=p.get("_actor", "unknown"), reconcile_id=p.get("_operation_id", "")
        )

    # ---- 디스패치 ---------------------------------------------------------

    def run_op(self, op_row: dict[str, Any]) -> tuple[str, dict[str, Any] | None, str | None]:
        """op 1건 실행 — (status, result, error)."""
        op = str(op_row.get("op") or "")
        payload = op_row.get("payload") or {}
        if not isinstance(payload, dict):
            return "failed", None, "invalid payload"
        handler: Callable[[dict[str, Any]], dict[str, Any]] | None = {
            "set_enabled": self._op_set_enabled,
            "read_file": self._op_read_file,
            "read_skill_doc": self._op_read_skill_doc,
            "write_file": self._op_write_file,
            "install_git": self._op_install_git,
            "upload": self._op_upload,
            "uninstall": self._op_uninstall,
            "backup": self._op_backup,
            "restore": self._op_restore,
            "list_backups": self._op_list_backups,
            "recovery_status": self._op_recovery_status,
            "reconcile": self._op_reconcile,
        }.get(op)
        if handler is None:
            return "failed", None, f"unknown op: {op}"
        receipt = None
        started_here = False
        try:
            if op in {"set_enabled", "write_file", "uninstall", "backup", "restore", "reconcile"}:
                root = self._dirs.get(str(payload.get("source_id") or ""))
                if root is None:
                    raise ValueError("unknown source_id")
                op_id = str(op_row.get("id") or "")
                if not op_id:
                    raise ValueError("operation id required")
                fingerprint = hashlib.sha256(
                    json.dumps(
                        {"op": op, "payload": payload},
                        sort_keys=True,
                    ).encode()
                ).hexdigest()
                folder = recovery.checked(root, root / ".skill-op-receipts")
                folder.mkdir(exist_ok=True)
                receipt = folder / (hashlib.sha256(op_id.encode()).hexdigest() + ".json")
                recovery.checked(root, receipt)
                try:
                    with receipt.open("x", encoding="utf-8") as stream:
                        started_here = True
                        json.dump(
                            {
                                "fingerprint": fingerprint,
                                "state": "started",
                                "operation_id": op_id,
                                "op": op,
                                "subject": {
                                    k: payload[k]
                                    for k in ("source_id", "name", "backup_id", "path", "enabled")
                                    if k in payload
                                },
                            },
                            stream,
                        )
                        stream.flush()
                        os.fsync(stream.fileno())
                except FileExistsError:
                    cached = recovery.read_json(root, receipt)
                    if cached.get("fingerprint") != fingerprint:
                        raise ValueError("operation id payload mismatch") from None
                    if cached.get("state") != "done":
                        raise ValueError(
                            "operation outcome unknown; reconcile before retry"
                        ) from None
                    if not isinstance(cached.get("result"), dict):
                        raise ValueError("invalid execution receipt") from None
                    return "done", cached["result"], None
            result = handler(
                {
                    **payload,
                    "_actor": str(op_row.get("created_by") or "unknown"),
                    "_operation_id": str(op_row.get("id") or ""),
                }
            )
            if receipt is not None:
                result = {
                    **result,
                    "execution_receipt": {
                        "state": "completed",
                        "operation_id": op_id,
                        "fingerprint": fingerprint,
                    },
                }
                recovery.atomic_json(
                    root,
                    receipt,
                    {
                        "fingerprint": fingerprint,
                        "state": "done",
                        "result": result,
                        "operation_id": op_id,
                        "op": op,
                    },
                )
            return "done", result, None
        except Exception as e:
            logger.warning("skill op %s failed: %s", op_row.get("id"), e)
            if receipt is not None and (started_here or "outcome unknown" in str(e)):
                return (
                    "failed",
                    {
                        "execution_receipt": {
                            "state": "outcome_unknown",
                            "operation_id": str(op_row.get("id") or ""),
                        },
                        "manual_review_required": True,
                    },
                    str(e)[:500],
                )
            return "failed", None, str(e)[:500]


class SkillOpsRunner:
    """서버 ops 큐 폴링 → claim → 실행 → result 보고.

    http는 CollectorHTTP(또는 get_json/post_json을 제공하는 호환 객체).
    ops는 머신 스코프다 — 실행 전에 POST .../claim으로 원자 선점하고
    발급된 claim_token을 result에 포함해야 한다. claim 없이 실행하면
    result POST가 422/409로 거부되고, 비멱등 op(install_git 등)가
    결과 유실 시 무한 재실행될 수 있기 때문이다. 한 사이클에 최대
    _MAX_PENDING_PER_CYCLE건만 처리한다."""

    def __init__(
        self,
        http: Any,
        *,
        engine: SkillOpsEngine | None = None,
    ) -> None:
        self._http = http
        self._engine = engine if engine is not None else SkillOpsEngine()
        self._inventory = SkillInventorySync(http, dirs=self._engine._dirs)
        self._pending_sources: set[str] = set()
        # 마지막 poll_once가 관측한 pending 큐 깊이 — status reporter가
        # 큐 요약을 보고할 때 사용. 미수집/응답 깨짐이면 None(0이 아님).
        self.last_pending: int | None = None

    def _get(self, path: str) -> dict[str, Any] | None:
        get = getattr(self._http, "get_json", None)
        if get is not None:
            return get(path)
        return None

    def _post(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        post = getattr(self._http, "post_json", None)
        if post is not None:
            return post(path, payload)
        return 0, None

    def poll_once(self) -> dict[str, int]:
        """pending 조회 → 순차 실행·보고. {"done": n, "failed": n} 반환."""
        if self._pending_sources:
            try:
                observed = self._inventory.sync_once(force=True)
                if observed.get("synced") is True:
                    self._pending_sources.difference_update(
                        sid
                        for sid, reachable in observed.get("sources_reachable", {}).items()
                        if reachable is True
                    )
            except Exception:  # noqa: BLE001 — retry observation without replaying the mutation
                logger.warning("skill inventory refresh is still pending")
        data = self._get("/api/v1/connectors/self/skill-ops/pending")
        if not isinstance(data, dict):
            self.last_pending = None
            return {"done": 0, "failed": 0}
        ops = None
        for key in _PENDING_KEYS:
            cand = data.get(key)
            if isinstance(cand, list):
                ops = cand
                break
        if ops is None:
            self.last_pending = None
            return {"done": 0, "failed": 0}
        self.last_pending = len(ops)
        counts = {"done": 0, "failed": 0}
        for row in ops[:_MAX_PENDING_PER_CYCLE]:
            if not isinstance(row, dict):
                continue
            op_id = str(row.get("id") or "")
            if not op_id:
                continue
            # 실행 전 선점 — claim_token fencing. 다른 커넥터가 이미
            # 잡았거나(409) 종료된 op는 건너뛴다.
            code, resp = self._post(f"/api/v1/connectors/self/skill-ops/{op_id}/claim", {})
            if code != 200 or not isinstance(resp, dict):
                logger.warning("skill op claim failed id=%s http=%s", op_id, code)
                continue
            if str(resp.get("status") or "") != "running":
                continue
            token = str(resp.get("claim_token") or "")
            if not token:
                logger.warning("skill op claim missing token id=%s", op_id)
                continue
            execution_row = {**row, **resp}
            status, result, error = self._engine.run_op(execution_row)
            if status == "done" and row.get("op") in {
                "set_enabled",
                "write_file",
                "uninstall",
                "restore",
                "upload",
                "install_git",
            }:
                try:
                    observed = self._inventory.sync_once(force=True)
                    synced = (
                        observed.get("synced") is True
                        and observed.get("sources_reachable", {}).get(
                            execution_row.get("payload", {}).get("source_id")
                        )
                        is True
                    )
                except Exception:  # noqa: BLE001 — mutation succeeded; observation is separate
                    synced = False
                source_id = str(execution_row.get("payload", {}).get("source_id") or "")
                if synced:
                    self._pending_sources.discard(source_id)
                else:
                    self._pending_sources.add(source_id)
                result = {
                    **(result or {}),
                    "inventory_sync": {
                        "state": "synced" if synced else "pending",
                    },
                }
            body: dict[str, Any] = {"status": status, "claim_token": token}
            if result is not None:
                body["result"] = result
            if error:
                body["error"] = error
            code, _resp = self._post(f"/api/v1/connectors/self/skill-ops/{op_id}/result", body)
            if code == 200:
                counts[status] += 1
            else:
                logger.warning("skill op result POST failed id=%s http=%s", op_id, code)
        return counts
