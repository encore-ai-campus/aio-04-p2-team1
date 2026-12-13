"""skill-integrity-v2 — 로컬 스킬의 git 상류 증거 수집(읽기 전용).

스킬 디렉터리가 git clone 안에 있으면 (remote URL, HEAD commit, repo 내
subpath) 증거를 만든다. 서버는 이 증거로 상류 아카이브를 pinned commit에서
가져와 패키지 digest를 비교한다(docs/skill-integrity-v2.json — 캡·파일
목록·실패 의미는 그 문서가 유일한 기준이다).

절대 원칙:

- **아무것도 실행하지 않는다** — git 바이너리를 부르지 않고 config/HEAD/
  commondir/packed-refs 텍스트 파일만 읽는다. objects/·packs·hooks는
  절대 열지 않는다.
- 메타데이터 파일이 심볼릭 링크면 건너뛴다(fail-closed) — 상위 디렉터리의
  링크는 canonicalize로 이미 해소됐으므로 파일 자체의 링크만 해당한다.
- 자격증명 유입 차단 — userinfo가 포함된 remote URL은 userinfo를 벗겨
  보고하고, 벗기지 못하는 형태면 증거 전체를 버린다.
- 실패는 조용히 None — 증거 부재는 에러가 아니다(대부분의 스킬은 git
  clone이 아니다).
"""

from __future__ import annotations

import logging
import re
from configparser import ConfigParser
from pathlib import Path

logger = logging.getLogger("agentcenter.skill_git")

# docs/skill-integrity-v2.json evidence.collection의 캡 — Rust 컬렉터와 동일해야 한다.
_HEAD_MAX_BYTES = 1024
_GITFILE_MAX_BYTES = 4 * 1024
_COMMONDIR_MAX_BYTES = 1024
_CONFIG_MAX_BYTES = 1024 * 1024
_LOOSE_REF_MAX_BYTES = 1024
_PACKED_REFS_SCAN_CAP = 16 * 1024 * 1024
_WALK_UP_LIMIT = 64
_COMMIT_RE = re.compile(r"\A[0-9a-f]{40}([0-9a-f]{24})?\Z")  # sha1(40) 또는 sha256(64) hex
_REF_RE = re.compile(r"\Arefs/[A-Za-z0-9/_.\-]+\Z")


def _read_capped(path: Path, cap: int) -> str | None:
    """메타데이터 파일 읽기 — 심볼릭 링크면 None(fail-closed), cap 초과도 None."""
    try:
        if path.is_symlink():
            return None
        with path.open("rb") as fh:
            raw = fh.read(cap + 1)
    except OSError:
        return None
    if len(raw) > cap:
        return None
    return raw.decode("utf-8", errors="replace")


def _resolve_gitdir(dotgit: Path) -> Path | None:
    """`.git` 디렉터리 또는 gitfile(`gitdir: <path>`)에서 실제 gitdir를 찾는다."""
    if dotgit.is_dir() and not dotgit.is_symlink():
        return dotgit
    if not dotgit.is_file():
        return None
    text = _read_capped(dotgit, _GITFILE_MAX_BYTES)
    if not text:
        return None
    lines = text.splitlines()
    first = lines[0].strip() if lines else ""
    if not first.lower().startswith("gitdir:"):
        return None
    target = first[len("gitdir:"):].strip()
    if not target:
        return None
    gitdir = Path(target)
    if not gitdir.is_absolute():
        try:
            gitdir = (dotgit.parent / gitdir).resolve()
        except OSError:
            return None
    return gitdir if gitdir.is_dir() else None


def _common_gitdir(gitdir: Path) -> Path:
    """worktree의 `commondir` 파일이 있으면 공통 gitdir를 돌려준다.

    연결된 worktree는 config/packed-refs/refs가 공통 gitdir(보통 메인
    clone의 .git)에 있고 worktree gitdir에는 HEAD 등 worktree 전용 파일만
    있다. 없으면 gitdir 자신이 공통이다."""
    text = _read_capped(gitdir / "commondir", _COMMONDIR_MAX_BYTES)
    if not text:
        return gitdir
    lines = text.splitlines()
    target = lines[0].strip() if lines else ""
    if not target:
        return gitdir
    candidate = Path(target)
    if not candidate.is_absolute():
        try:
            candidate = (gitdir / candidate).resolve()
        except OSError:
            return gitdir
    # commondir의 내용은 어디를 가리키든 읽기 캡·파싱 검증이 그대로 적용되고
    # 사용자 권한 경계를 넘지 않는다 — 잘못된 대상은 증거 부재로 수렴한다.
    return candidate if candidate.is_dir() else gitdir


def _origin_url(common: Path) -> str | None:
    """`config`에서 remote origin의 url만 읽는다 — 관대 파싱, 실패 시 None."""
    text = _read_capped(common / "config", _CONFIG_MAX_BYTES)
    if text is None:
        return None
    # interpolation=None — URL의 `%`(percent-encoding)가 interpolation
    # 문법으로 오해돼 증거 전체가 드롭되는 것을 막는다. git config의
    # `%`는 interpolation이 아니라 데이터다(Rust 컬렉터와 동일 의미).
    parser = ConfigParser(interpolation=None, strict=False, allow_no_value=True)
    try:
        parser.read_string(text)
    except Exception:  # noqa: BLE001 — git config는 INI 상위집합, 깨진 설정은 증거 부재
        return None
    for section in parser.sections():
        if section.strip().lower() in ('remote "origin"', "remote 'origin'"):
            url = parser[section].get("url")
            if url and str(url).strip():
                return str(url).strip()
    return None


