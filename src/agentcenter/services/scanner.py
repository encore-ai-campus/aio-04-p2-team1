"""정적 위험 검사 서비스 — 안전 추출 산출물 대상 규칙 실행 (04 §6, spec US4).

계약:
- 입력은 안전 추출 산출물 — asset_version.artifact_ref_id가 가리키는
  아카이브 blob을 LocalArtifactStore로 읽고 extractor.extract_archive로
  메모리 내 해제한다(경로·링크·한도 검증은 extractor가 담당 — 스캔은
  재추출하지 않고 이미 검증된 같은 경로를 재사용한다). 스크립트·셸·
  네트워크 호출 0회 — 해제된 내용은 데이터로만 처리한다(UT-012, SC-005).
- 규칙은 services/rules/(RULE_SET_VERSION 버전 관리)가 담당 —
  prompt_injection·code_exec·info_access·network·supply_chain 5개
  카테고리. LLM 보조는 선택 사항이며 본 구현은 결정적 규칙만 사용한다
  (FR-013 — 정적 규칙이 우선, LLM은 판정 대체가 아님).
- 결과: status(queued/running/completed/failed/timed_out)·risk
  (low/medium/high/critical/unknown)·completeness(complete/partial/
  unknown)·findings(파일·구간·근거·규칙 버전)·uninspected.
- unknown·불완전·failed·timed_out은 안전 판정 금지 — is_auto_apply_safe가
  completed+complete+low만 통과시킨다(UT-013, constitution III).
- content_hash·rule_version 결합 — scan_reports 행이 둘을 함께 저장하고
  scan_report_matches가 재사용 가능 여부를 판정한다(UT-014). 해시/규칙이
  다르면 기존 결과 재사용 금지 — 새 스캔이 필요하다.
- 미검사 항목(원격 MCP 내부·동적 다운로드·분석 누락·읽지 못한 파일·
  원격 의존성 미수집)은 uninspected로 명시하고 completeness에 반영한다
  (T042, FR-042).
- 예산: llm/budget.py의 analysis_* 한도(문서 바이트·파일 수·시간)를
  스캔 단계에도 적용한다 — 초과 시 timed_out/partial로 보존하고 저위험
  강등은 하지 않는다(UT-032).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..artifacts.base import (
    ArtifactDenied,
    ArtifactIntegrityError,
    ArtifactNotFound,
)
from ..artifacts.local import LocalArtifactStore
from ..llm.budget import BudgetExhausted, budget_from_settings
from ..store.db import Store
from ..workers.jobs import is_final_attempt
from .extractor import (
    ExtractedFile,
    ExtractionError,
    extract_archive,
)
from .rules import (
    Finding,
    ScannedText,
    UninspectedItem,
    completeness_from_uninspected,
    risk_from_findings,
    run_static_rules,
)

logger = logging.getLogger("agentcenter.services.scanner")

JOB_KIND = "asset_scan"
"""jobs 큐 kind — POST /scans가 만드는 스캔 job의 종류.

