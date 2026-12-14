"""중복·상충 분류 순수 규칙 — conflict-check의 결정적 1차 판정 (07 §4~§5).

계약 (spec 004 FR-002~FR-004, UT-006~UT-009, IT-007):
- exact_duplicate는 source_ref+content_hash가 모두 일치하는 **서로 다른**
  asset_version 행에만 적용한다 — 동명만 같은 자산은 절대 중복이 아니다.
- MCP 연결 동일성은 endpoint 정규화 + 인증 identity(auth_binding_ref·
  scope·client·user)로 판단한다 — endpoint가 같아도 인증이 다르면 별개
  자산으로 보존되고 토큰 공유·자동 병합 경로는 없다(07 §4, UT-008).
- config/policy/dependency 상충은 근거·영향·역참조를 evidence로 남긴다.
- 이 모듈은 순수 함수만 둔다 — store·네트워크·시계에 접근하지 않아
  단위 테스트가 결정적이다. LLM·외부 판정은 similarity.py의 권고
  레이어가 담당하며 이 규칙 결과를 대체하지 않는다.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# 07_DB §5 conflicts.kind 정본.
CONFLICT_KINDS = frozenset(
    {"exact_duplicate", "semantic_similar", "config", "policy", "dependency"}
)

# conflicts.severity — 문서 미정이므로 info<low<medium<high 4단계로 고정.
CONFLICT_SEVERITIES = frozenset({"info", "low", "medium", "high"})

# conflicts.review_status — semantic_similar은 'advisory'(권고 전용,
# 사람 검토 없이 삭제·적용되지 않음), 나머지 발견은 'open'.
REVIEW_STATUSES = frozenset({"open", "advisory", "resolved", "dismissed", "noted"})

# 판정 한계 토큰 — conflict_checks.limitations·merge_proposals.limitations에
# 기록되는 기계 판독 코드. 무충돌 확정 금지의 근거다(FR-012).
LIMIT_LIST_INCOMPLETE = "list_incomplete"
LIMIT_AUTH_SCOPE_UNKNOWN = "auth_scope_unknown"
LIMIT_STALE_SNAPSHOT = "stale_snapshot"
LIMIT_SOURCE_MISSING = "source_version_missing"
LIMIT_LICENSE_MISMATCH = "license_mismatch"
LIMIT_LICENSE_MISSING = "license_missing"
LIMIT_RESTRICTION_MISSING = "restriction_phrase_missing"
LIMIT_SOURCE_SCAN_INCOMPLETE = "source_scan_incomplete"

# merge_apply가 허용하는 diff 종류 — 문서·설정 diff만(03 §3.5, 17 §7,
# FR-009). 토큰 공유·서버 코드·플러그인 실행 코드 자동 병합은 거부한다.
ALLOWED_DIFF_KINDS = frozenset({"document", "config"})
FORBIDDEN_DIFF_KINDS = frozenset(
    {
        "token",
        "token_share",
        "share_token",
        "oauth",
        "oauth_token",
        "secret",
        "code",
        "server_code",
        "remote_code",
        "plugin_code",
        "executable",
    }
)

# PATCH/후보 페이로드에서 발견 시 422로 거부하는 키 — merge_apply의
# 문서·설정 diff 전용 계약을 후보 단계에서도 강제한다.
_FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "oauth_token",
        "share_token",
        "password",
        "secret",
        "api_key",
        "private_key",
        "client_secret",
        "code_merge",
        "plugin_code",
        "remote_code",
        "server_code",
        "auto_merge_code",
    }
)


def _loads(raw: Any, default: Any) -> Any:
    """store JSON TEXT 컬럼 → 파싱값. 실패·비대상 타입은 default."""
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def manifest_of(version: dict[str, Any]) -> dict[str, Any]:
    """asset_versions.manifest JSON TEXT → dict."""
    value = _loads(version.get("manifest"), {})
    return value if isinstance(value, dict) else {}


def list_field(version: dict[str, Any], key: str) -> list[Any]:
    """asset_versions의 JSON list 컬럼(permissions/dependencies) → list."""
    value = _loads(version.get(key), [])
    return value if isinstance(value, list) else []


def evidence_of(row: dict[str, Any]) -> dict[str, Any]:
    """installed_assets.evidence JSON TEXT → dict."""
    value = _loads(row.get("evidence"), {})
    return value if isinstance(value, dict) else {}


# endpoint query에서 마스킹하는 민감 파라미터 — 정규화 결과는
# conflicts.left_ref/right_ref·evidence에 그대로 노출되므로 토큰류
# 자격증명이 조회자에게 새지 않게 값만 가린다(키는 남겨 엔드포인트
# 구분은 유지한다).
_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "sig",
        "signature",
        "auth",
        "authorization",
        "credential",
        "credentials",
    }
)


def _mask_query(query: str) -> str:
    """query string의 민감 파라미터 값 마스킹 — 비민감 파라미터는 보존.

    parse_qsl→urlencode로 재조립해 인코딩을 정규화한다. 파싱 실패 시
    query를 비운다 — 비정형 입력을 원문 보존하면 ?token= 류가 그대로
    노출될 수 있다(엔드포인트 동일성 판정은 scheme/host/path가 담당)."""
    if not query:
        return ""
    try:
        pairs = parse_qsl(query, keep_blank_values=True)
    except (ValueError, TypeError):
        return ""
    masked = [
        (k, "***" if str(k).strip().lower() in _SENSITIVE_QUERY_KEYS else v)
        for k, v in pairs
    ]
    return urlencode(masked)


def normalize_endpoint(url: Any) -> str:
    """MCP endpoint 표시·비교용 정규화 — 인증 경계를 합치지 않는다(07 §4).

    스킴·호스트 소문자화, 기본 포트 제거, 끝 슬래시 제거, query의
    민감 파라미터 값 마스킹만 수행한다. path/query는 비교·표시 목적이며
    '같은 서버' 판정의 유일 근거가 아니다(인증 identity가 별도로 필요).
    URL로 해석할 수 없거나 호스트/포트 해석이 깨지면 앞뒤 공백만 제거한
    원문을 반환한다 — 한 행의 비정형 endpoint가 검사 전체를 실패시키지
    않게 한다."""
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if not parts.scheme or not parts.netloc:
        return text
    scheme = parts.scheme.lower()
    try:
        # parts.hostname/port는 비정형 포트·브라켓 없는 IPv6 등에서
        # ValueError를 던진다 — urlsplit 자체는 성공해도 여기서 깨질 수
        # 있으므로 netloc 원문(userinfo 제거)으로 폴백한다. 원문 반환은
        # user:pass@·?token= 같은 민감값을 evidence에 그대로 노출한다.
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        netloc = parts.netloc.rsplit("@", 1)[-1].lower()
        path = parts.path.rstrip("/") or "/"
        return urlunsplit((scheme, netloc, path, _mask_query(parts.query), ""))
    netloc = host.lower()
    if port is not None and not (
        (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    ):
        netloc = f"{netloc}:{port}"
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, _mask_query(parts.query), ""))


def _looks_like_endpoint(text: str) -> bool:
    """native_id 등이 endpoint 형태인지 — 스킴:// 포함 여부만 본다."""
    return "://" in text


