"""인벤토리 서비스 — 스냅샷 수신·투영·조회 (04 §3~§4, spec US2, 07 §4).

계약 (06_API §3, 07_DB §4, spec FR-006/SC-006):
- ingest_snapshot: 커넥터 credential에 결합된 (organization_id,
  machine_id)만 허용 — 본문의 org/machine 주장은 라우터가 거부하고
  여기서는 서버 측 값만 받는다. 불변 snapshot 1행 + installed_assets
  투영을 생성한다. 스냅샷은 동기 처리(201 snapshot_id) — entries는
  본문 상한(1MiB) 안에서 최대 _MAX_ENTRIES개로 제한한다.
- configuration_hash는 UNIQUE가 아니다(07 §4) — 동일 hash의 별도
  관측치는 별개 snapshot으로 허용하고, 중복 방지는 Idempotency-Key가
  담당한다(SC-006).
- native_id·parent·manifest 메타데이터·auth_binding_ref는 evidence에
  보존한다. raw credential(토큰·비밀번호 류 키)은 거부한다(07 §4).
- snapshot↔asset_version 매핑(T027): entry의 명시 asset_version_id를
  우선 검증(조직 경계 확인)하고, 없으면 content_hash(+name 힌트)로
  등록 자산 버전을 찾는다. 어느 쪽도 해석 못 하면 asset_version_id=""
  — 미등록 자산을 등록 자산으로 위장하지 않는다.
- list_inventory_items: 머신별 '현재 설치' = 최신 스냅샷 1건의
  installed_assets만 반환한다(스냅샷은 시점 목록 — 과거 스냅샷까지
  펼치면 같은 자산이 중복 노출된다). 페이지네이션은 라우터가
  (received_at, id) DESC 키셋으로 적용한다.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Any

from ..store.db import Store

logger = logging.getLogger("agentcenter.services.inventory")

_MAX_ENTRIES = 2000
_STR_MAX = 500
_SHORT_MAX = 128
_SCOPE_MAX = 50
_HASH_MAX = 256
# raw credential 금지(07 §4) — entry에 이 이름의 키가 있으면 거부한다.
# auth_binding_ref는 "참조"이지 자격증명 원문이 아니므로 허용한다.
_FORBIDDEN_ENTRY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "password",
        "passwd",
        "secret",
        "api_key",
        "apikey",
        "private_key",
        "credential",
        "credentials",
        "authorization",
        "bearer",
        "client_secret",
    }
)
# 키 정규화 비교용 — _FORBIDDEN_ENTRY_KEYS를 같은 규칙으로 정규화해 둔다.
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
# 구분자는 -, _, 공백뿐 아니라 . / : 등 모든 비단어 문자 — 'aws.secret'·
# 'api/key' 같은 dotted/slashed 키가 컴포넌트 분할을 우회하지 못하게 한다.
# \w는 유니코드 문자·숫자·_를 포함하므로 '_'는 별도로 묶는다.
_KEY_SEP_RE = re.compile(r"(?:\W|_)+")
_DIGITS_RE = re.compile(r"\d+")


def _normalize_key(key: Any) -> str:
    """금지 키 비교용 정규화 — NFKC + camelCase→snake + 소문자 +
    `-`/`_`/공백 제거. 'apiKey'·'api-key'·'API_KEY'가 모두 'apikey'가
    되도록 _FORBIDDEN_ENTRY_KEYS와 같은 규칙을 적용한다."""
    s = unicodedata.normalize("NFKC", str(key)).strip()
    s = _CAMEL_BOUNDARY_RE.sub("_", s).lower()
    return _KEY_SEP_RE.sub("", s)


_FORBIDDEN_ENTRY_KEYS_NORM = frozenset(_normalize_key(k) for k in _FORBIDDEN_ENTRY_KEYS)


def _normalize_key_parts(key: Any) -> str:
    """금지 키 비교용 snake 정규화 — `_normalize_key`와 달리 구분자를
    '_'로 유지해 'aws_secret_access_key' 같은 복합명을 컴포넌트로 나눌 수
    있게 한다."""
    s = unicodedata.normalize("NFKC", str(key)).strip()
    s = _CAMEL_BOUNDARY_RE.sub("_", s).lower()
    return _KEY_SEP_RE.sub("_", s).strip("_")


# credential 의미가 단독으로도 명확한 컴포넌트 — 'secretary' 같은 우연한
# 부분 문자열과 달리 snake 분할 후 완전 일치할 때만 걸린다.
_FORBIDDEN_KEY_PARTS = frozenset(
    {"secret", "password", "passwd", "credential", "credentials", "authorization", "bearer"}
)
# 'token'은 token_count·token_usage 같은 지표 필드명과 충돌하므로
# access/refresh/session 등 자격 한정어와 동반될 때만 금지한다.
_TOKEN_QUALIFIERS = frozenset(
    {
        "access",
        "refresh",
        "id",
        "auth",
        "bearer",
        "session",
        "api",
        "csrf",
        "xsrf",
        "jwt",
        "oauth",
        "saml",
        "client",
        "app",
        "secret",
        "signing",
        "encryption",
        "master",
    }
)
# 구분자 없이 붙은 복합명(apiKey→apikey, clientSecret→clientsecret,
# awsSecretAccessKey→awssecretaccesskey)용 접두+접미 패턴.
# 'tokenizer'·'monkey'·'secretary'는 접두/접미가 맞지 않아 오탐 없음.
_FORBIDDEN_KEY_COMPOUND_RE = re.compile(
    r"(?:api|access|secret|private|session|signing|encryption|master|ssh|"
    r"pgp|gpg|jwt|bearer|client|aws|azure|gcp|auth|refresh|id|oauth|saml)"
    r"[_-]?(?:key|token|secret|password|credential|credentials)s?"
)


def _is_forbidden_credential_key(key: Any) -> bool:
    """정규화·컴포넌트·복합 패턴 3단계로 credential성 키를 판정한다.

    - 완전 일치: _FORBIDDEN_ENTRY_KEYS_NORM (apikey, clientsecret 등)
    - 컴포넌트: snake 분할 조각이 _FORBIDDEN_KEY_PARTS와 일치
      (aws_secret_access_key → 'secret')
    - token 한정: 'token' 컴포넌트 + _TOKEN_QUALIFIERS 동반
      (access_token은 걸리지만 token_count는 통과)
    - 복합 패턴: 구분자 없는 접두+접미 (secretaccesskey → access+key)"""
    if _normalize_key(key) in _FORBIDDEN_ENTRY_KEYS_NORM:
        return True
    snake = _normalize_key_parts(key)
    # 숫자 infix 우회('secret1', 'api1key')도 잡기 위해 숫자를 제거한
    # 변형을 함께 검사한다 — 'token2_count'→'token_count' 같은 지표명은
    # 여전히 qualifier 규칙을 통과한다.
    for variant in (snake, _DIGITS_RE.sub("", snake)):
        parts = {p for p in variant.split("_") if p}
        if parts & _FORBIDDEN_KEY_PARTS:
            return True
        if "token" in parts and parts & _TOKEN_QUALIFIERS:
            return True
        if _FORBIDDEN_KEY_COMPOUND_RE.search(variant):
            return True
    return False


# 중첩 순회 상한 — adversarial 깊은 중첩/대형 evidence의 CPU DoS 방지.
_CREDENTIAL_SCAN_MAX_DEPTH = 6
_CREDENTIAL_SCAN_MAX_NODES = 500


def _forbidden_credential_key(value: Any) -> str | None:
    """evidence-bound 값 트리(dict/list 중첩 포함)를 순회해 credential성
    키(_is_forbidden_credential_key)를 포함한 첫 키를 반환한다. 없으면 None.

    최상위 키뿐 아니라 evidence/manifest 등 임의 깊이의 중첩 dict·list
    안쪽 키도 검사한다 — top-level만 보면 `{"evidence": {"api_key": ...}}`
    형태로 우회된다. depth·노드 수 상한 초과는 fail-closed로 거부한다."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    nodes = 0
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > _CREDENTIAL_SCAN_MAX_NODES or depth > _CREDENTIAL_SCAN_MAX_DEPTH:
            raise SnapshotError(
                "validation_failed",
                "entry nesting exceeds credential scan limits",
            )
        if isinstance(node, dict):
            for key, child in node.items():
                if _is_forbidden_credential_key(key):
                    return str(key)
                stack.append((child, depth + 1))
        elif isinstance(node, (list, tuple)):
            for child in node:
                stack.append((child, depth + 1))
    return None