payload는 jobs 컬럼(resource_id=asset_version_id, organization_id)에
담긴다 — jobs 테이블에 payload 컬럼이 없으므로 scan_reports.job_id가
report→job 방향 링크, job.resource_id는 스캔 대상 자산 버전이다.
scan_report↔job 양방향 해석은 _find_scan_report가 담당한다."""

# 스캔 finding 상한 — 폭탄 입력이 findings JSON을 부풀리지 못하게 한다.
_MAX_FINDINGS = 50
# 단일 파일 스캔 텍스트 상한 — analysis_max_doc_bytes와 별도의 방어선.
_MAX_FILE_SCAN_BYTES = 4 * 1024 * 1024
# 로컬 수집기(ac-skills/inspection.rs MAX_SECONDS)와 동일한 스캔 예산.
LOCAL_MAX_SECONDS = 20.0
# 로컬 수집기(connector/skill_inspection.py)와 같은 severity 순위 —
# 미지 severity는 .get(-1) 폴백으로 맨 뒤로 간다.
_SEVERITY_RANK = {"critical": 3, "high": 2, "medium": 1, "low": 0}


class ScanDataError(Exception):
    """스캔 입력 데이터 결함 — reason이 scan_reports.uninspected.reason과
    로그 코드다. job 재시도로 해결되지 않는 도메인 실패(재시도해도 같은
    결과)라 handle_job은 이를 failed 상태로 기록하고 정상 반환한다."""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


@dataclass
class ScanOutcomeData:
    """execute_scan의 반환 — scan_reports 갱신 필드 그대로."""

    status: str  # completed | failed | timed_out
    risk: str
    completeness: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    uninspected: list[dict[str, Any]] = field(default_factory=list)
    # finding_count는 cap 이전 전체 개수 — findings는 상한으로 잘린 목록이다
    # (로컬 수집기 inspection JSON과 같은 의미).
    finding_count: int = 0
    findings_truncated: bool = False


def _artifact_filename(version: dict[str, Any], ref: dict[str, Any]) -> str:
    """아카이브 형식 판별용 파일명 — source_ref URL 경로 → media_type 폴백."""
    source_ref = str(version.get("source_ref") or "")
    name = ""
    if source_ref:
        try:
            name = Path(urlsplit(source_ref).path).name
        except ValueError:
            name = ""
        if not name and "/" not in source_ref and "\\" not in source_ref:
            # URL이 아닌 ref("owner/repo@sha", "v1.2.3") — 마지막 세그먼트.
            name = source_ref.rsplit("/", 1)[-1].split("@", 1)[0]
    if not name:
        media = str(ref.get("media_type") or "").lower()
        name = {
            "application/zip": "asset.zip",
            "application/x-zip-compressed": "asset.zip",
            "application/x-tar": "asset.tar",
            "application/gzip": "asset.tar.gz",
            "application/x-tar-gz": "asset.tar.gz",
            "application/x-gtar": "asset.tar.gz",
        }.get(media, "")
    return name or "asset.bin"


def _extract_with_fallback(data: bytes, filename: str) -> tuple[list[ExtractedFile] | None, str]:
    """형식 불명 아카이브 재시도 — 후보 확장자로 extract_archive를 시도.

    반환: (files, "") 성공 / (None, reason) 실패. reason은
    ExtractionError.reason 또는 "unsupported_format"."""
    candidates = [filename]
    for fallback in ("asset.zip", "asset.tar.gz", "asset.tar"):
        if fallback not in candidates:
            candidates.append(fallback)
    first_error = ""
    saw_unsupported = False
    for cand in candidates:
        try:
            return extract_archive(data, cand), ""
        except ExtractionError as e:
            if e.reason == "unsupported_format":
                saw_unsupported = True
                continue
            if not first_error:
                first_error = e.reason
    if first_error and not saw_unsupported:
        return None, first_error
    # 실제 파일명이 아카이브가 아니고 합성 후보도 전부 실패하면 "형식 불명"
    # 이다 — 텍스트 단일 파일은 호출부가 _maybe_single_text로 판별한다.
    return None, "unsupported_format" if saw_unsupported else "corrupt"


def _decode_file(f: ExtractedFile) -> tuple[str, bool]:
    """파일 bytes → 텍스트. 바이너리(NUL·디코딩 실패율 높음)는 스캔 제외.

    반환: (text, readable). readable=False면 호출부가 uninspected로 기록."""
    content = f.content
    if not content:
        return "", True
    head = content[:8192]
    if b"\x00" in head:
        return "", False
    try:
        return content.decode("utf-8"), True
    except UnicodeDecodeError:
        # utf-8 실패 — 손실 치환으로 규칙 매칭은 시도하되 근거 품질이
        # 낮으므로 호출부가 판단할 수 있게 텍스트는 반환한다.
        return content.decode("utf-8", errors="replace"), True


@dataclass
class _LoadResult:
    """_load_scan_inputs 반환 — fatal이 있으면 스캔 불가(failed)."""

    inputs: list[ScannedText] = field(default_factory=list)
    uninspected: list[UninspectedItem] = field(default_factory=list)
    fatal: str = ""
    timed_out: bool = False


def _load_scan_inputs(
    store: Store,
    settings: Any,
    *,
    organization_id: str,
    version: dict[str, Any],
) -> _LoadResult:
    """아티팩트 로드→해제→디코딩까지 스캔 입력 구성(메타 필드는 호출부)."""
    result = _LoadResult()
    uninspected = result.uninspected
    started = time.monotonic()
    limits = budget_from_settings(settings).limits

    # ---- artifact_ref → blob ----
    ref_id = str(version.get("artifact_ref_id") or "")
    if not ref_id:
        result.fatal = "artifact_missing"
        return result
    ref = store.get_artifact_ref(ref_id)
    if (
        ref is None
        or str(ref.get("organization_id") or "") != organization_id
        or ref.get("deleted_at")
    ):
        result.fatal = "artifact_missing"
        return result
    storage_key = str(ref.get("storage_key") or "")
    # DB-스토리지 해시 결합 확인 — 라우터(artifacts.py)와 같은 방어.
    if storage_key.rsplit("/", 1)[-1] != str(ref.get("sha256") or ""):
        result.fatal = "artifact_integrity"
        return result
    try:
        astore = LocalArtifactStore(
            Path(getattr(settings, "artifact_root", None) or "data/artifacts")
        )
        data = astore.read(organization_id, storage_key)
    except ArtifactNotFound:
        result.fatal = "artifact_unavailable"
        return result
    except ArtifactDenied:
        # 조직/경로 거부 — 존재를 드러내지 않고 실패로 기록.
        logger.warning("scan artifact read denied org=%s ref=%s", organization_id, ref_id)
        result.fatal = "artifact_unavailable"
        return result
    except ArtifactIntegrityError:
        result.fatal = "artifact_integrity"
        return result

    # content_hash 결합 — asset_version.content_hash와 artifact sha256이
    # 다르면 스캔 대상이 등록 시점과 다른 것(드리프트). 실패가 아니라
    # 미검사 항목으로 보존한다(04 §6 "해시 불일치 … 보존").
    version_hash = str(version.get("content_hash") or "")
    artifact_hash = str(ref.get("sha256") or "")
    if version_hash and artifact_hash and version_hash != artifact_hash:
        uninspected.append(
            UninspectedItem(
                reason="hash_mismatch",
                path="asset_version",
                detail="asset_version.content_hash differs from artifact sha256",
            )
        )

    # ---- 안전 추출(메모리) ----
    filename = _artifact_filename(version, ref)
    files, reason = _extract_with_fallback(data, filename)
    if files is None:
        if reason == "unsupported_format":
            # 단일 파일 자산 가능성 — 텍스트 계열이면 1개 입력으로 스캔.
            # 파일 루프와 같은 상한을 먼저 적용한다(초과 입력은 디코딩·스캔 금지).
            if len(data) > _MAX_FILE_SCAN_BYTES:
                uninspected.append(
                    UninspectedItem(
                        reason="oversized_file",
                        path=filename,
                        detail=f"file exceeds per-file scan cap {_MAX_FILE_SCAN_BYTES}B",
                    )
                )
                return result
            text = _maybe_single_text(data, filename, ref)
            if text is not None:
                size = len(text.encode("utf-8", errors="replace"))
                max_doc = int(getattr(limits, "max_doc_bytes", 4 * 1024 * 1024))
                if size > max_doc:
                    uninspected.append(
                        UninspectedItem(
                            reason="analysis_gap",
                            path="",
                            detail="scanned text bytes exceed analysis_max_doc_bytes",
                        )
                    )
                    return result
                result.inputs.append(ScannedText(path=filename or "asset", text=text))
                return result
            uninspected.append(
                UninspectedItem(
                    reason="unsupported_format",
                    path=filename,
                    detail="artifact is not a supported archive and not textual",
                )
            )
            return result
        result.fatal = "extraction_failed"
        return result

    # Imported subtree packages must be scanned at the same scope as installation.
    from .conflict_rules import manifest_of
    from .skill_package import package_snapshot
    from .skill_selection import select_files

    manifest = manifest_of(version)
    provenance = manifest.get("provenance")
    if isinstance(provenance, dict) and "selected_skill_path" in provenance:
        try:
            files, _ = select_files(files, provenance["selected_skill_path"])
            if package_snapshot(files) != manifest.get("skill_package"):
                result.fatal = "artifact_integrity"
                return result
        except (ExtractionError, ValueError, TypeError):
            result.fatal = "extraction_failed"
            return result

    # ---- 파일별 디코딩 + 한도 적용 ----
    inputs = result.inputs
    scanned_bytes = 0
    timed_out = False
    max_files = int(getattr(limits, "max_files", 2000))
    max_doc = int(getattr(limits, "max_doc_bytes", 4 * 1024 * 1024))
    max_seconds = float(getattr(limits, "max_seconds", 300.0))
    total = len(files)
    considered = files[:max_files]
    if total > max_files:
        uninspected.append(
            UninspectedItem(
                reason="analysis_gap",
                path="",
                detail=f"file count {total} exceeds scan limit {max_files}",
            )
        )
    gap_marked = False
    for f in considered:
        if time.monotonic() - started >= max_seconds:
            timed_out = True
            break
        if len(f.content) > _MAX_FILE_SCAN_BYTES:
            uninspected.append(
                UninspectedItem(
                    reason="oversized_file",
                    path=f.path,
                    detail=f"file exceeds per-file scan cap {_MAX_FILE_SCAN_BYTES}B",
                )
            )
            continue
        text, readable = _decode_file(f)
        if not readable:
            uninspected.append(
                UninspectedItem(
                    reason="unreadable_file",
                    path=f.path,
                    detail="binary or undecodable content skipped",
                )
            )
            continue
        if not text.strip():
            continue
        size = len(text.encode("utf-8", errors="replace"))
        if scanned_bytes + size > max_doc:
            if not gap_marked:
                uninspected.append(
                    UninspectedItem(
                        reason="analysis_gap",
                        path="",
                        detail="scanned text bytes exceed analysis_max_doc_bytes",
                    )
                )
                gap_marked = True
            continue
        scanned_bytes += size
        inputs.append(ScannedText(path=f.path, text=text))

    # 시간 초과 — 호출부가 timed_out 상태로 기록한다.
    result.timed_out = timed_out
    if timed_out:
        uninspected.append(
            UninspectedItem(
                reason="analysis_gap",
                path="",
                detail="scan aborted: analysis_max_seconds exceeded",
            )
        )
    return result


def _maybe_single_text(data: bytes, filename: str, ref: dict[str, Any]) -> str | None:
    """비아카이브 자산이 텍스트 단일 파일이면 디코딩 텍스트 반환."""
    name = (filename or "").lower()
    media = str(ref.get("media_type") or "").lower()
    textual_ext = name.endswith(
        (".md", ".txt", ".markdown", ".rst", ".json", ".yaml", ".yml", ".toml", ".py", ".js", ".sh")
    )
    if not (textual_ext or media.startswith("text/")):
        return None
    if b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def execute_scan(
    store: Store,
    settings: Any,
    *,
    organization_id: str,
    version: dict[str, Any],
) -> ScanOutcomeData:
    """자산 버전 1건의 정적 위험 검사 — scan_reports 갱신 필드 반환.

    실패 경로(failed/timed_out)도 예외가 아니라 ScanOutcomeData로
    표현한다 — 스캔 실패 자체가 도메인 결과이므로 job은 completed로
    끝내고 report.status가 실패를 담는다(04 §6 실패 행 보존)."""
    loaded = _load_scan_inputs(store, settings, organization_id=organization_id, version=version)
    uninspected = loaded.uninspected
    if loaded.fatal:
        return ScanOutcomeData(
            status="failed",
            risk="unknown",
            completeness="unknown",
            findings=[],
            uninspected=[
                *[u.to_dict() for u in uninspected],
                UninspectedItem(reason=loaded.fatal, path="asset_version").to_dict(),
            ],
        )

    # 로컬 수집기(ac-skills inspection)와 동일한 입력만 스캔한다.
    # asset_version의 manifest·permissions·dependencies 메타 의사파일과
    # permission 구조 finding은 로컬에 대응 입력이 없어 같은 스킬의 결과를
    # 갈라놓는다 — 두 경로가 같은 finding 집합을 내도록 제거한다.
    all_inputs = loaded.inputs

    # 로컬 수집기(ac-skills MAX_SECONDS=20)와 같은 예산 — 같은 입력이 한쪽만
    # timed_out되는 것을 막는다. 설정값이 더 낮으면 그대로 따른다.
    max_seconds = min(float(budget_from_settings(settings).limits.max_seconds), LOCAL_MAX_SECONDS)
    started = time.monotonic()
    deadline = started + max_seconds
    timed_out = loaded.timed_out
    outcome_findings: list[Finding] = []
    # 입력 로드 단계에서 이미 시간 초과면 규칙 실행을 생략한다 —
    # 부분 입력으로 timed_out을 기록하는 것이 추가 스캔보다 안전하다.
    for scanned in [] if timed_out else all_inputs:
        if time.monotonic() >= deadline:
            timed_out = True
            break
        # 파일 단위로 규칙을 돌려 시간 초과 시 부분 결과를 보존한다.
        # deadline을 넘겨 단일 파일 내부에서도 조기에 멈춘다.
        partial = run_static_rules([scanned], deadline=deadline)
        outcome_findings.extend(partial.findings)
        uninspected.extend(partial.uninspected)
        if partial.timed_out:
            timed_out = True
            break
        # finding cap은 스캔 중단 사유가 아니다 — 모든 파일을 스캔해
        # 전체 finding_count를 보존하고, 저장은 정렬 후 상위 N건으로 자른다
        # (로컬 수집기 ac-skills와 같은 기준).

    # 로컬 수집기(connector/skill_inspection.py, ac-skills/inspection.rs)와
    # 같은 정렬 — severity 내림차순, path, start_line, rule_id.
    outcome_findings.sort(
        key=lambda f: (-_SEVERITY_RANK.get(f.severity, -1), f.path, f.start_line, f.rule_id)
    )
    total_count = len(outcome_findings)
    truncated = total_count > _MAX_FINDINGS
    # truncation은 uninspected(analysis_gap)가 아니다 — 모든 파일을 스캔했으므로
    # 분석 누락이 없고, 로컬 수집기처럼 findings_truncated 플래그로만 표시한다.

    if timed_out:
        return ScanOutcomeData(
            status="timed_out",
            risk="unknown",
            completeness="unknown",
            findings=[f.to_dict() for f in outcome_findings[:_MAX_FINDINGS]],
            uninspected=[
                *[u.to_dict() for u in uninspected],
                UninspectedItem(
                    reason="analysis_gap", path="", detail="scan exceeded analysis_max_seconds"
                ).to_dict(),
            ],
            finding_count=total_count,
            findings_truncated=truncated,
        )

    # risk는 cap 이전 전체 findings 기준 — 잘린 나머지에 더 높은 severity가
    # 있을 수 있으므로 잘린 목록으로 계산하면 위험을 과소평가한다
    # (로컬 수집기와 같은 기준).
    risk = risk_from_findings(outcome_findings)
    completeness = completeness_from_uninspected(uninspected)
    return ScanOutcomeData(
        status="completed",
        risk=risk,
        completeness=completeness,
        findings=[f.to_dict() for f in outcome_findings[:_MAX_FINDINGS]],
        uninspected=[u.to_dict() for u in uninspected],
        finding_count=total_count,
        findings_truncated=truncated,
    )


# ---------------------------------------------------------------------------
# 정책 — 자동 적용 차단 판정 (UT-013) · 해시/규칙 결합 (UT-014)
# ---------------------------------------------------------------------------

# 자동 적용을 허용하는 risk — low만. medium 이상은 사람 검토가 필요하고
# unknown/failed/timed_out/partial은 절대 안전으로 변환하지 않는다
# (04 §6, constitution III). 위험 수준별 예외 승인은 별도 승인 원장
# (M3)에서 다루며 여기서 임의 우회 경로를 만들지 않는다.
_AUTO_APPLY_RISKS = frozenset({"low"})


def is_auto_apply_safe(report: dict[str, Any]) -> bool:
    """scan_reports 행이 자동 적용(approved 없이 apply) 가능한지 판정.

    조건: status=completed AND completeness=complete AND
    risk∈{low}. completed여도 partial·unknown completeness나
    medium+ risk·unknown risk는 차단 — "완료됐어도 partial·unknown이면
    적용 차단"(06_API §3, 07_DB §5)."""
    return (
        str(report.get("status") or "") == "completed"
        and str(report.get("completeness") or "") == "complete"
        and str(report.get("risk") or "") in _AUTO_APPLY_RISKS
    )


