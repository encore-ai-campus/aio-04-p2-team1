"""스킬 액션 실행기 — SkillRadar GitHub repo의 install/delete/scan.

서버(/api/v1/connectors/self/skill-actions*)가 큐잉한 액션을 커넥터
credential로 폴링해 이 머신에서 실행하고 결과를 보고한다.

절대 원칙:
- 레포 코드를 절대 실행하지 않는다 — clone/tarball은 파일로만 다루고
  install은 SKILL.md(또는 스킬 구조)가 확인된 트리만 skills 디렉터리로
  복사한다. hook/스크립트/바이너리 실행 경로는 없다.
- delete는 skills_dir 직계 자식만 허용한다 — repo 이름 정제 +
  resolve() 재검증으로 경로 이탈을 막는다.
- scan은 정적 패턴 검사만 한다(비밀값·위험 셸·난독화·권한 과다).
- 모든 subprocess/네트워크 호출에 타임아웃, git에는 GIT_TERMINAL_PROMPT=0
  (자격증명 프롬프트로 hang 방지). 토큰·파일 원문은 로그에 남기지 않는다.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from connector.collector_common import (
    _AUTH_RE,
    _JWT_RE,
    _PEM_RE,
    _TOKEN_PREFIX_RE,
    _URL_USERINFO_RE,
    _clip,
    _redact_secrets,
)

logger = logging.getLogger("agentcenter.skill_actions")

# ---------------------------------------------------------------------------
# 상수·검증
# ---------------------------------------------------------------------------

_ACTIONS = frozenset({"install", "delete", "scan"})
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_GIT_TIMEOUT = 120.0
_HTTP_TIMEOUT = 30.0
_TARBALL_MAX_BYTES = 64 * 1024 * 1024
_TARBALL_MAX_MEMBERS = 20_000
# 압축 해제 후/clone 후 트리 상한 — gzip bomb·거대 레포로 인한 디스크
# 고갈 방지. _check_tree_limits(clone/tarball)와 _copy_tree(설치 복사)가
# 같은 상한을 공유한다. .git은 카운트에서 제외한다(설치 대상이 아니며
# depth-1 clone의 객체는 작업 트리와 크기가 비례한다).
_TREE_MAX_FILES = 20_000
_TREE_MAX_BYTES = 256 * 1024 * 1024
_FILE_MAX_BYTES = 256 * 1024
_SCAN_MAX_FILES = 500
_FINDINGS_MAX = 200
_MAX_PENDING_PER_CYCLE = 10
_SKILLS_DIR_ENV = "AGENTCENTER_SKILLS_DIR"
_DEFAULT_SKILLS_DIR = "~/.agents/skills"
_GITHUB_BASE = "https://github.com"


class SkillActionError(Exception):
    """액션 실행 실패 — 메시지는 결과 error로 보고된다(비밀값 금지)."""


def sanitize_repo_name(full_name: str) -> str:
    """owner/repo 형태 검증 — 허용 문자 외·'..'·빈 세그먼트·슬래시 경계 거부.

    서버 측(routers/skill_actions._valid_repo_name)과 동일 규칙 —
    양쪽에서 독립 검증해 한쪽 우회가 통하지 않게 한다."""
    name = (full_name or "").strip()
    if (
        not name
        or len(name) > 200
        or not _REPO_NAME_RE.match(name)
        or name.startswith("/")
        or name.endswith("/")
        or "//" in name
    ):
        raise SkillActionError("invalid repo name")
    if ".." in name.split("/"):
        raise SkillActionError("invalid repo name")
    return name


def repo_leaf_name(full_name: str) -> str:
    """설치 디렉터리명 — repo의 마지막 세그먼트만 사용한다."""
    leaf = sanitize_repo_name(full_name).rsplit("/", 1)[-1]
    if leaf in (".", "..") or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$", leaf):
        raise SkillActionError("invalid repo name")
    return leaf


def default_skills_dir() -> Path:
    """기본 스킬 루트 — AGENTCENTER_SKILLS_DIR 또는 ~/.agents/skills."""
    raw = os.environ.get(_SKILLS_DIR_ENV, "").strip()
    return Path(raw).expanduser() if raw else Path(_DEFAULT_SKILLS_DIR).expanduser()


def resolve_skills_dir(action: dict[str, Any]) -> Path:
    """스킬 설치 루트 — AGENTCENTER_SKILLS_DIR 또는 기본값만 사용한다.

    구형 서버가 액션 dict에 실어 보낼 수 있는 ``skills_dir`` 키는 완전히
    무시한다 — 설치 경로는 서버 요청이 아니라 이 머신의 환경 설정만이
    결정해야 임의 경로 쓰기를 막을 수 있다. '..' 세그먼트는 resolve 전에
    문자열 단계에서 차단하고, 반환값은 resolve()된 정규 경로다."""
    del action  # skills_dir 등 액션 필드는 경로 결정에 사용하지 않는다
    base = default_skills_dir()
    if ".." in base.parts:
        raise SkillActionError("skills_dir must not contain '..'")
    resolved = base.resolve()
    if not resolved.is_absolute():
        raise SkillActionError("skills_dir must be an absolute path")
    return resolved


def _skills_target(skills_dir: Path, full_name: str) -> Path:
    """설치 대상 경로 — skills_dir 직계 자식만 허용(이탈 방지).

    skills_dir은 resolve()된 정규 경로이고 leaf는 구분자 없는 단일
    세그먼트라 parent 검사는 사실상 항상 통과하지만, 방어 계층으로 유지."""
    leaf = repo_leaf_name(full_name)
    target = skills_dir / leaf
    resolved = target.resolve() if target.exists() else target.absolute()
    if resolved.parent != skills_dir:
        raise SkillActionError("target escapes skills_dir")
    return target


# ---------------------------------------------------------------------------
# fetch — git clone 우선, 실패 시 GitHub tarball 폴백. 어떤 경우든 실행 없음.
# ---------------------------------------------------------------------------


def _git_available() -> str | None:
    return shutil.which("git")


def _check_tree_limits(root: Path) -> None:
    """압축 해제/clone 결과 트리의 파일 수·총 바이트 상한 검사.

    스트리밍 os.walk로 순회해 전체 목록을 메모리에 올리지 않는다.
    심볼릭 링크는 따라가지 않고 lstat 크기만 더한다. .git 디렉터리는
    설치 대상이 아니므로 제외한다. 상한 초과 시 SkillActionError."""
    files = 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            files += 1
            if files > _TREE_MAX_FILES:
                raise SkillActionError("repo tree exceeds file count limit")
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
            if total > _TREE_MAX_BYTES:
                raise SkillActionError("repo tree exceeds size limit")


def _git_head_sha(git: str, root: Path) -> str | None:
    """clone된 트리의 HEAD 커밋 sha — best-effort, 실패 시 None."""
    try:
        proc = subprocess.run(  # noqa: S603 - 고정 argv, 경로는 내부 생성
            [git, "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip().lower()
    return sha if re.fullmatch(r"[0-9a-f]{4,64}", sha) else None


def _fetch_via_git(repo: str, dest: Path) -> tuple[Path | None, str | None]:
    """git clone --depth 1 → (clone 루트, HEAD sha). 실패 시 (None, None).

    clone 성공 후 _check_tree_limits로 디스크 고갈을 차단한다 —
    상한 초과는 폴백 사유가 아니라 즉시 실패(같은 내용의 tarball도
    같은 상한에 걸린다)."""
    git = _git_available()
    if not git:
        return None, None
    url = f"{_GITHUB_BASE}/{repo}.git"
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"  # 자격증명 프롬프트 hang 방지
    env["GIT_ASKPASS"] = ""
    try:
        proc = subprocess.run(  # noqa: S603 - 고정 argv, url은 sanitize된 repo
            [git, "clone", "--depth", "1", url, str(dest)],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.info("git clone failed for %s: %s", repo, type(e).__name__)
        return None, None
    if proc.returncode != 0:
        logger.info("git clone exited %d for %s", proc.returncode, repo)
        return None, None
    try:
        _check_tree_limits(dest)
    except SkillActionError:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest, _git_head_sha(git, dest)


def _http_get(url: str, *, max_bytes: int) -> tuple[int, bytes] | None:
    """인증 없는 GET — 리다이렉트는 따라가지 않는다(codeload/api.github는
    직접 URL만 사용). (status, body) 또는 None."""
    req = urllib.request.Request(  # noqa: S310 — https 고정 호스트만 허용
        url,
        headers={
            "User-Agent": "agentcenter-skill-actions/0.1",
            "Accept": "application/vnd.github+json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:  # noqa: S310
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                return resp.status, b""
            return resp.status, data
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def _default_branch(repo: str) -> str | None:
    """api.github.com으로 기본 브랜치 조회 — 실패 시 'HEAD' 폴백."""
    got = _http_get(f"https://api.github.com/repos/{repo}", max_bytes=1024 * 1024)
    if got is None or got[0] != 200:
        return None
    try:
        meta = json.loads(got[1].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    branch = str(meta.get("default_branch") or "")
    return branch if re.match(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$", branch) else None


def _branch_commit_sha(repo: str, branch: str) -> str | None:
    """api.github.com 브랜치 엔드포인트에서 commit.sha 조회 — best-effort.

    tarball 경로는 .git이 없으므로 fetch 시점에 sha를 미리 확보해야
    commit_sha 검증이 가능하다. 브랜치명은 _default_branch의 문자셋
    검증을 통과한 값만 들어오지만 URL 경로에는 어차피 인용한다."""
    encoded = urllib.parse.quote(branch, safe="")
    got = _http_get(
        f"https://api.github.com/repos/{repo}/branches/{encoded}",
        max_bytes=256 * 1024,
    )
    if got is None or got[0] != 200:
        return None
    try:
        meta = json.loads(got[1].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    sha = str((meta.get("commit") or {}).get("sha") or "").strip().lower()
    return sha if re.fullmatch(r"[0-9a-f]{4,64}", sha) else None


def _fetch_via_tarball(repo: str, dest: Path) -> tuple[Path | None, str | None]:
    """codeload tar.gz 다운로드 → 안전 해제(filter='data').

    멤버 수·압축 해제 크기를 추출 전에 검사해 gzip bomb를 차단하고,
    추출 후 _check_tree_limits로 실측 상한을 한 번 더 확인한다.
    반환은 (스킬 루트 후보, 브랜치 commit sha) — sha는 추출 전에
    api.github.com에서 확보한다(.git이 없으므로 사후 조회 불가)."""
    branch = _default_branch(repo)
    if branch is None:
        return None, None
    sha = _branch_commit_sha(repo, branch)
    branch_enc = urllib.parse.quote(branch, safe="")
    url = f"https://codeload.github.com/{repo}/tar.gz/refs/heads/{branch_enc}"
    got = _http_get(url, max_bytes=_TARBALL_MAX_BYTES)
    if got is None or got[0] != 200 or not got[1]:
        return None, None
    try:
        with tarfile.open(fileobj=io.BytesIO(got[1]), mode="r:gz") as tf:
            # 멤버를 상한까지만 모은다 — 초과 시 추출 없이 실패.
            members: list[tarfile.TarInfo] = []
            total_size = 0
            for m in tf:
                members.append(m)
                total_size += m.size
                if len(members) > _TARBALL_MAX_MEMBERS or total_size > _TREE_MAX_BYTES:
                    raise SkillActionError("tarball exceeds member/size limits")
            # filter='data' — 심볼릭 링크/절대경로/.. 멤버를 거부하는
            # Python 3.12+ 안전 해제기.
            tf.extractall(dest, members=members, filter="data")
    except SkillActionError:
        raise
    except (tarfile.TarError, OSError) as e:
        logger.info("tarball extract failed for %s: %s", repo, type(e).__name__)
        return None, None
    # tarball은 repo-branch/ 단일 최상위 디렉터리로 풀린다.
    children = [p for p in dest.iterdir() if p.is_dir()]
    root = children[0] if len(children) == 1 else dest
    try:
        _check_tree_limits(root)
    except SkillActionError:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return root, sha


def fetch_repo_with_sha(repo: str, dest: Path) -> tuple[Path, str | None]:
    """레포를 dest 아래에 가져와다 — 반환은 (스킬 루트 후보, commit sha).

    git clone 우선, 실패 시 tarball 폴백. 어느 쪽도 없으면 SkillActionError.
    sha는 clone이면 HEAD rev-parse, tarball이면 fetch 시점의 브랜치
    commit.sha — 둘 다 best-effort라 None일 수 있다."""
    dest.mkdir(parents=True, exist_ok=True)
    root, sha = _fetch_via_git(repo, dest / "repo")
    if root is not None:
        return root, sha
    root, sha = _fetch_via_tarball(repo, dest)
    if root is not None:
        return root, sha
    raise SkillActionError("failed to fetch repo (git clone and tarball both failed)")


def fetch_repo(repo: str, dest: Path) -> Path:
    """fetch_repo_with_sha의 경로만 반환하는 호환 래퍼."""
    return fetch_repo_with_sha(repo, dest)[0]


def find_skill_root(repo_root: Path) -> Path:
    """SKILL.md를 포함하는 디렉터리 — 없으면 스킬 구조가 아니라고 실패.

    심볼릭 링크 디렉터리는 절대 따라가지 않는다 — 레포가 ``x -> /home/...``
    링크를 심어 로컬 파일이 스킬로 선택·복사되는 경로 이탈을 차단한다.
    SKILL.md 자체가 심볼릭 링크인 경우도 인정하지 않는다."""
    candidates: list[tuple[int, Path]] = []

    def _walk(d: Path, depth: int) -> None:
        if depth > 3:
            return
        try:
            children = list(d.iterdir())
        except OSError:
            return
        if any(c.name == "SKILL.md" and c.is_file() and not c.is_symlink() for c in children):
            candidates.append((depth, d))
            return  # 가장 얕은 SKILL.md만 — 하위 중복 탐색 불필요
        for c in children:
            if c.is_dir() and not c.is_symlink() and c.name not in (".git", "node_modules"):
                _walk(c, depth + 1)

    _walk(repo_root, 0)
    if not candidates:
        raise SkillActionError("repo does not contain SKILL.md — not a skill repo")
    candidates.sort(key=lambda t: t[0])
    skill_root = candidates[0][1]
    # 최종 방어선 — 선택된 루트의 실경로가 repo 루트 밖이면 거부한다.
    try:
        inside = skill_root.resolve().is_relative_to(repo_root.resolve())
    except OSError:
        inside = False
    if not inside:
        raise SkillActionError("skill root escapes repo root")
    return skill_root


def _copy_tree(
    src: Path,
    dst: Path,
    *,
    max_files: int | None = None,
    max_bytes: int | None = None,
) -> int:
    """디렉터리 복사 — 심볼릭 링크는 링크 자체를 복사하지 않고 건너뛴다
    (설치 대상에 외부 경로 링크가 심어지는 것을 방지).

    src 루트 자체가 심볼릭 링크면 거부하고, 파일 수·바이트가 상한을
    넘는 순간 중단한다(스테이징 디렉터리는 호출부 TemporaryDirectory가
    정리한다). 상한 기본값은 호출 시점의 모듈 상수를 읽는다."""
    if src.is_symlink():
        raise SkillActionError("skill root must not be a symlink")
    file_cap = _TREE_MAX_FILES if max_files is None else max_files
    byte_cap = _TREE_MAX_BYTES if max_bytes is None else max_bytes
    count = 0
    total = 0
    dst.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        rel_dir = Path(dirpath).relative_to(src)
        for name in filenames:
            item = Path(dirpath) / name
            rel = rel_dir / name
            if name == ".git":  # 서브모듈 gitfile도 제외(기존 동작 유지)
                continue
            if item.is_symlink() or not item.is_file():
                continue
            try:
                size = item.stat().st_size
            except OSError:
                continue
            if count + 1 > file_cap or total + size > byte_cap:
                raise SkillActionError("skill tree exceeds copy limits")
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            count += 1
            total += size
    return count


_SHA_RE = re.compile(r"[0-9a-f]{4,64}")


def _verify_commit_sha(action: dict[str, Any], resolved_sha: str | None) -> None:
    """액션의 commit_sha(단축 sha 허용)와 fetch 시점 sha의 prefix 일치 검증.

    scan↔install TOCTOU 방지 — 서버가 스캔한 커밋과 다른 코드가
    설치/재스캔되지 않게 한다. sha를 확인할 수 없으면 검증 불가로 실패."""
    expected = str(action.get("commit_sha") or "").strip().lower()
    if not expected:
        return
    if resolved_sha is None or not _SHA_RE.fullmatch(resolved_sha.lower()):
        raise SkillActionError("could not resolve commit sha for verification")
    resolved = resolved_sha.lower()
    if not (resolved.startswith(expected) or expected.startswith(resolved)):
        raise SkillActionError("commit sha mismatch")


def install_skill(action: dict[str, Any]) -> dict[str, Any]:
    """repo fetch → SKILL.md 검증 → skills_dir/<leaf>로 복사.

    스테이징은 skills_dir 안의 임시 디렉터리에서 하고 os.replace로
    원자 교체한다 — 같은 파일시스템이 보장되고, 실패 시 기존 설치를
    건드리지 않는다. 결과의 경로 필드는 skills_dir 기준 상대 경로만
    보고한다(로컬 절대 경로 비노출)."""
    repo = sanitize_repo_name(str(action.get("repo_full_name") or ""))
    skills_dir = resolve_skills_dir(action)
    skills_dir.mkdir(parents=True, exist_ok=True)
    target = _skills_target(skills_dir, repo)
    files = 0
    with tempfile.TemporaryDirectory(prefix=".skill-install-", dir=skills_dir) as td:
        tdp = Path(td)
        fetched, commit_sha = fetch_repo_with_sha(repo, tdp / "src")
        _verify_commit_sha(action, commit_sha)
        skill_root = find_skill_root(fetched)
        staging = tdp / "staged"
        files = _copy_tree(skill_root, staging)
        if files == 0:
            raise SkillActionError("skill repo contains no files")
        if target.exists() or target.is_symlink():
            if target.is_symlink() or target.is_file():
                target.unlink()
            else:
                shutil.rmtree(target)
        os.replace(staging, target)
    try:
        skill_root_rel = skill_root.relative_to(fetched).as_posix()
    except (ValueError, OSError):
        skill_root_rel = "."
    return {
        "repo": repo,
        "installed_to": target.name,  # skills_dir 기준 상대 경로
        "files": files,
        "skill_root": skill_root_rel,
        "commit_sha": commit_sha,
    }


def delete_skill(action: dict[str, Any]) -> dict[str, Any]:
    """Reuse recoverable local uninstall; never recursively delete installed content."""
    import uuid

    from connector import skill_backup as recovery
    from connector.skill_ops import SkillOpsEngine

    repo = sanitize_repo_name(str(action.get("repo_full_name") or ""))
    try:
        recovery.checked(default_skills_dir(), default_skills_dir())
    except (OSError, ValueError) as e:
        raise SkillActionError(str(e)) from e
    skills_dir = resolve_skills_dir(action)
    name = repo_leaf_name(repo)
    engine = SkillOpsEngine({"radar": skills_dir})
    # Stable server action IDs allow the existing receipt to survive result loss.
    op_id = str(action.get("id") or uuid.uuid4().hex)
    receipt = skills_dir / ".skill-op-receipts" / (
        hashlib.sha256(op_id.encode()).hexdigest() + ".json"
    )
    try:
        if engine._find_skill_dir("radar", name) is None and not receipt.exists():
            return {"repo": repo, "deleted": False, "path": name}
        status, result, error = engine.run_op({
            "id": op_id, "op": "uninstall", "payload": {"source_id": "radar", "name": name},
        })
        if status != "done":
            raise SkillActionError(error or "uninstall failed")
    except (OSError, ValueError) as e:
        raise SkillActionError(str(e)) from e
    return {"repo": repo, "deleted": True, "path": name, **(result or {})}


# ---------------------------------------------------------------------------
# scan — 정적 규칙 검사. 파일을 실행하지 않고 텍스트만 읽는다.
# ---------------------------------------------------------------------------

_SECRET_RULES: list[tuple[str, str, Any]] = [
    # (rule_id, severity, compiled regex) — 탐지 전용. 마스킹은 하지 않는다.
    ("secret-private-key", "high", _PEM_RE),
    ("secret-token", "high", _TOKEN_PREFIX_RE),
    ("secret-jwt", "high", _JWT_RE),
    ("secret-auth-header", "high", _AUTH_RE),
    ("secret-url-userinfo", "high", _URL_USERINFO_RE),
]

_DANGER_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "danger-download-exec",
        "high",
        re.compile(r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b", re.IGNORECASE),
    ),
    (
        "danger-eval",
        "high",
        re.compile(
            r"\beval\s+[`'\"]?\$\(",
        ),
    ),
    (
        "danger-base64-exec",
        "high",
        re.compile(
            r"base64\s+(?:-[dD]|--decode)\b[^\n|]*(?:\||;|&&)",
        ),
    ),
    (
        "danger-reverse-shell",
        "high",
        re.compile(
            r"(?:nc|ncat|netcat)\b[^\n]*-[a-zA-Z]*e\b|/dev/tcp/|bash\s+-i\b|mkfifo\b[^\n]*nc\b",
            re.IGNORECASE,
        ),
    ),
    (
        "danger-rm-rf-root",
        "high",
        re.compile(
            r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+/\s*(?:\s|$|\*)",
        ),
    ),
]

_EXFIL_RE = re.compile(
    r"(?:discord(?:app)?\.com/api/webhooks|api\.telegram\.org/bot|"
    r"pastebin\.com|webhook\.site|requestbin\.com|ngrok\.io|serveo\.net|"
    r"burpcollaborator\.net|oastify\.com|interact\.sh)",
    re.IGNORECASE,
)
_B64_BLOB_RE = re.compile(r"^[A-Za-z0-9+/]{200,}={0,2}$")
_PERMISSION_RE = re.compile(
    r"Bash\(\*\*?\)|Write\(\*\*?\)|Edit\(\*\*?\)|"
    r"(?:allowed_?[Tt]ools|permissions?)[^\n]{0,200}\*",
)
_TEXT_EXTS = {
    ".md",
    ".txt",
    ".py",
    ".sh",
    ".bash",
    ".zsh",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".env",
    ".rb",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".h",
    ".cpp",
    ".ps1",
    ".bat",
    ".cmd",
    ".sql",
    ".html",
    ".css",
    ".xml",
    ".svg",
    ".gitignore",
    ".dockerfile",
    ".mk",
    ".makefile",
    ".lua",
    ".pl",
    ".php",
}
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}


def _iter_scan_files(root: Path) -> list[Path]:
    """스캔 대상 텍스트 파일 — 크기·개수 상한, 바이너리/심볼릭링크 제외.

    os.walk 스트리밍으로 순회한다 — rglob+sorted는 상한 도달 전 전체
    트리를 메모리에 materialize하므로 대형 레포에서 메모리 고갈이
    가능했다. 반환 리스트 자체는 _SCAN_MAX_FILES로 bound된다."""
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # 건너뛸 디렉터리는 탐색 자체를 prune한다(심볼릭 링크 디렉터리는
        # followlinks=False로 이미 미추적).
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if len(out) >= _SCAN_MAX_FILES:
                return out
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            if p.suffix.lower() not in _TEXT_EXTS and p.name.lower() not in (
                "skill.md",
                "dockerfile",
                "makefile",
                ".env",
                ".gitignore",
            ):
                continue
            try:
                if p.stat().st_size > _FILE_MAX_BYTES:
                    continue
            except OSError:
                continue
            out.append(p)
    return out


def _line_hint(text: str, match_start: int) -> int:
    return text.count("\n", 0, match_start) + 1


def scan_text_files(root: Path) -> dict[str, Any]:
    """디렉터리 정적 스캔 → {findings, files_scanned, truncated}."""
    findings: list[dict[str, Any]] = []
    files = _iter_scan_files(root)
    truncated = False
    for path in files:
        if len(findings) >= _FINDINGS_MAX:
            truncated = True
            break
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue  # 바이너리
        # errors="replace"라 decode는 실패하지 않는다 — 바이트 손상 파일도
        # 스캔 대상에서 제외하지 않는다(비밀값은 깨진 인코딩에서도 잡힌다).
        text = raw.decode("utf-8", errors="replace")
        rel = str(path.relative_to(root))
        seen: set[tuple[str, str]] = set()
        # 비밀값 — 파일 전체 대상(PEM 멀티라인 대응) + 줄 단위 KV.
        for rule_id, severity, pattern in _SECRET_RULES:
            for m in pattern.finditer(text):
                key = (rule_id, rel)
                if key in seen:
                    break
                seen.add(key)
                findings.append(
                    {
                        "severity": severity,
                        "rule": rule_id,
                        "file": rel,
                        "line_hint": _line_hint(text, m.start()),
                    }
                )
                if len(findings) >= _FINDINGS_MAX:
                    truncated = True
                    break
            if len(findings) >= _FINDINGS_MAX:
                break
        if len(findings) >= _FINDINGS_MAX:
            break
        # 줄 단위 규칙 — 위험 셸/난독화/exfil/권한.
        for lineno, line in enumerate(text.splitlines(), 1):
            if len(findings) >= _FINDINGS_MAX:
                truncated = True
                break
            stripped = line.strip()
            if not stripped or len(stripped) > _FILE_MAX_BYTES:
                continue
            for rule_id, severity, pattern in _DANGER_RULES:
                if pattern.search(line):
                    findings.append(
                        {"severity": severity, "rule": rule_id, "file": rel, "line_hint": lineno}
                    )
                    break
            else:
                if _EXFIL_RE.search(line):
                    findings.append(
                        {
                            "severity": "medium",
                            "rule": "exfil-endpoint",
                            "file": rel,
                            "line_hint": lineno,
                        }
                    )
                elif _B64_BLOB_RE.match(stripped):
                    findings.append(
                        {
                            "severity": "medium",
                            "rule": "obfuscated-blob",
                            "file": rel,
                            "line_hint": lineno,
                        }
                    )
                elif rel.lower().endswith(("skill.md", ".md")) and _PERMISSION_RE.search(line):
                    findings.append(
                        {
                            "severity": "low",
                            "rule": "broad-permissions",
                            "file": rel,
                            "line_hint": lineno,
                        }
                    )
                elif _redact_secrets(line) != line:
                    # collector_common의 비밀값 마스킹 규칙과 동일 기준 —
                    # KEY=value 형태 자격증명이 마스킹 대상이면 finding.
                    findings.append(
                        {
                            "severity": "high",
                            "rule": "secret-assignment",
                            "file": rel,
                            "line_hint": lineno,
                        }
                    )
    return {
        "findings": findings[:_FINDINGS_MAX],
        "files_scanned": len(files),
        "truncated": truncated,
    }


def scan_skill(action: dict[str, Any]) -> dict[str, Any]:
    """설치본이 있으면 그것을, 없으면 임시 fetch본을 스캔한다(실행 없음).

    fetch 경로는 commit sha를 함께 확보해 결과 details에 기록하고,
    액션이 commit_sha를 요구하면 fetch 시점 sha와 prefix 일치 검증한다
    (scan↔install TOCTOU 방지)."""
    repo = sanitize_repo_name(str(action.get("repo_full_name") or ""))
    skills_dir = resolve_skills_dir(action)
    installed = _skills_target(skills_dir, repo)
    if installed.is_dir() and not installed.is_symlink():
        result = scan_text_files(installed)
        result["source"] = "installed"
        result["repo"] = repo
        result["commit_sha"] = None  # 설치본에는 .git이 없어 sha를 알 수 없다
        return result
    # 미설치 — 스테이징 fetch 후 스캔하고 즉시 폐기.
    with tempfile.TemporaryDirectory(prefix="skill-scan-") as td:
        fetched, commit_sha = fetch_repo_with_sha(repo, Path(td))
        _verify_commit_sha(action, commit_sha)
        skill_root = find_skill_root(fetched)
        result = scan_text_files(skill_root)
        result["source"] = "fetched"
        result["repo"] = repo
        result["commit_sha"] = commit_sha
        return result


# ---------------------------------------------------------------------------
# 액션 디스패치 + 폴링 루프
# ---------------------------------------------------------------------------

_EXECUTORS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "install": install_skill,
    "delete": delete_skill,
    "scan": scan_skill,
}


class SkillActionRunner:
    """서버 큐 폴링 → claim → 실행 → result 보고.

    http는 CollectorHTTP(또는 get_json/post_json을 제공하는 호환 객체).
    한 사이클에 최대 _MAX_PENDING_PER_CYCLE건만 처리한다 — 대량 큐가
    세션 스캔 루프를 굶기지 않게."""

    def __init__(
        self,
        http: Any,
        *,
        executors: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
    ) -> None:
        self._http = http
        self._executors = executors if executors is not None else _EXECUTORS
        # claim_token 미제공 경고는 러너당 1회만 — 구형 서버와의 폴링
        # 스팸을 막는다.
        self._warned_missing_claim_token = False
        # 마지막 poll_once가 관측한 pending 큐 깊이 — status reporter
        # (pc_collector)가 skill_actions 큐 요약을 보고할 때 사용한다.
        # 아직 폴링하지 않았거나 응답이 깨졌으면 None(미수집 — 0이 아님).
        self.last_pending: int | None = None

    def _post(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        post = getattr(self._http, "post_json", None)
        if post is not None:
            return post(path, payload)
        # 구형 http 호환 — _post_json((status, bytes)) 경로.
        raw_post = getattr(self._http, "_post_json", None)
        if raw_post is None:
            return 0, None
        status, raw = raw_post(path, payload)
        try:
            data = json.loads(raw.decode("utf-8") or "{}") if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = {}
        return status, data if isinstance(data, dict) else {}

    def _get(self, path: str) -> dict[str, Any] | None:
        get = getattr(self._http, "get_json", None)
        if get is not None:
            return get(path)
        return None

    def poll_once(self) -> int:
        """pending 조회 → 순차 실행·보고. 처리한 액션 수 반환."""
        pending = self._get("/api/v1/connectors/self/skill-actions")
        if not isinstance(pending, dict):
            self.last_pending = None
            return 0
        items = pending.get("items")
        if not isinstance(items, list):
            self.last_pending = None
            return 0
        # 서버가 보고한 큐 깊이 — 처리 상한(_MAX_PENDING_PER_CYCLE)과
        # 무관하게 실제 대기 건수를 그대로 기록한다.
        self.last_pending = len(items)
        done = 0
        for item in items[:_MAX_PENDING_PER_CYCLE]:
            if not isinstance(item, dict):
                continue
            action_id = str(item.get("id") or "")
            if not action_id:
                continue
            if self._run_one(item, action_id):
                done += 1
        return done

    def _run_one(self, item: dict[str, Any], action_id: str) -> bool:
        action = dict(item)
        # claim_token — pending 아이템 또는 claim 응답에 실려 오는
        # 일회성 토큰. result POST에 그대로 되돌려 서버가 claim과
        # 결과 보고의 결합을 검증한다. 구형 서버는 보내지 않을 수
        # 있으므로 없으면 생략하고 경고는 1회만 남긴다.
        claim_token = str(item.get("claim_token") or "").strip()
        # claim — CAS. 이미 다른 실행자가 잡았으면 건너뛴다.
        status, body = self._post(f"/api/v1/connectors/self/skill-actions/{action_id}/claim", {})
        if status != 200 or not isinstance(body, dict):
            return False
        token = str(body.get("claim_token") or "").strip()
        if token:
            claim_token = token
        kind = str(action.get("action") or "")
        logger.info(
            "skill action claimed id=%s action=%s repo=%s",
            action_id,
            kind,
            _clip(str(action.get("repo_full_name") or ""), 120),
        )
        executor = self._executors.get(kind)
        if executor is None:
            fin_status, result, error = "failed", {}, f"unsupported action: {kind}"
        else:
            try:
                result = executor(action)
                fin_status, error = "succeeded", ""
            except SkillActionError as e:
                fin_status, result, error = "failed", {}, str(e)
            except Exception as e:  # noqa: BLE001 — 어떤 실패도 보고
                logger.warning("skill action %s crashed: %s", kind, type(e).__name__)
                fin_status, result, error = "failed", {}, f"execution error: {type(e).__name__}"
        payload = {"status": fin_status, "result": result}
        if claim_token:
            payload["claim_token"] = claim_token
        elif not self._warned_missing_claim_token:
            self._warned_missing_claim_token = True
            logger.warning(
                "skill action claim_token missing — server may be running an "
                "old version; result will be posted without it (id=%s)",
                action_id,
            )
        if error:
            payload["error"] = _clip(error, 500)
        status, _body = self._post(
            f"/api/v1/connectors/self/skill-actions/{action_id}/result", payload
        )
        if status == 200:
            logger.info("skill action finished id=%s status=%s", action_id, fin_status)
            return True
        logger.warning("skill action result POST failed id=%s http=%s", action_id, status)
        return False