# installed_assets 컬럼으로 매핑되는 entry 키 — 나머지는 evidence로 보존.
_ENTRY_COLUMN_KEYS = frozenset(
    {"asset_version_id", "native_id", "enabled", "auth_binding_ref", "scope", "evidence"}
)


class SnapshotError(Exception):
    """스냅샷 수신 실패 — reason이 호출부의 오류 분류 코드다.

    reason: validation_failed | invalid_payload | not_found"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


def _opt_str(value: Any, *, field: str, max_len: int) -> str:
    """선택 문자열 필드 정규화 — None/비문자열은 "", 상한 초과·비str은 오류."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SnapshotError("validation_failed", f"{field} must be a string")
    v = value.strip()
    if len(v) > max_len:
        raise SnapshotError("validation_failed", f"{field} exceeds {max_len} characters")
    return v


def _entry_content_hash(entry: dict[str, Any]) -> str:
    """entry의 content_hash — 최상위 우선, 없으면 manifest.content_hash."""
    top = str(entry.get("content_hash") or "").strip()
    if top:
        return top[:_HASH_MAX]
    manifest = entry.get("manifest")
    if isinstance(manifest, dict):
        inner = str(manifest.get("content_hash") or "").strip()
        if inner:
            return inner[:_HASH_MAX]
    return ""