def scan_report_matches(report: dict[str, Any], *, content_hash: str, rule_version: str) -> bool:
    """기존 scan 결과를 현재 입력(content_hash·규칙 버전)에 재사용 가능한지.

    UT-014: 해시·규칙이 다르면 기존 결과 재사용 금지 — 재검사 필요.
    status가 completed가 아니면(failed/timed_out/queued/running) 결과가
    없으므로 재사용 불가로 본다."""
    if str(report.get("status") or "") != "completed":
        return False
    return (
        str(report.get("content_hash") or "") == content_hash
        and str(report.get("rule_version") or "") == rule_version
    )


# ---------------------------------------------------------------------------
# job 핸들러 — workers/jobs.py 자기등록
# ---------------------------------------------------------------------------


def _find_scan_report(store: Store, job: dict[str, Any]) -> dict[str, Any] | None:
    """claimed job → scan_reports 행 해석.

    report.job_id가 생성 시점에 기록되므로 job_id로 직접 조회한다 —
    예전에는 버전별 최대 1000건을 나열해 Python에서 job_id를 대조했다.
    resource_id가 실수로 scan_id인 경우(수동 enqueue 등)도 호환한다."""
    job_id = str(job.get("id") or "")
    org_id = str(job.get("organization_id") or "")
    resource_id = str(job.get("resource_id") or "")
    if org_id and job_id:
        row = store.get_scan_report_by_job(org_id, job_id)
        if row is not None:
            return row
    # resource_id가 scan_id였던 경우(수동 enqueue 등) 폴백.
    if resource_id:
        direct = store.get_scan_report(resource_id)
        if direct is not None and (
            not org_id or str(direct.get("organization_id") or "") == org_id
        ):
            return direct
    return None


