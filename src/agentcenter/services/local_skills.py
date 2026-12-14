"""로컬 스킬 인벤토리 sync 검증·정규화 + op payload 사전검증 — spec 010.

contracts/local-skills.md가 유일한 스키마 기준이다:

- sync body: ``{sources:[{id,path,reachable,skills:[{name,relpath,enabled,
  description,version,allowed_tools,frontmatter,file_count,size_bytes,
  mtime,has_skill_md,parse_error}]}]}`` — 본문 ≤1MB는 라우터가 강제하고,
  여기서는 sources ≤16, skills/source ≤2000 상한과 필드 화이트리스트를
  적용한다. ``skill_md`` 원문 등 화이트리스트 밖 키는 버린다(200KB×수백
  스킬의 원문을 DB에 저장하지 않는다 — plan.md 데이터 모델).
- op 종류: set_enabled/read_file/write_file/install_git/upload/uninstall.
  서버는 op payload를 생성 시점에 사전검증한다 — 수집기(connector/
  skill_ops.py)가 ``_safe_join``/``_child_dir``/``_valid_skill_name``으로
  재검증하지만, 경로 탈출·URL 스머글링 payload가 큐에 들어가지 않게
  여기서도 같은 규칙으로 걸러낸다.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import urlparse

from .skill_inspection import normalize_inspection
from .skill_upstream import normalize_upstream_evidence

# contracts/local-skills.md 상한.
SYNC_MAX_SOURCES = 16
SYNC_MAX_SKILLS_PER_SOURCE = 2000

_NAME_MAX = 128
_DESCRIPTION_MAX = 2000
_VERSION_MAX = 64
_LICENSE_MAX = 64
_PARSE_ERROR_MAX = 2000
_SOURCE_ID_MAX = 100
_PATH_MAX = 512
_MTIME_MAX = 64
_ALLOWED_TOOLS_MAX = 64
_FRONTMATTER_MAX_BYTES = 8192
# op payload 상한 — jobMate skills.py와 동일 값.
_CONTENT_MAX_BYTES = 512 * 1024
_UPLOAD_MAX_FILES = 200
_UPLOAD_MAX_BYTES = 512 * 1024
_GIT_REF_MAX = 200

_SKILL_OPS = frozenset(
    {
        "set_enabled",
        "read_file",
        "write_file",
        "install_git",
        "upload",
        "uninstall",
        "backup",
        "restore",
        "list_backups",
        "recovery_status",
        "reconcile",
    }
)
# 읽기 계열 op 분류. 생성 권한은 라우터 기준 operator+ (2026-12-10 결정: viewer는
# 복구 상태·백업 목록을 조회하지 않는다). 이 집합은 권한 완화에 쓰지 않는다.
READ_OPS = frozenset({"read_file", "list_backups", "recovery_status"})
WRITE_OPS = _SKILL_OPS - READ_OPS

# 스킬 디렉터리명 — 단일 경로 세그먼트만 허용(name 경로 탈출 차단).
# jobMate _SKILL_NAME_RE와 동일 규칙.
_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")
# git ref 허용 문자 — 공백/제어문자/선행 대시(옵션 주입) 차단.
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


class SkillValidationError(ValueError):
    """sync/op payload 검증 실패 — 라우터가 422로 매핑한다."""


def valid_skill_name(name: str) -> bool:
    """스킬명 검증 — 경로 구분자/.. /빈 문자열/점 시작 이름 거부."""
    return bool(_SKILL_NAME_RE.fullmatch(name)) and not name.startswith(".")


def safe_relpath(path: Any) -> str | None:
    """스킬 내부 상대경로 검증 — 절대경로/../제어문자/빈 경로 거부.

    통과 시 정규화된 posix 경로를 반환한다. 백슬래시는 '/'로 통일해
    Windows식 '..\\' 우회를 차단한다(jobMate _safe_relpath 이식)."""
    if not isinstance(path, str):
        return None
    p = path.strip().replace("\\", "/")
    if not p or p.startswith("/") or "\x00" in p:
        return None
    parts = [seg for seg in p.split("/") if seg not in ("", ".")]
    if not parts or any(seg == ".." for seg in parts):
        return None
    if any(len(seg) > 255 or any(ord(ch) < 32 for ch in seg) for seg in parts):
        return None
    return "/".join(parts)


def _git_allowed_hosts() -> set[str]:
    """clone 허용 호스트 — 기본 github.com, AGENTCENTER_SKILL_GIT_HOSTS로 확장."""
    raw = os.environ.get("AGENTCENTER_SKILL_GIT_HOSTS", "")
    hosts = {"github.com"}
    for h in raw.split(","):
        h = h.strip().lower()
        if h and re.fullmatch(r"[a-z0-9.-]+", h):
            hosts.add(h)
    return hosts


def valid_git_url(url: str) -> bool:
    """clone 대상 URL — https + userinfo 금지 + 허용 호스트/기본 포트만.

    SSRF 방지: allowlist 밖 호스트(내부망·메타데이터 IP 포함)를 거부한다.
    수집기 측도 같은 정책을 재검증한다."""
    try:
        p = urlparse(url.strip())
    except ValueError:
        return False
    if p.scheme != "https" or not p.netloc:
        return False
    if p.username or p.password:
        return False
    host = (p.hostname or "").strip().lower()
    if not host or host not in _git_allowed_hosts():
        return False
    try:
        if p.port not in (None, 443):
            return False
    except ValueError:
        return False
    return True


def normalize_repo(repo: str) -> str | None:
    """'owner/name' shorthand → https clone URL. 아니면 None."""
    r = repo.strip().strip("/")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", r):
        return f"https://github.com/{r}.git"
    return None


# ---- sync 정규화 ----


def _clean_str(value: Any, *, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_len]


def _clean_int(value: Any) -> int:
    """음이 아닌 int만 — bool·비숫자·음수는 0.

    float은 받지 않는다 — json.loads는 NaN/Infinity를 파싱하는데
    int(nan)/int(inf)는 ValueError/OverflowError로 500을 유발한다."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _clean_bool(value: Any, *, default: bool = True) -> bool:
    return value if isinstance(value, bool) else default