def _resolve_asset_version(store: Store, organization_id: str, entry: dict[str, Any]) -> str:
    """entry → 등록 asset_version_id (T027).

    1) 명시 asset_version_id — 존재하고 소속 자산이 조직/공개 카탈로그일
       때만 인정(다른 조직 버전 연결은 테넌트 경계 위반이므로 "").
    2) content_hash(+name 힌트) — find_asset_version_by_hash.
    3) 둘 다 실패 → "" (미등록 설치 — asset_version_id는 nullable).

    DEFER(계약 편차): 계약상 asset_version_id는 nullable이지만 스키마는
    NOT NULL DEFAULT '' — 미등록은 NULL이 아니라 빈 문자열로 표현한다
    (기존 행과의 호환을 위해 스키마 변경 없이 유지, 리뷰 지적)."""
    explicit = str(entry.get("asset_version_id") or "").strip()
    if explicit:
        version = store.get_asset_version(explicit)
        if version is not None:
            asset = store.get_asset(str(version.get("asset_id") or ""))
            asset_org = str((asset or {}).get("organization_id") or "")
            if asset is not None and asset_org in ("", organization_id):
                return explicit
        logger.info(
            "snapshot entry asset_version_id unresolved org=%s version=%s",
            organization_id,
            explicit[:_SHORT_MAX],
        )
        return ""
    content_hash = _entry_content_hash(entry)
    if content_hash:
        name = str(entry.get("name") or "")[:_STR_MAX]
        version = store.find_asset_version_by_hash(organization_id, content_hash, name=name)
        if version is not None:
            return str(version.get("id") or "")
    return ""