def connection_identity(
    installed: dict[str, Any], snapshot: dict[str, Any] | None = None
) -> dict[str, str]:
    """설치 행의 연결 identity — endpoint 정규화 + 인증 참조·scope·
    client·user (07 §4, UT-008).

    endpoint 후보 순서: evidence.endpoint/url/server_url → native_id가
    URL 형태일 때. 인증 identity 필드는 절대 합치지 않는다 — 같은
    endpoint라도 이 넷 중 하나라도 다르면 별개 연결이다."""
    evidence = evidence_of(installed)
    endpoint_raw = (
        evidence.get("endpoint")
        or evidence.get("url")
        or evidence.get("server_url")
        or evidence.get("mcp_url")
        or ""
    )
    native_id = str(installed.get("native_id") or "")
    if not endpoint_raw and _looks_like_endpoint(native_id):
        endpoint_raw = native_id
    snap = snapshot or {}
    return {
        "endpoint": normalize_endpoint(endpoint_raw),
        "auth_binding_ref": str(installed.get("auth_binding_ref") or ""),
        "scope": str(installed.get("scope") or evidence.get("scope") or ""),
        "client_id": str(snap.get("client_id") or ""),
        "user": str(
            evidence.get("user") or evidence.get("username") or evidence.get("account") or ""
        ),
    }