def handle_job(store: Store, settings: Any, job: dict[str, Any]) -> None:
    """kind='asset_scan' 핸들러 — scan_reports 상태 머신 구동.

    queued → running → completed/failed/timed_out. 스캔 도메인 실패
    (입력 결함·비완전)는 report.status로 기록하고 정상 반환 — job 재시도로
    해결되지 않기 때문. 예상 못한 예외만 던져 dispatcher 재시도/failed에
    맡긴다."""
    report = _find_scan_report(store, job)
    if report is None:
        # report 없는 job은 영구 재시도해도 소용없다 — 명시 실패.
        raise ValueError(f"scan report not found for job {job.get('id')}")
    scan_id = str(report["id"])
    org_id = str(report.get("organization_id") or "")
    version_id = str(report.get("asset_version_id") or "")

    store.update_scan_report(scan_id, status="running")
    version = store.get_asset_version(version_id)
    if version is None:
        store.update_scan_report(
            scan_id,
            status="failed",
            risk="unknown",
            completeness="unknown",
            uninspected=[
                UninspectedItem(reason="artifact_missing", path="asset_version").to_dict()
            ],
        )
        return

    try:
        outcome = execute_scan(store, settings, organization_id=org_id, version=version)
    except ScanDataError as e:
        logger.warning("scan %s failed reason=%s", scan_id, e.reason)
        store.update_scan_report(
            scan_id,
            status="failed",
            risk="unknown",
            completeness="unknown",
            uninspected=[UninspectedItem(reason=e.reason).to_dict()],
        )
        return
    except BudgetExhausted as e:
        # 예산 한도 — 시간 초과는 timed_out, 그 외는 failed로 보존(UT-032).
        status = "timed_out" if e.reason == "seconds" else "failed"
        logger.warning("scan %s budget exhausted reason=%s", scan_id, e.reason)
        store.update_scan_report(
            scan_id,
            status=status,
            risk="unknown",
            completeness="unknown",
            uninspected=[
                UninspectedItem(reason="analysis_gap", detail=f"budget:{e.reason}").to_dict()
            ],
        )
        return
    except Exception:
        # 예상 못한 예외 — 재시도 여지가 있으면 report를 running으로 두고
        # dispatcher 재시에 맡긴다. 마지막 시도면 report가 running으로
        # 영구 방치되지 않게 failed로 기록한 뒤 재발생시킨다.
        if is_final_attempt(job):
            try:
                store.update_scan_report(
                    scan_id,
                    status="failed",
                    risk="unknown",
                    completeness="unknown",
                    uninspected=[
                        UninspectedItem(reason="analysis_gap", detail="unexpected_error").to_dict()
                    ],
                )
            except Exception:
                logger.warning("scan %s final-failure mark failed", scan_id, exc_info=True)
        raise

    store.update_scan_report(
        scan_id,
        status=outcome.status,
        risk=outcome.risk,
        completeness=outcome.completeness,
        findings=outcome.findings,
        uninspected=outcome.uninspected,
        finding_count=outcome.finding_count,
        findings_truncated=outcome.findings_truncated,
    )
    logger.info(
        "scan %s finished status=%s risk=%s completeness=%s findings=%d uninspected=%d",
        scan_id,
        outcome.status,
        outcome.risk,
        outcome.completeness,
        len(outcome.findings),
        len(outcome.uninspected),
    )


# 모듈 import 시 자기등록 — workers/jobs.py의 ensure_domain_handlers_
# registered가 이 모듈을 lazy import하면 kind='asset_scan'이 활성화된다.
from ..workers.jobs import register_handler  # noqa: E402

register_handler(JOB_KIND, handle_job)