def _normalize_entry(store: Store, organization_id: str, raw: Any) -> dict[str, Any]:
    """entries[] 1건 정규화 — create_installed_assets 입력 dict로 변환.

    - raw credential 키가 있으면 거부(07 §4).
    - 컬럼 키 외 필드(name/version/manifest/parent 등)는 evidence에
      병합 보존 — native_id/parent 참조 추적용(T024/T027)."""
    if not isinstance(raw, dict):
        raise SnapshotError("validation_failed", "entries items must be objects")
    # 최상위뿐 아니라 evidence/manifest 등 임의 깊이의 중첩 키까지 검사 —
    # top-level만 보면 {"evidence": {"apiKey": ...}} 형태로 우회된다.
    bad = _forbidden_credential_key(raw)
    if bad is not None:
        raise SnapshotError(
            "validation_failed",
            f"entry contains forbidden credential field: {bad}",
        )

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise SnapshotError("validation_failed", "entry.enabled must be a boolean")

    evidence: dict[str, Any] = {}
    explicit_evidence = raw.get("evidence")
    if isinstance(explicit_evidence, dict):
        evidence.update(explicit_evidence)
    # 컬럼 키(enabled 포함) 외 모든 필드는 evidence로 보존 — name/
    # version/content_hash/source_ref/manifest 해석 힌트와 parent·
    # native 참조가 DB 스키마 변경 없이 추적된다(T024/T027).
    for key, value in raw.items():
        k = str(key)
        if k in _ENTRY_COLUMN_KEYS or k == "enabled":
            continue
        evidence[k] = value

    return {
        "asset_version_id": _resolve_asset_version(store, organization_id, raw),
        "native_id": _opt_str(raw.get("native_id"), field="native_id", max_len=_STR_MAX),
        "enabled": enabled,
        "auth_binding_ref": _opt_str(
            raw.get("auth_binding_ref"),
            field="auth_binding_ref",
            max_len=_STR_MAX,
        ),
        "scope": _opt_str(raw.get("scope"), field="scope", max_len=_SCOPE_MAX),
        "evidence": evidence,
    }


def ingest_snapshot(
    store: Store,
    *,
    organization_id: str,
    machine_id: str,
    client_id: str = "",
    project_id: str = "",
    scope: str = "",
    configuration_hash: str = "",
    observed_at: str | None = None,
    entries: Any = None,
) -> dict[str, Any]:
    """스냅샷 1건 수신 — 불변 snapshot + installed_assets 투영.

    반환 {"snapshot","installed"}. organization_id/machine_id는 호출부
    (라우터)가 커넥터 credential에서 결정한 서버 측 값이어야 한다 —
    본문 주장을 여기서 신뢰하지 않는다."""
    if not organization_id or not machine_id:
        raise SnapshotError("validation_failed", "organization_id and machine_id are required")
    if not isinstance(entries, list):
        raise SnapshotError("validation_failed", "entries must be a list")
    if len(entries) > _MAX_ENTRIES:
        raise SnapshotError("validation_failed", f"entries exceeds {_MAX_ENTRIES} items")
    observed = None
    if observed_at is not None:
        # DEFER(계약 편차): observed_at은 길이(64)만 검사하고 ISO8601
        # 형식 검증은 하지 않는다 — 계약이 형식을 요구하면 별도 검토
        # (리뷰 지적).
        observed = _opt_str(observed_at, field="observed_at", max_len=64) or None
    # DEFER(계약 편차): inventory_snapshots.entries(JSON)는 installed_assets
    # 투영과 내용이 중복된다 — 스냅샷 시점 원본 보존 목적의 비정규화로
    # 유지 중(리뷰 지적, 스키마 변경 없이 주석만).
    normalized = [_normalize_entry(store, organization_id, item) for item in entries]
    # snapshot 행과 installed_assets 투영은 원자적으로 — create_* 내부의
    # tx()는 savepoint로 중첩돼 둘 중 하나만 커밋되는 상태를 남기지 않는다.
    with store.tx():
        snapshot = store.create_inventory_snapshot(
            organization_id=organization_id,
            machine_id=machine_id,
            client_id=client_id,
            project_id=project_id,
            scope=scope,
            configuration_hash=configuration_hash,
            observed_at=observed,
            entries=normalized,
        )
        installed = store.create_installed_assets(str(snapshot["id"]), normalized)
    logger.info(
        "inventory snapshot ingested org=%s machine=%s snapshot=%s entries=%d",
        organization_id,
        machine_id,
        snapshot.get("id"),
        len(installed),
    )
    return {"snapshot": snapshot, "installed": installed}


# ---------- GET /inventory — 머신별 최신 스냅샷의 설치 자산 ----------


def _parse_json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return default
    return value if value is not None else default


def _version_brief(version: dict[str, Any] | None) -> dict[str, Any] | None:
    if version is None:
        return None
    return {
        "id": version.get("id"),
        "source_ref": version.get("source_ref") or "",
        "content_hash": version.get("content_hash") or "",
        "created_at": version.get("created_at"),
    }


