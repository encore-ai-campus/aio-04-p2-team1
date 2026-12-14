"""import 실행 — fetch→extract→artifact 저장→Asset/AssetVersion.

분할 전 services/catalog.py의 "실행" 섹션과 추출 헬퍼들."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ...artifacts.base import create_ref
from ...artifacts.local import LocalArtifactStore
from ...store.db import Store
from ...store.util import _iso, _now
from .. import extractor
from ..extractor import ExtractedFile, ExtractionError
from ..fetcher import FetchError
from ..skill_package import package_snapshot
from ..skill_registration import registration_status
from .common import _safe_json_loads, logger
from .errors import AssetImportError
from .policy import _matching_source, allowed_hosts

_NAME_MAX = 200
_MANIFEST_NAMES = ("manifest.json", "package.json")
_README_LICENSE_MAX_BYTES = 256 * 1024
# manifest.readme.text 상한(문자) — readme_analysis.resolve_readme_input의
# manifest.readme={"text","path"} 계약과 정렬한다. 바이트 상한은 UTF-8
# 최대 4B/문자 + 여유를 둔 보수적 값.
_README_TEXT_MAX_CHARS = 1_000_000
_README_MAX_BYTES = _README_TEXT_MAX_CHARS * 4
_LICENSE_LINE_RE = re.compile(
    r"^\s*(?:license|licence|라이선스)\s*[:=]\s*[`'\"]?([A-Za-z0-9._+\- ]{2,64})",
    re.IGNORECASE | re.MULTILINE,
)


def artifact_store_for(settings: Any) -> LocalArtifactStore:
    """import가 쓰는 artifact blob 저장소 — artifacts 라우터와 동일 규칙."""
    root = getattr(settings, "artifact_root", None) or Path("data/artifacts")
    return LocalArtifactStore(root)


def _filename_from_url(url: str) -> str:
    try:
        name = urlsplit(url).path.rsplit("/", 1)[-1]
    except ValueError:
        return ""
    # 쿼리/프래그먼트·경로 트래버설 문자는 파일명으로 쓰지 않는다.
    name = name.split("?")[0].split("#")[0]
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        return ""
    return name[:255]


def _import_filename(final_url: str, source_url: str, content_type: str) -> str:
    """Keep archive format across redirects to extensionless GitHub commit URLs."""
    final_name = _filename_from_url(final_url)
    original_name = _filename_from_url(source_url)
    for candidate in (final_name, original_name):
        if candidate.lower().endswith((".zip", ".tar.gz", ".tgz", ".tar")):
            return candidate
    suffix = {
        "application/zip": ".zip",
        "application/x-zip-compressed": ".zip",
        "application/gzip": ".tar.gz",
        "application/x-gzip": ".tar.gz",
        "application/x-tar": ".tar",
    }.get(content_type.partition(";")[0].strip().lower(), "")
    return (final_name or original_name or "asset") + suffix


def _find_manifest(files: list[ExtractedFile]) -> tuple[str, dict[str, Any]]:
    """manifest.json/package.json 탐색 — 루트 우선, 그다음 단일 디렉터리
    깊이까지. 반환 (경로, 파싱 dict). 없으면 ("", {})."""
    by_path = {f.path: f for f in files}
    for name in _MANIFEST_NAMES:
        f = by_path.get(name)
        if f is not None:
            return name, _safe_json_loads(f.content.decode("utf-8", errors="replace"))
    # <dir>/manifest.json 형태 — 아카이브가 단일 루트 디렉터리인 경우.
    for f in files:
        parts = f.path.split("/")
        if len(parts) == 2 and parts[1] in _MANIFEST_NAMES:
            return f.path, _safe_json_loads(f.content.decode("utf-8", errors="replace"))
    return "", {}


def _license_from_files(files: list[ExtractedFile], manifest: dict[str, Any]) -> str:
    """라이선스 필드 추출 — manifest 우선, 없으면 README의 license 표기.

    미확인은 ""로 반환한다 — 호출부·API가 unverified로 명시 표시한다
    (추측 금지, constitution III, T020)."""
    for key in ("license", "licence"):
        value = manifest.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
        if isinstance(value, dict):  # package.json {"license": {"type": ...}}
            inner = value.get("type")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()[:200]
    for f in files:
        base = f.path.rsplit("/", 1)[-1].upper()
        if base.startswith("README") and len(f.content) <= _README_LICENSE_MAX_BYTES:
            text = f.content.decode("utf-8", errors="replace")
            m = _LICENSE_LINE_RE.search(text)
            if m:
                return m.group(1).strip()[:200]
    return ""


def _readme_pointer(files: list[ExtractedFile]) -> dict[str, Any] | None:
    """아카이브 내 README 포인터 — manifest.readme 계약용.

    _license_from_files와 같은 README* 이름 규칙을 쓰되, 디코딩 가능한
    UTF-8이고 1,000,000자 이내면 {"text","path"}를, 크기 초과·바이너리면
    {"path","note"}만 저장한다(본문을 넣지 않는다 — resolve_readme_input은
    text가 없으면 no_readme로 명시 실패한다). 후보가 없으면 None."""
    candidates = sorted(
        (f for f in files if f.path.rsplit("/", 1)[-1].upper().startswith("README")),
        key=lambda f: (len(f.path), f.path),
    )
    if not candidates:
        return None
    f = candidates[0]
    if len(f.content) <= _README_MAX_BYTES:
        try:
            text = f.content.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        if text and len(text) <= _README_TEXT_MAX_CHARS:
            return {"text": text, "path": f.path}
    return {"path": f.path, "note": "readme_too_large_or_binary"}


def _detect_asset_type(files: list[ExtractedFile], manifest: dict[str, Any]) -> str:
    """자산 유형 추정 — manifest 명시값 우선, 파일 구성으로 보조 판정."""
    explicit = str(manifest.get("type") or manifest.get("asset_type") or "").strip()
    if explicit:
        return explicit[:50]
    names = {f.path.rsplit("/", 1)[-1].upper() for f in files}
    paths = {f.path.lower() for f in files}
    if "SKILL.MD" in names:
        return "skill"
    if "PLUGIN.JSON" in names or "PLUGIN.MD" in names:
        return "plugin"
    if any(p.endswith(("mcp.json", ".mcp.json")) for p in paths):
        return "mcp"
    return "package"


def _detect_name_provider(
    files: list[ExtractedFile],
    manifest: dict[str, Any],
    source_url: str,
    host: str,
) -> tuple[str, str, str]:
    """(name, provider, upstream_id) — manifest 값 우선, 없으면 URL/host."""
    name = ""
    for key in ("name", "title", "display_name"):
        value = manifest.get(key)
        if isinstance(value, str) and value.strip():
            name = value.strip()
            break
    if not name:
        name = _filename_from_url(source_url) or host or "asset"
    name = name[:_NAME_MAX]

    provider = ""
    for key in ("provider", "author", "vendor", "publisher"):
        value = manifest.get(key)
        if isinstance(value, str) and value.strip():
            provider = value.strip()[:200]
            break
    if not provider:
        provider = host[:200]

    upstream = ""
    for key in ("repository", "homepage", "url", "source"):
        value = manifest.get(key)
        if isinstance(value, str) and value.strip():
            upstream = value.strip()[:500]
            break
    return name, provider, upstream


def _manifest_summary(
    manifest: dict[str, Any], *, manifest_path: str, license_: str
) -> dict[str, Any]:
    """asset_versions.manifest 컬럼 — 원본 manifest 전체는 크기 제한이
    없으므로 요약 필드만 저장한다(비밀·대용량 본문 유입 방지)."""
    summary: dict[str, Any] = {"license": license_ or "unverified"}
    if manifest_path:
        summary["manifest_path"] = manifest_path
    for key in ("name", "version", "description", "type", "author"):
        value = manifest.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            summary[key] = str(value)[:500]
    return summary


def _extract_dependencies_permissions(
    manifest: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """dependencies·permissions를 목록으로 정규화 — dict는 키 목록."""
    deps: list[str] = []
    raw_deps = manifest.get("dependencies")
    if isinstance(raw_deps, dict):
        deps = sorted(str(k) for k in raw_deps.keys())
    elif isinstance(raw_deps, list):
        deps = sorted(str(d) for d in raw_deps)
    perms: list[str] = []
    raw_perms = manifest.get("permissions")
    if isinstance(raw_perms, dict):
        perms = sorted(str(k) for k in raw_perms.keys())
    elif isinstance(raw_perms, list):
        perms = sorted(str(p) for p in raw_perms)
    return deps[:500], perms[:200]


def _store_artifact(
    store: Store,
    artifact_store: LocalArtifactStore,
    organization_id: str,
    data: bytes,
    *,
    media_type: str,
) -> dict[str, Any]:
    """원본 bytes를 artifact 저장소에 고정하고 artifact_refs 행을 연결.

    content-addressed storage_key이므로 동일 내용 재import는 기존 ref를
    재사용한다(UNIQUE(storage_key) 충돌 회피)."""
    try:
        put = artifact_store.put(organization_id, data, media_type=media_type)
    except Exception as e:
        raise AssetImportError("artifact_store", f"artifact put failed: {e}") from e
    storage_key = str(put.get("storage_key") or "")
    existing = store.get_artifact_ref_by_key(storage_key)
    if existing is not None:
        if existing.get("deleted_at"):
            # tombstone된 ref를 재사용하면 스캔이 artifact_missing으로 실패
            # 한다 — 삭제 의도를 되살리지 않고 명시적으로 거부한다.
            raise AssetImportError(
                "artifact_deleted",
                "artifact ref was deleted; re-import under a different source",
            )
        return existing
    try:
        return create_ref(
            store,
            organization_id,
            put,
            media_type=media_type,
        )
    except store._integrity_errors:
        # 동시 import가 같은 storage_key ref를 먼저 만들었다 — 기존 행 재사용.
        got = store.get_artifact_ref_by_key(storage_key)
        if got is not None and not got.get("deleted_at"):
            return got
        # ref가 없거나 tombstone 상태면 IntegrityError를 그대로 올리지 않고
        # 도메인 오류로 변환 — dispatcher 재시도 에러코드를 일관되게 한다.
        raise AssetImportError(
            "artifact_deleted",
            "artifact ref was deleted; re-import under a different source",
        ) from None


def _hostname(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _default_fetch_url() -> Any:
    """run_import의 기본 fetch — 패키지 네임스페이스의 fetch_url을 호출
    시점에 읽는다.

    분할 전 단일 모듈에서는 테스트가 catalog.fetch_url을 monkeypatch하면
    run_import의 모듈 전역 조회가 그 값을 그대로 썼다 — 그 계약을 유지하기
    위해 import 시점 바인딩이 아니라 패키지 속성 조회로 해석한다."""
    from agentcenter.services import catalog as _catalog_pkg

    return _catalog_pkg.fetch_url


def run_import(
    store: Store,
    settings: Any,
    *,
    organization_id: str,
    source_url: str,
    ref: str,
    artifact_store: LocalArtifactStore | None = None,
    fetch_fn: Any = None,
    skill_path: str | None = None,
    radar_repo: str | None = None,
    expected_package_sha256: str | None = None,
    requested_by: str = "",
) -> dict[str, Any]:
    """import 1건 실행 — fetch→extract→artifact→Asset/AssetVersion.

    반환 {"asset_id","asset_version_id","content_hash","reused","asset"}.
    실패는 AssetImportError로 올린다 — job 재시도/failed 전이는
    dispatcher의 fencing 계약이 처리한다."""
    if not organization_id:
        raise AssetImportError("validation_failed", "organization context required")
    url = source_url.strip()
    pinned = ref.strip()
    if not url or not pinned:
        raise AssetImportError("validation_failed", "source_url and ref are required")
    from ..skill_selection import select_files, validate_selection

    try:
        selection = validate_selection(
            store, url, pinned, skill_path, radar_repo, expected_package_sha256
        )
    except (ValueError, ExtractionError) as e:
        raise AssetImportError("validation_failed", str(e)) from e

    fetch = fetch_fn or _default_fetch_url()
    hosts = allowed_hosts(store, settings, organization_id)
    max_bytes = int(getattr(settings, "asset_fetch_max_bytes", 50 * 1024 * 1024))
    timeout = float(getattr(settings, "asset_fetch_timeout_seconds", 30.0))
    try:
        result = fetch(
            url,
            allowlist_hosts=hosts,
            max_bytes=max_bytes,
            timeout=timeout,
        )
    except FetchError as e:
        raise AssetImportError(e.reason, str(e)) from e
    except Exception as e:
        raise AssetImportError("fetch_failed", f"fetch error: {type(e).__name__}") from e

    data: bytes = result.data
    final_url = str(getattr(result, "final_url", "") or url)
    content_type = str(getattr(result, "content_type", "") or "")
    filename = _import_filename(final_url, url, content_type)

    try:
        files = extractor.extract_archive(data, filename or "asset")
    except ExtractionError as e:
        if e.reason == "unsupported_format":
            # 압축이 아닌 단일 파일 자산 — 원본 bytes를 그대로 1개 파일로.
            files = [ExtractedFile(path=filename or "asset", content=data)]
        else:
            raise AssetImportError(f"extraction_{e.reason}", str(e)) from e
    if not files:
        raise AssetImportError("extraction_empty", "archive contains no files")
    member_root = None
    if selection:
        try:
            files, member_root = select_files(files, selection["skill_path"])
        except ExtractionError as e:
            raise AssetImportError(f"extraction_{e.reason}", str(e)) from e

    manifest_path, manifest = _find_manifest(files)
    license_ = _license_from_files(files, manifest)
    deps, perms = _extract_dependencies_permissions(manifest)
    asset_type = _detect_asset_type(files, manifest)
    # SKILL.md cannot opt out of the Skill trust boundary via an upstream type field.
    is_skill = asset_type.lower() == "skill" or any(
        f.path.rsplit("/", 1)[-1].upper() == "SKILL.MD" for f in files
    )
    skill_package = None
    if is_skill:
        asset_type = "skill"
        try:
            skill_package = package_snapshot(files)
            if (
                expected_package_sha256
                and skill_package["package_sha256"] != expected_package_sha256
            ):
                raise AssetImportError("package_hash_mismatch", "selected package hash mismatch")
        except ExtractionError as e:
            raise AssetImportError(f"extraction_{e.reason}", str(e)) from e
    name, provider, upstream = _detect_name_provider(
        files, manifest, url, _hostname(final_url) or _hostname(url) or ""
    )

    ast = artifact_store or artifact_store_for(settings)
    media_type = content_type or "application/octet-stream"
    ref_row = _store_artifact(store, ast, organization_id, data, media_type=media_type)
    # content_hash는 artifact_refs.sha256(원본 아카이브 bytes의 sha256)과
    # 같은 도메인이어야 한다 — scanner._load_scan_inputs가 두 값을 직접
    # 비교해 hash_mismatch를 판정하므로, 추출 파일 복합 해시를 쓰면 모든
    # 실서버 import가 partial 스캔으로 이어진다.
    content_hash = str(ref_row.get("sha256") or "")
    if not content_hash:
        raise AssetImportError("artifact_store", "artifact ref has no sha256")
    canonical_ref = None
    if skill_package:
        from ..skill_content_store import ensure_content

        try:
            canonical_ref = ensure_content(store, ast, organization_id, files, skill_package)
        except (ValueError, OSError) as e:
            raise AssetImportError("canonical_content_integrity", str(e)) from e

    # 출처 행 — 요청 호스트가 허용 출처와 매칭되면 source_id를 기록한다.
    host = _hostname(final_url) or _hostname(url) or ""
    source = _matching_source(store, organization_id, host.lower().rstrip("."))
    source_id = str((source or {}).get("id") or "")

    # source_id가 비어 있는(허용 출처 행과 매칭 안 된) import는 provider까지
    # 묶어 dedup한다 — provider는 manifest 명시값이 없으면 다운로드 호스트로
    # 채워지므로 host가 dedup 키에 들어간다. provider 명시 자산은 같은
    # provider+name이면 동일 업스트림으로 보고 합치는 기존 의미를 유지한다.
    asset = store.find_asset(
        organization_id,
        source_id=source_id,
        name=name,
        provider=provider if not source_id else "",
        upstream_id=f"https://github.com/{radar_repo}#skill={skill_path}" if selection else "",
    )
    if asset is not None and is_skill and asset.get("asset_type") != "skill":
        raise AssetImportError("asset_type_conflict", "existing asset requires Skill type review")
    if asset is None:
        asset = store.create_asset(
            organization_id=organization_id,
            source_id=source_id,
            asset_type=asset_type,
            upstream_id=f"https://github.com/{radar_repo}#skill={skill_path}"
            if selection
            else upstream,
            name=name,
            provider=provider,
            license=license_,
        )
        logger.info(
            "asset created org=%s asset=%s name=%s type=%s",
            organization_id,
            asset.get("id"),
            name,
            asset_type,
        )
    else:
        # license가 처음 확인됐으면 자산 행에 반영 — assets는 mutable
        # 메타데이터 행이다(버전 불변 규칙은 asset_versions에 적용).
        if license_ and not str(asset.get("license") or ""):
            with store.tx() as c:
                c.execute(
                    "UPDATE assets SET license=?, updated_at=? WHERE id=?",
                    (license_, _iso(_now()), str(asset["id"])),
                )
            asset = store.get_asset(str(asset["id"])) or asset

    version = store.get_asset_version_by_key(
        str(asset["id"]), source_ref=pinned, content_hash=content_hash
    )
    reused = version is not None
    if version is None:
        # 아카이브 import도 README 분석 대상이 되도록 manifest.readme에
        # 포인터를 심는다 — resolve_readme_input이 이 필드를 최우선으로 읽는다.
        manifest_summary = _manifest_summary(
            manifest, manifest_path=manifest_path, license_=license_
        )
        if skill_package is not None:
            manifest_summary["skill_package"] = skill_package
            manifest_summary["provenance"] = {
                "source_url": url,
                "final_url": final_url,
                "source_ref": pinned,
                "archive_sha256": content_hash,
                **(
                    {
                        "selected_skill_path": skill_path,
                        "archive_member_root": member_root,
                        "selection_policy": "explicit-subpath-v1",
                    }
                    if selection
                    else {}
                ),
            }
            manifest_summary["canonical_content_ref_id"] = canonical_ref["id"]
        readme = _readme_pointer(files)
        if readme is not None:
            manifest_summary["readme"] = readme
        try:
            version = store.create_asset_version(
                asset_id=str(asset["id"]),
                source_ref=pinned,
                content_hash=content_hash,
                manifest=manifest_summary,
                permissions=perms,
                dependencies=deps,
                artifact_ref_id=str(ref_row.get("id") or ""),
            )
        except store._integrity_errors:
            # 동시 import 경합 — UNIQUE(asset_id,source_ref,content_hash)가
            # 이겼으므로 기존 버전을 재사용한다(불변 버전 규칙 유지).
            version = store.get_asset_version_by_key(
                str(asset["id"]), source_ref=pinned, content_hash=content_hash
            )
            if version is None:
                raise
            reused = True
        logger.info(
            "asset version %s org=%s asset=%s version=%s hash=%s",
            "reused" if reused else "created",
            organization_id,
            asset.get("id"),
            (version or {}).get("id"),
            content_hash[:12],
        )

    result = {
        "asset_id": str(asset["id"]),
        "asset": asset,
        "asset_version_id": str((version or {}).get("id") or ""),
        "content_hash": content_hash,
        "reused": reused,
        "source_ref": pinned,
    }
    if skill_package is not None:
        content = store.attach_skill_content(
            organization_id,
            result["asset_version_id"],
            package=skill_package,
            artifact_ref_id=canonical_ref["id"],
        )
        result["canonical_content_id"] = content["id"]
        result.update(registration_status(version))
        result["skill_package"] = skill_package
        result["exact_duplicates"] = store.find_same_skill_package(
            organization_id, skill_package, exclude_version_id=result["asset_version_id"]
        )
        if selection:
            from ..skill_review import link_radar_version

            result["radar_link"] = link_radar_version(
                store,
                organization_id,
                result["asset_id"],
                {
                    "version_id": result["asset_version_id"],
                    "repo": radar_repo,
                    "skill_path": skill_path,
                    "commit_sha": pinned,
                    "package_sha256": skill_package["package_sha256"],
                },
                created_by=requested_by or "existing-import-worker",
            )["link"]
    return result