def _clean_allowed_tools(value: Any) -> list[str]:
    """allowed_tools — 문자열 목록만, 항목당 128자·최대 64개."""
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value[:_ALLOWED_TOOLS_MAX]:
        if isinstance(item, str) and item.strip():
            out.append(item.strip()[:128])
    return out


def _clean_frontmatter(value: Any) -> dict[str, Any]:
    """frontmatter — dict만, 직렬화 8KB 초과 시 빈 객체로 대체."""
    if not isinstance(value, dict):
        return {}
    try:
        if len(json.dumps(value, ensure_ascii=False)) > _FRONTMATTER_MAX_BYTES:
            return {}
    except (TypeError, ValueError):
        return {}
    return value


def normalize_skill_row(raw: Any) -> dict[str, Any] | None:
    """sync payload의 스킬 1행 정규화 — name이 없으면 None(버림).

    반환 dict는 store.replace_source_skills가 받는 화이트리스트 필드만
    포함한다. ``skill_md`` 등 계약 외 키는 여기서 버려진다(미저장)."""
    if not isinstance(raw, dict):
        return None
    name = _clean_str(raw.get("name"), max_len=_NAME_MAX)
    if not name:
        return None
    # relpath는 선택 메타데이터 — 안전 규칙을 통과 못하면 빈 문자열로
    # 둔다(스킬 자체는 name으로 식별되므로 행을 버리지 않는다).
    relpath = safe_relpath(raw.get("relpath")) or ""
    if len(relpath) > _PATH_MAX:
        relpath = ""
    package_sha256 = _clean_package_sha256(raw.get("package_sha256"))
    enabled = _clean_bool(raw.get("enabled"))
    # 비활성 스킬의 유일한 진실은 파일시스템 위치다 — relpath가 .disabled/
    # 아래면 커넥터의 enabled 보고(구버전·경합으로 어긋날 수 있다)와 무관하게
    # 비활성으로 강제한다(.disabled/apk-redteam-pipeline인데 enabled=1로
    # 저장된 운영 결함).
    if relpath.split("/", 1)[0] == ".disabled":
        enabled = False
    return {
        "name": name,
        "relpath": relpath,
        "enabled": enabled,
        "description": _clean_str(raw.get("description"), max_len=_DESCRIPTION_MAX),
        "version": _clean_str(raw.get("version"), max_len=_VERSION_MAX),
        "allowed_tools": _clean_allowed_tools(raw.get("allowed_tools")),
        # frontmatter license — 스킬이 선언한 라이센스(카탈로그 매치보다 우선 표시).
        "license": _clean_str(raw.get("license"), max_len=_LICENSE_MAX),
        "frontmatter": _clean_frontmatter(raw.get("frontmatter")),
        "file_count": _clean_int(raw.get("file_count")),
        "size_bytes": _clean_int(raw.get("size_bytes")),
        "mtime": _clean_str(raw.get("mtime"), max_len=_MTIME_MAX) or None,
        "has_skill_md": _clean_bool(raw.get("has_skill_md"), default=False),
        "parse_error": _clean_str(raw.get("parse_error"), max_len=_PARSE_ERROR_MAX),
        # Connector-computed skill-package-content-v1 digest; anything else is "unavailable".
        "package_sha256": package_sha256,
        # skill-inspection-v1: None = not reported; malformed => unavailable/invalid_report.
        "inspection": normalize_inspection(raw.get("inspection"), package_sha256),
        # skill-integrity-v2: git metadata evidence, normalized or None (dropped).
        "upstream": normalize_upstream_evidence(raw.get("upstream")),
    }