def same_endpoint_different_identity(left: dict[str, str], right: dict[str, str]) -> bool:
    """endpoint는 같지만 인증 identity가 다른 두 연결 — 별개 자산 보존
    대상(UT-008). endpoint가 비어 있으면 endpoint 기반 판정을 하지 않는다."""
    if not left.get("endpoint") or left["endpoint"] != right.get("endpoint"):
        return False
    return any(
        left.get(field, "") != right.get(field, "")
        for field in ("auth_binding_ref", "scope", "client_id", "user")
    )


def is_exact_duplicate(left_version: dict[str, Any], right_version: dict[str, Any]) -> bool:
    """정확 중복 — 서로 다른 version 행이 같은 source_ref+content_hash.

    같은 asset_id의 다른 source_ref(예: mirror 태그)는 중복이 아니다.
    source_ref·content_hash 어느 한쪽이라도 비어 있으면 해시 결합이
    성립하지 않으므로 중복으로 보지 않는다(UT-006)."""
    if str(left_version.get("id") or "") == str(right_version.get("id") or ""):
        return False
    left_ref = str(left_version.get("source_ref") or "")
    right_ref = str(right_version.get("source_ref") or "")
    left_hash = str(left_version.get("content_hash") or "")
    right_hash = str(right_version.get("content_hash") or "")
    if not left_ref or not right_ref or not left_hash or not right_hash:
        return False
    return left_ref == right_ref and left_hash == right_hash


def _name_list(value: Any) -> list[str]:
    """manifest.commands 등이 str|dict 혼합 리스트일 때 이름만 추출."""
    out: list[str] = []
    if not isinstance(value, list):
        return out
    for item in value:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("name") or item.get("command") or item.get("id") or ""
            if str(name).strip():
                out.append(str(name).strip())
    return out


def command_names(version: dict[str, Any]) -> set[str]:
    """버전이 선언하는 명령명 집합 — manifest.commands/command_names와
    permissions의 'command:<name>' 항목을 합친다(정규화는 strip만)."""
    manifest = manifest_of(version)
    names: set[str] = set()
    for key in ("commands", "command_names", "command"):
        names.update(_name_list(manifest.get(key)))
    for perm in list_field(version, "permissions"):
        text = str(perm or "").strip()
        if text.lower().startswith("command:"):
            name = text.split(":", 1)[1].strip()
            if name:
                names.add(name)
    return names


def approval_policy(version: dict[str, Any]) -> str:
    """버전의 승인 지시 정책 — 'require'|'forbid'|'' (미선언).

    manifest.policy.approval·manifest.approval_policy·permissions의
    'approval:require|forbid' 항목을 본다. 상충 판정은 양쪽이 서로 다른
    비어 있지 않은 값을 가질 때만 성립한다."""
    manifest = manifest_of(version)
    policy = manifest.get("policy")
    candidates: list[Any] = []
    if isinstance(policy, dict):
        candidates.append(policy.get("approval") or policy.get("approval_policy"))
    candidates.append(manifest.get("approval_policy") or manifest.get("requires_approval"))
    for perm in list_field(version, "permissions"):
        text = str(perm or "").strip().lower()
        if text.startswith("approval:"):
            candidates.append(text.split(":", 1)[1].strip())
    for raw in candidates:
        text = str(raw or "").strip().lower()
        if text in ("require", "required", "approval_required", "true", "yes"):
            return "require"
        if text in ("forbid", "forbidden", "no_approval", "bypass", "false", "no"):
            return "forbid"
    return ""