def _asset_brief(asset: dict[str, Any] | None) -> dict[str, Any] | None:
    if asset is None:
        return None
    license_ = str(asset.get("license") or "")
    return {
        "id": asset.get("id"),
        "name": asset.get("name") or "",
        "asset_type": asset.get("asset_type") or "",
        "provider": asset.get("provider") or "",
        "license": license_,
        "license_status": "declared" if license_ else "unverified",
    }


def current_inventory_items(
    store: Store,
    organization_id: str,
    *,
    machine_id: str = "",
    project_id: str = "",
    include_retired_machine: bool = False,
) -> list[dict[str, Any]]:
    """GET /inventory 원천 행 — 머신별 최신 스냅샷의 설치 자산만.

    정렬: received_at DESC, installed_assets.id DESC (라우터의
    (received_at,id) DESC 키셋 커서와 동일 순서). asset/asset_version/
    dependencies/shared는 여기서 조인해 붙인다 — N+1은 페이지 크기
    상한(라우터 limit≤200)과 머신 수가 파일럿 규모라 허용한다.
    DEFER: 머신별 최신 스냅샷 선별을 SQL 측 윈도우 함수로 내리는
    최적화는 파일럿 규모에서 불필요해 보류(리뷰 지적, 추후 검토)."""
    rows = store.list_inventory_items(
        organization_id,
        machine_id=machine_id,
        project_id=project_id,
        include_retired_machine=include_retired_machine,
    )
    # 머신별 최신 스냅샷만 — received_at,id 최대 행의 snapshot_id를 채택.
    latest: dict[str, tuple[str, str]] = {}
    for r in rows:
        mid = str(r.get("snapshot_machine_id") or "")
        key = (str(r.get("received_at") or ""), str(r.get("snapshot_id") or ""))
        if mid not in latest or key > latest[mid]:
            latest[mid] = key
    keep = {sid for _ts, sid in latest.values()}
    current = [r for r in rows if str(r.get("snapshot_id") or "") in keep]

    # asset_version_id → 공유 머신 수 (공유 의존성 표시).
    version_machines: dict[str, set[str]] = {}
    for r in current:
        vid = str(r.get("asset_version_id") or "")
        if vid:
            version_machines.setdefault(vid, set()).add(str(r.get("snapshot_machine_id") or ""))

    version_cache: dict[str, dict[str, Any] | None] = {}
    asset_cache: dict[str, dict[str, Any] | None] = {}
    items: list[dict[str, Any]] = []
    for r in current:
        vid = str(r.get("asset_version_id") or "")
        if vid not in version_cache:
            version_cache[vid] = store.get_asset_version(vid) if vid else None
        version = version_cache[vid]
        aid = str((version or {}).get("asset_id") or "")
        if aid and aid not in asset_cache:
            asset_cache[aid] = store.get_asset(aid)
        asset = asset_cache.get(aid) if aid else None
        evidence = _parse_json(r.get("evidence"), {})
        items.append(
            {
                "id": r.get("id"),
                "snapshot_id": r.get("snapshot_id"),
                "machine_id": r.get("snapshot_machine_id") or "",
                "client_id": r.get("snapshot_client_id") or "",
                "project_id": r.get("snapshot_project_id") or "",
                "scope": r.get("snapshot_scope") or "",
                "configuration_hash": r.get("configuration_hash") or "",
                "observed_at": r.get("observed_at"),
                "received_at": r.get("received_at"),
                "native_id": r.get("native_id") or "",
                "enabled": bool(r.get("enabled")),
                "auth_binding_ref": r.get("auth_binding_ref") or "",
                "entry_scope": r.get("scope") or "",
                "evidence": evidence if isinstance(evidence, dict) else {},
                "asset_version_id": vid,
                "asset": _asset_brief(asset),
                "asset_version": _version_brief(version),
                "dependencies": _parse_json((version or {}).get("dependencies"), []),
                # 같은 버전이 복수 머신에 설치되면 공유 의존성 후보다
                # (제거 차단 판정은 M4 conflict-checks 범위 — 여기서는
                # 사실 표시만 한다).
                "shared": len(version_machines.get(vid, set())) > 1,
            }
        )
    return items