def _clean_package_sha256(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else ""


def normalize_sync_payload(payload: Any) -> dict[str, Any]:
    """POST /connectors/self/skills/sync 본문 정규화.

    반환: {"sources":[{source_id,path,reachable,skills:[rows]}]}.
    상한 위반(sources>16, skills/source>2000)·형식 오류는
    SkillValidationError — 필드 단위 깨짐은 클램프/기본값으로 수렴한다."""
    if not isinstance(payload, dict):
        raise SkillValidationError("request body must be a JSON object")
    sources_raw = payload.get("sources")
    if not isinstance(sources_raw, list):
        raise SkillValidationError("sources must be a list")
    if len(sources_raw) > SYNC_MAX_SOURCES:
        raise SkillValidationError(f"too many sources (max {SYNC_MAX_SOURCES})")
    sources: list[dict[str, Any]] = []
    for src in sources_raw:
        if not isinstance(src, dict):
            continue
        source_id = _clean_str(src.get("id"), max_len=_SOURCE_ID_MAX)
        if not source_id:
            continue
        skills_raw = src.get("skills")
        if skills_raw is None:
            skills_raw = []
        if not isinstance(skills_raw, list):
            raise SkillValidationError("skills must be a list")
        if len(skills_raw) > SYNC_MAX_SKILLS_PER_SOURCE:
            raise SkillValidationError(
                f"too many skills in source (max {SYNC_MAX_SKILLS_PER_SOURCE})"
            )
        skills = [row for row in (normalize_skill_row(s) for s in skills_raw) if row]
        sources.append(
            {
                "source_id": source_id,
                "path": _clean_str(src.get("path"), max_len=_PATH_MAX),
                "reachable": _clean_bool(src.get("reachable", True)),
                "skills": skills,
            }
        )
    return {"sources": sources}


# ---- op payload 사전검증 ----


def _req(payload: dict[str, Any], key: str) -> Any:
    v = payload.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        raise SkillValidationError(f"{key} is required")
    return v


def _skill_ref(payload: dict[str, Any]) -> dict[str, Any]:
    """source_id+name 공통 필드 — name은 단일 세그먼트만 허용."""
    source_id = _clean_str(_req(payload, "source_id"), max_len=_SOURCE_ID_MAX)
    name = _clean_str(_req(payload, "name"), max_len=_NAME_MAX)
    if not valid_skill_name(name):
        raise SkillValidationError("invalid skill name")
    return {"source_id": source_id, "name": name}


def _validate_set_enabled(payload: dict[str, Any]) -> dict[str, Any]:
    out = _skill_ref(payload)
    if type(payload.get("enabled")) is not bool:
        raise SkillValidationError("enabled must be a boolean")
    out["enabled"] = payload["enabled"]
    return out


def _validate_read_file(payload: dict[str, Any]) -> dict[str, Any]:
    out = _skill_ref(payload)
    rel = safe_relpath(payload.get("path"))
    if rel is None:
        raise SkillValidationError("invalid path")
    out["path"] = rel[:_PATH_MAX]
    return out


def _validate_write_file(payload: dict[str, Any]) -> dict[str, Any]:
    out = _validate_read_file(payload)
    content = payload.get("content")
    if not isinstance(content, str):
        raise SkillValidationError("content must be a string")
    if len(content.encode("utf-8")) > _CONTENT_MAX_BYTES:
        raise SkillValidationError("content exceeds 512KB")
    out["content"] = content
    return out


def _validate_install_git(payload: dict[str, Any]) -> dict[str, Any]:
    source_id = _clean_str(_req(payload, "source_id"), max_len=_SOURCE_ID_MAX)
    url = _clean_str(payload.get("url"), max_len=2048)
    repo = _clean_str(payload.get("repo"), max_len=512)
    if not url and repo:
        url = normalize_repo(repo) or ""
    if not url:
        raise SkillValidationError("url or repo is required")
    if not valid_git_url(url):
        raise SkillValidationError("url must be https without credentials on an allowed host")
    out: dict[str, Any] = {"source_id": source_id, "url": url}
    ref = _clean_str(payload.get("ref"), max_len=_GIT_REF_MAX)
    if ref:
        if not _GIT_REF_RE.fullmatch(ref):
            raise SkillValidationError("invalid ref")
        out["ref"] = ref
    name = _clean_str(payload.get("name"), max_len=_NAME_MAX)
    if name:
        if not valid_skill_name(name):
            raise SkillValidationError("invalid name")
        out["name"] = name
    return out


def _validate_upload(payload: dict[str, Any]) -> dict[str, Any]:
    out = _skill_ref(payload)
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        raise SkillValidationError("files must be a non-empty list")
    if len(files) > _UPLOAD_MAX_FILES:
        raise SkillValidationError(f"too many files (max {_UPLOAD_MAX_FILES})")
    clean: list[dict[str, str]] = []
    total = 0
    for f in files:
        if not isinstance(f, dict):
            raise SkillValidationError("file entries must be objects")
        rel = safe_relpath(f.get("path"))
        content = f.get("content")
        if rel is None or not isinstance(content, str):
            raise SkillValidationError("invalid file path/content")
        total += len(content.encode("utf-8"))
        if total > _UPLOAD_MAX_BYTES:
            raise SkillValidationError("upload exceeds 512KB")
        clean.append({"path": rel[:_PATH_MAX], "content": content})
    out["files"] = clean
    return out


def _validate_uninstall(payload: dict[str, Any]) -> dict[str, Any]:
    return _skill_ref(payload)


def _validate_list_backups(payload: dict[str, Any]) -> dict[str, Any]:
    return {"source_id": _clean_str(_req(payload, "source_id"), max_len=_SOURCE_ID_MAX)}


def _validate_restore(payload: dict[str, Any]) -> dict[str, Any]:
    out = _validate_list_backups(payload)
    backup_id = payload.get("backup_id")
    if not isinstance(backup_id, str) or not re.fullmatch(r"[0-9a-f]{32}", backup_id):
        raise SkillValidationError("invalid backup_id")
    if payload.get("confirmed") is not True:
        raise SkillValidationError("restore confirmation required")
    return {**out, "backup_id": backup_id, "confirmed": True}


def _validate_recovery_status(payload: dict[str, Any]) -> dict[str, Any]:
    out = _validate_list_backups(payload)
    for key, pattern in (("operation_id", r"[A-Za-z0-9_-]{1,128}"), ("backup_id", r"[0-9a-f]{32}")):
        value = payload.get(key)
        if value is not None:
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise SkillValidationError(f"invalid {key}")
            out[key] = value
    if not any(key in out for key in ("operation_id", "backup_id")):
        raise SkillValidationError("operation_id or backup_id required")
    if "name" in payload:
        out["name"] = _skill_ref(payload)["name"]
    return out


def _validate_reconcile(payload: dict[str, Any]) -> dict[str, Any]:
    out = {**_skill_ref(payload), **_validate_recovery_status(payload)}
    if not out.get("operation_id") or payload.get("confirmed") is not True:
        raise SkillValidationError("operation_id and explicit confirmation required")
    for key in ("expected_receipt_sha256", "expected_tree_sha256"):
        value = payload.get(key)
        if (
            key == "expected_tree_sha256"
            and value is None
            and payload.get("expected_state") == "absent"
        ):
            out[key] = None
            continue
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise SkillValidationError(f"invalid {key}")
        out[key] = value
    if payload.get("expected_state") not in ("active", "disabled", "absent"):
        raise SkillValidationError("invalid expected_state")
    note = payload.get("note")
    if not isinstance(note, str) or not 1 <= len(note.strip()) <= 1000:
        raise SkillValidationError("manual review note required")
    return {
        **out,
        "expected_state": payload["expected_state"],
        "note": note.strip(),
        "confirmed": True,
    }


_OP_VALIDATORS = {
    "set_enabled": _validate_set_enabled,
    "read_file": _validate_read_file,
    "write_file": _validate_write_file,
    "install_git": _validate_install_git,
    "upload": _validate_upload,
    "uninstall": _validate_uninstall,
    "backup": _validate_uninstall,
    "restore": _validate_restore,
    "list_backups": _validate_list_backups,
    "recovery_status": _validate_recovery_status,
    "reconcile": _validate_reconcile,
}


def is_skill_op(op: Any) -> bool:
    return isinstance(op, str) and op in _SKILL_OPS


def validate_op_payload(op: str, payload: Any) -> dict[str, Any]:
    """op payload 사전검증 — 통과 시 정규화된 payload를 반환한다.

    알 수 없는 op·필수 필드 누락·경로/URL 규칙 위반은
    SkillValidationError(라우터가 422로 매핑)."""
    if not is_skill_op(op):
        raise SkillValidationError(f"unknown op: {op}")
    if not isinstance(payload, dict):
        raise SkillValidationError("payload must be an object")
    return _OP_VALIDATORS[op](payload)