def _resolve_ref_loose(gitdir: Path, common: Path, ref: str) -> str | None:
    """loose ref 파일을 commondir → gitdir 순으로 찾는다."""
    for base in (common, gitdir):
        text = _read_capped(base / ref, _LOOSE_REF_MAX_BYTES)
        if not text:
            continue
        lines = text.splitlines()
        candidate = lines[0].strip() if lines else ""
        if _COMMIT_RE.match(candidate):
            return candidate
    return None


def _resolve_ref_packed(common: Path, ref: str) -> str | None:
    """packed-refs를 스트리밍으로 훑는다 — 16MB 스캔 상한, 객체는 절대 안 연다."""
    path = common / "packed-refs"
    try:
        if path.is_symlink():
            return None
        total = 0
        with path.open("rb") as fh:
            for raw in fh:
                total += len(raw)
                if total > _PACKED_REFS_SCAN_CAP:
                    return None
                line = raw.decode("utf-8", errors="replace").strip()
                if not line or line.startswith("#") or line.startswith("^"):
                    continue
                sha, _, name = line.partition(" ")
                if name.strip() == ref and _COMMIT_RE.match(sha.strip()):
                    return sha.strip()
    except OSError:
        return None
    return None


def _resolve_head(gitdir: Path, common: Path) -> str | None:
    """HEAD → 40/64hex commit. loose ref → packed-refs 순. unborn이면 None.

    HEAD 자체는 worktree gitdir에서 읽는다(worktree마다 다르다) — refs와
    packed-refs는 공통 gitdir에 있다."""
    head = _read_capped(gitdir / "HEAD", _HEAD_MAX_BYTES)
    if not head:
        return None
    lines = head.splitlines()
    line = lines[0].strip() if lines else ""
    if not line:
        return None
    if line.lower().startswith("ref:"):
        ref = line[len("ref:"):].strip()
        # 경로 이탈 차단 — refs/ 접두와 안전 문자만 허용해 loose ref 파일을 읽는다.
        if not _REF_RE.match(ref) or ".." in ref.split("/"):
            return None
        return _resolve_ref_loose(gitdir, common, ref) or _resolve_ref_packed(common, ref)
    if _COMMIT_RE.match(line):
        return line  # detached HEAD
    return None


def _strip_userinfo(url: str) -> str | None:
    """scheme://user[:pw]@host/... 형태에서 userinfo를 벗긴다.

    Rust 컬렉터(git_evidence.rs)와 byte-identical한 알고리즘 — 파서가
    아니라 바이트 수준 분할을 쓴다: authority의 마지막 `@`까지를 버리고
    나머지를 그대로 유지한다. scp-like(`git@host:owner/repo`)는 문법상
    비밀번호가 없으므로 그대로 둔다. 벗기지 못하는 형태면 None —
    자격증명이 섞인 채로 보고하는 것보다 증거를 버리는 쪽이 낫다."""
    scheme_end = url.find("://")
    if scheme_end < 0:
        return url  # scp-like — userinfo 개념이 없다
    rest = url[scheme_end + 3:]
    authority_end = rest.find("/")
    if authority_end < 0:
        authority_end = len(rest)
    authority = rest[:authority_end]
    at = authority.rfind("@")
    if at < 0:
        return url  # userinfo가 없으면 그대로 — 버리는 게 아니다
    host_port = authority[at + 1:]
    # 마지막 @로 자르므로 나머지에 userinfo는 남지 않는다(WHATWG와 같은
    # last-@ 의미 — 서버의 urlsplit 검증과도 일치). 비어 있으면 malformed.
    if not host_port:
        return None
    return url[:scheme_end] + "://" + host_port + rest[authority_end:]


def upstream_evidence(skill_dir: Path) -> dict[str, str] | None:
    """스킬 디렉터리의 git 상류 증거 — 계약 형태로 반환하거나 None.

    skill_dir가 심볼릭 링크면 실제 경로로 풀고, 거기서 위로 올라가며 가장
    가까운 `.git`을 찾는다(중첩 clone이면 가장 안쪽이 스킬의 repo다).
    반환 dict는 wire 형식 그대로다: evidence/remote_url/commit/subpath —
    subpath는 repo 루트가 스킬일 때 "."다."""
    try:
        resolved = skill_dir.resolve()
    except OSError:
        return None
    if not resolved.is_dir():
        return None
    worktree_root: Path | None = None
    current = resolved
    for _ in range(_WALK_UP_LIMIT):
        if (current / ".git").exists():
            worktree_root = current
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
    if worktree_root is None:
        return None
    gitdir = _resolve_gitdir(worktree_root / ".git")
    if gitdir is None:
        return None
    common = _common_gitdir(gitdir)
    remote = _origin_url(common)
    commit = _resolve_head(gitdir, common)
    if not remote or not commit:
        return None
    remote = _strip_userinfo(remote)
    if not remote:
        return None
    try:
        subpath = resolved.relative_to(worktree_root).as_posix()
    except ValueError:
        return None
    return {
        "evidence": "git-metadata-v1",
        "remote_url": remote,
        "commit": commit,
        "subpath": subpath,
    }