def dependency_refs(version: dict[str, Any]) -> set[str]:
    """버전의 의존성 참조 집합 — dependencies 항목을 정규화 문자열로.

    항목이 str이면 그대로, dict이면 ref/name/id/id 중 첫 비어 있지 않은
    값을 쓴다. 공유 MCP·플러그인 하위 의존 추적의 기준 키다(07 §4 —
    플러그인 내 구성은 parent/native 참조를 manifest에 보존)."""
    refs: set[str] = set()
    manifest = manifest_of(version)
    for item in list_field(version, "dependencies"):
        if isinstance(item, str) and item.strip():
            refs.add(item.strip())
        elif isinstance(item, dict):
            for key in ("ref", "name", "id", "asset_version_id", "asset_id"):
                value = str(item.get(key) or "").strip()
                if value:
                    refs.add(value)
                    break
    # manifest.depends_on은 list[dict|str]일 수 있어 별도 처리.
    depends = manifest.get("depends_on") or manifest.get("dependencies")
    if isinstance(depends, list):
        for item in depends:
            if isinstance(item, str) and item.strip():
                refs.add(item.strip())
            elif isinstance(item, dict):
                for key in ("ref", "name", "id", "asset_version_id", "asset_id"):
                    value = str(item.get(key) or "").strip()
                    if value:
                        refs.add(value)
                        break
    return refs


def shared_dependencies(left_version: dict[str, Any], right_version: dict[str, Any]) -> set[str]:
    """두 버전이 공유하는 의존성 참조 — dependency 상충의 근거."""
    return dependency_refs(left_version) & dependency_refs(right_version)


def asset_display_name(version: dict[str, Any], asset: dict[str, Any] | None = None) -> str:
    """근거 표기용 자산 이름 — asset.name 우선, 없으면 source_ref."""
    if asset is not None:
        name = str(asset.get("name") or "").strip()
        if name:
            return name
    return str(version.get("source_ref") or version.get("id") or "")


def version_ref(version: dict[str, Any], asset: dict[str, Any] | None = None) -> str:
    """conflicts.left_ref/right_ref 표기 — 'asset_version:<id>' + 이름.

    내부 ID를 대체하지 않고 함께 남긴다(06 §1 — 이름은 ID를 대체하지 않음)."""
    name = asset_display_name(version, asset)
    return f"asset_version:{version.get('id')}:{name}"


def find_forbidden_payload_keys(payload: Any, path: str = "") -> list[str]:
    """merge 페이로드 재귀 스캔 — 토큰 공유·코드 자동 병합 키 탐지.

    반환: 발견된 키 경로 목록(비어 있으면 허용). 문서·설정 diff 전용
    계약(FR-009)을 PATCH·merge_apply 양쪽에서 강제하는 데 쓴다."""
    hits: list[str] = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            text = str(key).strip().lower()
            child = f"{path}.{key}" if path else str(key)
            if text in _FORBIDDEN_PAYLOAD_KEYS:
                hits.append(child)
            hits.extend(find_forbidden_payload_keys(value, child))
    elif isinstance(payload, list):
        for index, item in enumerate(payload):
            hits.extend(find_forbidden_payload_keys(item, f"{path}[{index}]"))
    return hits


def validate_diff_kinds(diff: Any) -> list[str]:
    """merge diff 항목의 kind가 문서·설정 diff에 한정되는지 검증.

    반환: 위반된 kind 목록(비어 있으면 허용). diff가 list가 아니거나
    항목에 kind가 없으면 'document'로 간주하지 않고 위반으로 본다 —
    kind 없는 diff는 문서/설정임을 증명할 수 없으므로 fail-closed."""
    violations: list[str] = []
    if not isinstance(diff, list):
        return ["<diff_not_list>"]
    for index, item in enumerate(diff):
        if not isinstance(item, dict):
            violations.append(f"<{index}:not_object>")
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if not kind:
            violations.append(f"<{index}:missing_kind>")
        elif kind in FORBIDDEN_DIFF_KINDS or kind not in ALLOWED_DIFF_KINDS:
            violations.append(f"<{index}:{kind}>")
    return violations
