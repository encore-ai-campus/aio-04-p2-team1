"""로컬 스킬 인벤토리 스캔 + sync — workmateboard skill_bridge 스캔부 포팅.

로컬 스킬 디렉터리(SKILL.md를 포함하는 디렉터리)를 스캔해
``POST /api/v1/connectors/self/skills/sync``로 인벤토리를 push한다.
서버는 머신×소스별 최신 인벤토리를 저장하고 목록에 없는 stale 행을
정리한다.

jobMate 원본과의 차이:

- 스캔 디렉터리 env는 ``AGENTCENTER_SKILL_DIRS``(기본값 동일:
  ~/.agents/skills, ~/.claude/skills, ~/.codex/skills,
  ~/.config/devin/skills, <cwd>/.devin/skills).
- sync 경로는 커넥터 인증 계약 ``/api/v1/connectors/self/skills/sync``.
- ``skill_md`` 원문은 payload에서 제외한다 — 서버는 본문을 저장하지
  않고 description/frontmatter만 보관하므로 전송 자체를 생략한다
  (200KB×수백 스킬 = 요청 크기 비대 방지).

외부 의존성: stdlib만 사용한다(yaml 파서 없이 frontmatter는 관대 파싱).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from connector.skill_git import upstream_evidence
from connector.skill_inspection import inspect_skill_dir, inspection_enabled

logger = logging.getLogger("agentcenter.skill_inventory")

SKILL_MD_MAX_BYTES = 200 * 1024
SKILL_DIRS_ENV = "AGENTCENTER_SKILL_DIRS"
# 변경 감지용 스캔 해시 — 매 주기 sync POST를 막는 스로틀.
_HASH_FIELDS = (
    "name",
    "enabled",
    "mtime",
    "size_bytes",
    "file_count",
    "has_skill_md",
    "package_sha256",
    # skill-integrity-v2 — 증거(특히 pinned commit)가 바뀌면 재검증이 필요하므로
    # 변경 감지 해시에 포함한다.
    "upstream",
)

# skill-package-content-v1 — must stay byte-compatible with
# agentcenter.services.skill_package.inventory_digest (server-side exact matching).
PACKAGE_POLICY = "skill-package-content-v1"
PACKAGE_MAX_FILES = 2000
PACKAGE_MAX_BYTES = 64 * 1024 * 1024
PACKAGE_MAX_FILE_BYTES = 200 * 1024 * 1024
# (abs path, size, mtime_ns) -> sha256; avoids re-reading unchanged files every scan.
_FILE_DIGEST_CACHE: dict[tuple[str, int, int], str] = {}

_FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*\r?\n?", re.DOTALL)
_FM_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$")


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


def _default_skill_dirs() -> dict[str, Path]:
    """AGENTCENTER_SKILL_DIRS 미설정 시의 기본 스캔 대상.

    존재하지 않는 디렉터리도 목록에 포함한다 — sync에 reachable=false로
    실려 UI가 '연결 안 됨' 상태를 표시할 수 있게 하기 위함."""
    home = Path.home()
    cwd = Path.cwd()
    return {
        "agents": home / ".agents" / "skills",
        "claude": home / ".claude" / "skills",
        "codex": home / ".codex" / "skills",
        "devin": home / ".config" / "devin" / "skills",
        "project": cwd / ".devin" / "skills",
    }


def parse_skill_dirs_env(env: str | None = None) -> dict[str, Path]:
    """AGENTCENTER_SKILL_DIRS(os.pathsep 구분, `id=/path` 또는 bare `/path`) 파싱."""
    raw = env if env is not None else os.environ.get(SKILL_DIRS_ENV, "")
    if not raw.strip():
        return _default_skill_dirs()
    out: dict[str, Path] = {}
    for entry in raw.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        if "=" in entry:
            sid, _, path = entry.partition("=")
            sid = sid.strip() or Path(path.strip()).name
        else:
            path, sid = entry, ""
        p = Path(path.strip()).expanduser()
        out[sid or p.name or "skills"] = p
    return out


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str | None]:
    """SKILL.md 선두 YAML-ish frontmatter를 관대하게 파싱한다.

    yaml 의존 없이 `key: value` 단순 라인과 `[a, b]`/`- item` 리스트만
    처리한다. 파싱 실패는 스킬을 죽이지 않고 parse_error 문자열로 반환."""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, None
    fm: dict[str, Any] = {}
    current_key: str | None = None
    try:
        lines = m.group(1).splitlines()
        idx = 0
        while idx < len(lines):
            raw = lines[idx]
            idx += 1
            line = raw.rstrip()
            if not line.strip() or line.strip().startswith("#"):
                continue
            stripped = line.strip()
            if stripped.startswith("- ") and current_key:
                item = stripped[2:].strip().strip('"').strip("'")
                cur = fm.get(current_key)
                if isinstance(cur, list):
                    cur.append(item)
                continue
            km = _FM_LINE_RE.match(line)
            if not km:
                # 들여쓰기된 continuation 라인은 무시(관대 파싱)
                continue
            key, val = km.group(1).strip(), km.group(2).strip()
            if val[:1] in (">", "|") and val.lstrip(">|+-").strip() == "":
                # YAML block scalar (`description: >` / `|`) — 들여쓰기된 후속 줄을 모은다.
                # `>`는 줄을 공백으로 접고 `|`는 줄바꿈을 유지한다.
                block: list[str] = []
                while idx < len(lines) and (
                    not lines[idx].strip() or lines[idx][:1] in (" ", "\t")
                ):
                    if lines[idx].strip():
                        block.append(lines[idx].strip())
                    idx += 1
                fm[key] = ("\n" if val[0] == "|" else " ").join(block)
                current_key = None
            elif val.startswith("[") and val.endswith("]"):
                inner = val[1:-1].strip()
                fm[key] = (
                    [x.strip().strip('"').strip("'") for x in inner.split(",") if x.strip()]
                    if inner
                    else []
                )
                current_key = None
            elif val == "":
                fm[key] = []
                current_key = key
            else:
                fm[key] = val.strip('"').strip("'")
                current_key = None
        return fm, None
    except Exception as e:  # 관대 파싱 — 실패해도 스킬 자체는 유지
        return fm, f"frontmatter parse: {type(e).__name__}"


def _fm_str(fm: dict[str, Any], *keys: str) -> str:
    for k in keys:
        v = fm.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _fm_list(fm: dict[str, Any], *keys: str) -> list[str]:
    for k in keys:
        v = fm.get(k)
        if isinstance(v, list):
            return [str(x) for x in v]
        if isinstance(v, str) and v.strip():
            return [v.strip()]
    return []


def _iter_files(root: Path) -> list[Path]:
    """스킬 디렉터리 재귀 파일 목록 — 심볼릭 링크/권한 오류는 건너뛴다."""
    out: list[Path] = []
    try:
        for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
            for fn in filenames:
                out.append(Path(dirpath) / fn)
    except OSError:
        pass
    return out


def _skill_dir_stat(root: Path) -> tuple[int, int, float]:
    """(file_count, size_bytes, max mtime) — 읽기 실패 파일은 건너뛴다."""
    count = 0
    size = 0
    mtime = 0.0
    for f in _iter_files(root):
        try:
            st = f.stat()
        except OSError:
            continue
        count += 1
        size += st.st_size
        if st.st_mtime > mtime:
            mtime = st.st_mtime
    return count, size, mtime


def _read_skill_md(skill_dir: Path) -> tuple[str | None, str | None, str | None]:
    """SKILL.md 읽기 — (본문, parse_error, mtime_iso). 없으면 (None,None,None).

    본문은 200KB로 자른다. 바이너리/디코딩 실패는 parse_error로 보고한다.
    반환 본문은 frontmatter 파싱용 내부 용도일 뿐 sync payload에 싣지 않는다."""
    p = skill_dir / "SKILL.md"
    if not p.is_file():
        return None, None, None
    try:
        st = p.stat()
        mtime_iso = datetime.fromtimestamp(st.st_mtime, UTC).isoformat()
        raw = p.read_bytes()[: SKILL_MD_MAX_BYTES + 1]
    except OSError as e:
        return None, f"read failed: {type(e).__name__}", None
    truncated = len(raw) > SKILL_MD_MAX_BYTES
    raw = raw[:SKILL_MD_MAX_BYTES]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "SKILL.md is not utf-8 text", mtime_iso
    fm, perr = _parse_frontmatter(text)
    errors = [e for e in (perr, "SKILL.md truncated at 200KB" if truncated else None) if e]
    return text, "; ".join(errors) if errors else None, mtime_iso


def _file_sha256(path: Path, st: os.stat_result) -> str:
    key = (str(path), st.st_size, st.st_mtime_ns)
    cached = _FILE_DIGEST_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    after = path.stat()
    if (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
        raise ValueError("file changed while hashing")
    if len(_FILE_DIGEST_CACHE) > 20000:
        _FILE_DIGEST_CACHE.clear()
    _FILE_DIGEST_CACHE[key] = digest.hexdigest()
    return _FILE_DIGEST_CACHE[key]


def package_digest(skill_dir: Path) -> str | None:
    """Exact package identity of a local Skill directory, or None when unavailable.

    Hashes file bytes only (never executes or parses them). Returns None for links,
    special files, unsafe/ambiguous paths, a missing root SKILL.md or size limits, so the
    server never matches an Asset on partial or uncertain content."""
    inventory: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0
    try:
        for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
            base = Path(dirpath)
            # skill-integrity-v2 — `.git` 디렉터리는 패키지 내용이 아니다.
            # git은 `.git`을 tree에 넣지 못하므로 상류 아카이브에 절대 없고,
            # 객체 저장소(종종 하드링크)를 해시하면 digest가 무의미해진다.
            # 서버 skill_package.package_snapshot 및 Rust 컬렉터와 byte parity.
            dirnames[:] = [d for d in dirnames if d != ".git"]
            for d in dirnames:
                if (base / d).is_symlink():
                    return None
            for fn in filenames:
                if fn == ".git":
                    continue  # worktree gitfile — 아카이브에 없는 git 메타데이터
                path = base / fn
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode) or getattr(st, "st_nlink", 1) > 1:
                    return None
                rel = path.relative_to(skill_dir).as_posix()
                parts = rel.split("/")
                if (
                    unicodedata.normalize("NFC", rel) != rel
                    or any(
                        not p
                        or p in (".", "..")
                        or ":" in p
                        or p.endswith((".", " "))
                        or any(ord(c) < 32 for c in p)
                        for p in parts
                    )
                    or len(parts) > 32
                ):
                    return None
                key = rel.casefold()
                if key in seen:
                    return None
                seen.add(key)
                total += st.st_size
                if (
                    len(inventory) >= PACKAGE_MAX_FILES
                    or st.st_size > PACKAGE_MAX_FILE_BYTES
                    or total > PACKAGE_MAX_BYTES
                ):
                    return None
                inventory.append(
                    {"path": rel, "size": st.st_size, "sha256": _file_sha256(path, st)}
                )
    except (OSError, ValueError):
        return None
    if not any(item["path"] == "SKILL.md" for item in inventory):
        return None
    if any(
        "/".join(key.split("/")[:i]) in seen for key in seen for i in range(1, key.count("/") + 1)
    ):
        return None
    inventory.sort(key=lambda item: item["path"].encode("utf-8"))
    digest = hashlib.sha256(PACKAGE_POLICY.encode() + b"\x00")
    for item in inventory:
        name = item["path"].encode("utf-8")
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(item["size"].to_bytes(8, "big"))
        digest.update(bytes.fromhex(item["sha256"]))
    return digest.hexdigest()


def scan_skill_dir(skill_dir: Path, *, enabled: bool, relpath: str) -> dict[str, Any]:
    """스킬 디렉터리 1개 → sync payload 행(skill_md 원문 제외)."""
    name = skill_dir.name
    md_text, parse_error, md_mtime = _read_skill_md(skill_dir)
    fm: dict[str, Any] = {}
    if md_text:
        fm, _ = _parse_frontmatter(md_text)
    file_count, size_bytes, max_mtime = _skill_dir_stat(skill_dir)
    if md_mtime:
        try:
            md_ts = datetime.fromisoformat(md_mtime).timestamp()
            max_mtime = max(max_mtime, md_ts)
        except ValueError:
            pass
    digest = package_digest(skill_dir) or ""
    row: dict[str, Any] = {
        "name": name,
        "relpath": relpath,
        "enabled": enabled,
        "description": _fm_str(fm, "description", "summary", "desc"),
        "version": _fm_str(fm, "version"),
        # SPDX 식별자 등 단일 라인 값 — 64자 상한, 없으면 빈 문자열.
        "license": _fm_str(fm, "license")[:64],
        "allowed_tools": _fm_list(fm, "allowed-tools", "allowed_tools", "tools"),
        "frontmatter": fm,
        "file_count": file_count,
        "size_bytes": size_bytes,
        "mtime": (datetime.fromtimestamp(max_mtime, UTC).isoformat() if max_mtime > 0 else None),
        "has_skill_md": md_text is not None or (skill_dir / "SKILL.md").is_file(),
        "parse_error": parse_error,
        # "" = identity unavailable; the server never infers a match from names.
        "package_sha256": digest,
    }
    # skill-integrity-v2 — git clone 안의 스킬이면 상류 증거를 싣는다.
    # 증거 부재(git 밖, unborn branch, origin 없음 등)는 키 자체를 생략 —
    # 서버는 missing/None을 "unknown"으로 취급하며 에러가 아니다.
    try:
        evidence = upstream_evidence(skill_dir)
    except Exception:  # noqa: BLE001 — 증거 수집 실패가 스캔을 죽이면 안 된다
        logger.debug("upstream evidence failed %s", skill_dir, exc_info=True)
        evidence = None
    if evidence:
        row["upstream"] = evidence
    if inspection_enabled():
        # Static, read-only inspection metadata (skill-inspection-v1); cached per digest.
        row["inspection"] = inspect_skill_dir(skill_dir, digest, digest_fn=package_digest)
    return row


def scan_source(root: Path) -> tuple[bool, list[dict[str, Any]]]:
    """소스 디렉터리 1개 스캔 — (reachable, skills).

    최상위 자식 디렉터리 = enabled 스킬, `<root>/.disabled/<name>` = disabled.
    .disabled 자체와 .trash·기타 dot 디렉터리는 스캔하지 않는다."""
    if not root.is_dir():
        return False, []
    skills: list[dict[str, Any]] = []
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as e:
        logger.warning("skill source scan failed %s: %s", root, e)
        return False, []
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            skills.append(scan_skill_dir(child, enabled=True, relpath=child.name))
        except Exception as e:
            logger.warning("skill scan failed %s: %s", child, e)
    disabled_root = root / ".disabled"
    if disabled_root.is_dir():
        try:
            for child in sorted(disabled_root.iterdir(), key=lambda p: p.name):
                if not child.is_dir():
                    continue
                try:
                    skills.append(
                        scan_skill_dir(child, enabled=False, relpath=f".disabled/{child.name}")
                    )
                except Exception as e:
                    logger.warning("skill scan failed %s: %s", child, e)
        except OSError as e:
            logger.warning("disabled skills scan failed %s: %s", disabled_root, e)
    return True, skills


# Server sync body limit is 1 MiB; inspection findings are trimmed first to stay below it.
SYNC_BODY_BUDGET = 900_000
_FINDINGS_TRIM_STEPS = (10, 0)


def _body_size(payload: dict[str, Any]) -> int:
    # ensure_ascii=True (json.dumps default) over-estimates non-ASCII text, so it is conservative.
    return len(json.dumps(payload).encode("utf-8"))


def fit_sync_budget(payload: dict[str, Any], budget: int = SYNC_BODY_BUDGET) -> dict[str, Any]:
    """Trim per-Skill inspection findings lists until the sync body fits the budget.

    finding_count and risk keep the full totals and findings_truncated is set, so a trimmed
    list is never read as "fewer findings". Other inventory fields are not touched."""
    if _body_size(payload) <= budget:
        return payload
    for cap in _FINDINGS_TRIM_STEPS:
        for src in payload.get("sources", []):
            for skill in src.get("skills", []):
                security = (skill.get("inspection") or {}).get("security") or {}
                findings = security.get("findings")
                if isinstance(findings, list) and len(findings) > cap:
                    security["findings"] = findings[:cap]
                    security["findings_truncated"] = True
        if _body_size(payload) <= budget:
            break
    return payload


def _sync_hash(payload: dict[str, Any]) -> str:
    """스캔 결과의 저비용 지문 — 변경 없으면 sync POST를 건너뛴다."""
    slim = []
    for src in payload.get("sources", []):
        slim.append(
            {
                "id": src.get("id"),
                "path": src.get("path"),
                "reachable": src.get("reachable"),
                "skills": [
                    {k: s.get(k) for k in _HASH_FIELDS}
                    | {"description": s.get("description"), "inspection": s.get("inspection")}
                    for s in src.get("skills", [])
                ],
            }
        )
    return hashlib.sha256(json.dumps(slim, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class SkillInventorySync:
    """스캔 → sync push. 변경 감지 해시가 같으면 POST를 건너뛴다.

    http는 CollectorHTTP(또는 get_json/post_json을 제공하는 호환 객체).
    post_json은 ``(status, body)`` 튜플을 반환한다."""

    def __init__(
        self,
        http: Any,
        *,
        dirs: dict[str, Path] | None = None,
    ) -> None:
        self._http = http
        self._dirs = dirs if dirs is not None else parse_skill_dirs_env()
        self._last_hash = ""

    def scan(self) -> dict[str, Any]:
        """모든 소스 스캔 → sync payload."""
        sources = []
        for sid, root in self._dirs.items():
            reachable, skills = scan_source(root)
            sources.append(
                {
                    "id": sid,
                    "path": str(root),
                    "reachable": reachable,
                    "skills": skills,
                }
            )
        return fit_sync_budget({"synced_at": _iso_now(), "sources": sources})

    def _post(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        post = getattr(self._http, "post_json", None)
        if post is not None:
            return post(path, payload)
        return 0, None

    def sync_once(self, *, force: bool = False) -> dict[str, Any]:
        """변경 감지 해시가 달라졌을 때만 POST /skills/sync.

        반환: {"synced": bool, "skills": int, "status": int}."""
        payload = self.scan()
        digest = _sync_hash(payload)
        if digest == self._last_hash and not force:
            return {"synced": False, "skills": 0, "status": 0}
        status, data = self._post("/api/v1/connectors/self/skills/sync", payload)
        if status != 200 or not isinstance(data, dict):
            return {"synced": False, "skills": 0, "status": status}
        self._last_hash = digest
        n = sum(len(s.get("skills", [])) for s in payload["sources"])
        return {"synced": True, "skills": int(data.get("skills", n)), "status": status,
                "sources_reachable": {s["id"]: s["reachable"] for s in payload["sources"]}}
