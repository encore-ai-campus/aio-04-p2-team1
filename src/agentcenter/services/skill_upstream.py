"""skill-integrity-v2 — 수동 설치 스킬의 상류(upstream) 무결성 검증.

docs/skill-integrity-v2.json이 유일한 계약 기준이다:

- 커넥터가 보고하는 git 증거(remote url·HEAD commit·repo subpath)를
  정규화해 skills.upstream_json에 보관하고, github.com 증거는
  skill_upstream_digests 캐시에 pending으로 적재한다.
- 검증 job(skill_upstream_verify)은 (org,repo,commit)당 아카이브 1회만
  fetch해 모든 pending subpath의 skill-package-content-v1 digest를 계산한다.
  카탈로그 Asset/artifact/scan report를 만들지 않는 읽기 전용 파이프라인이다.
- fetch는 catalog과 같은 allowlist/SSRF 방어(fetcher)와 같은 50MB 상한을
  쓴다 — 상한 초과 저장소는 지원하지 않는다(제품 결정).
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from ..store.db import Store
from ..workers.jobs import register_handler
from . import extractor
from .extractor import ExtractionError, _check_relpath
from .fetcher import FetchError, fetch_url
from .skill_package import package_snapshot
from .skill_selection import select_files

logger = logging.getLogger("agentcenter.services.skill_upstream")

CONTRACT = "skill-integrity-v2"
EVIDENCE_FORMAT = "git-metadata-v1"
JOB_KIND = "skill_upstream_verify"
# failed 캐시의 negative TTL — 이 시간이 지나면 다시 pending으로 돌아간다.
# push되지 않은 로컬 커밋이 나중에 push되는 경우를 흡수한다.
NEGATIVE_CACHE_TTL_HOURS = 24
# 조직당 rolling 24h 검증 job 상한 — 커넥터가 대량의 가짜 증거를 올려
# 서버가 아카이브 fetch를 폭발적으로 하지 못하게 하는 남용 상한.
VERIFY_JOBS_DAILY_MAX = 100
# job 1건이 처리하는 subpath 상한 — 한 저장소의 스킬 수는 보통 수십 이하.
_MAX_SUBPATHS_PER_JOB = 500
# 크래시된 워커가 남긴 pending을 회수하는 sweep의 staleness 기준.
PENDING_SWEEP_STALE_SECONDS = 3600

_REMOTE_URL_MAX = 2048
_SUBPATH_MAX = 512
_HOST_RE = re.compile(r"[a-z0-9][a-z0-9.-]*\.[a-z0-9.-]+")
_SEGMENT_RE = re.compile(r"[A-Za-z0-9_.-]+")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# scp-like SSH: [user@]host:path — user는 자격증명이 아니라 ssh 계정명.
_SCP_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+@)?([A-Za-z0-9][A-Za-z0-9.-]*):(\S+)$")

SUPPORTED_HOSTS = frozenset({"github.com"})


# ---- 원격 URL 정규화 -------------------------------------------------------


def _valid_host(host: str) -> bool:
    return bool(host) and len(host) <= 253 and bool(_HOST_RE.fullmatch(host))


def _repo_path_parts(path: str) -> tuple[str, str] | None:
    """clone URL의 path 부분 → (owner, repo) 정확히 2세그먼트, 아니면 None."""
    p = path.strip().strip("/")
    if p.endswith(".git"):
        p = p[: -len(".git")].rstrip("/")
    parts = p.split("/")
    if len(parts) != 2:
        return None
    owner, repo = parts
    if not (_SEGMENT_RE.fullmatch(owner) and _SEGMENT_RE.fullmatch(repo)):
        return None
    if owner in (".", "..") or repo in (".", ".."):
        return None
    return owner, repo


def parse_remote_url(url: Any) -> tuple[str, str] | None:
    """clone URL → (host, owner/repo 소문자 정규형). 해석 불가·userinfo는 None.

    지원 형태: https/http/ssh/git 스킴 URL과 scp-like(user@host:path).
    userinfo(사용자명·비밀번호)가 있으면 전체를 거부한다 — 자격증명은
    파이프라인의 어느 단계에도 들어가지 않는다(scp-like의 ssh 계정명은
    자격증명이 아니므로 허용). 로컬 경로·file://·단일 세그먼트는 상류가
    아니므로 None."""
    from urllib.parse import urlsplit

    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text or len(text) > _REMOTE_URL_MAX or any(ord(c) < 32 for c in text):
        return None
    host = ""
    path = ""
    if "://" in text:
        try:
            parts = urlsplit(text)
        except ValueError:
            return None
        scheme = parts.scheme.lower()
        if scheme not in ("https", "http", "ssh", "git"):
            return None
        # 비밀번호는 어떤 스킴에서도 자격증명 — 즉시 거부. 사용자명만 있는
        # 경우는 ssh 계정명(git 등)일 수 있어 ssh에서만 허용한다 —
        # https/git의 사용자명은 토큰 유입 경로가 될 수 있어 거부한다.
        if parts.password is not None:
            return None
        if parts.username is not None and scheme != "ssh":
            return None
        host = (parts.hostname or "").lower().rstrip(".")
        path = parts.path
        if parts.query or parts.fragment:
            return None
    else:
        m = _SCP_RE.match(text)
        if not m:
            return None
        host = m.group(1).lower().rstrip(".")
        path = m.group(2)
    if not _valid_host(host):
        return None
    repo_parts = _repo_path_parts(path)
    if repo_parts is None:
        return None
    owner, repo = repo_parts
    return host, f"{owner}/{repo}".lower()


def _valid_subpath(subpath: Any) -> bool:
    """repo 내 스킬 경로 — '.'(루트) 또는 validate_selection과 같은 규칙."""
    if not isinstance(subpath, str) or not subpath or len(subpath) > _SUBPATH_MAX:
        return False
    if subpath == ".":
        return True
    try:
        if _check_relpath(subpath, max_depth=32) != subpath:
            return False
        for part in subpath.split("/"):
            _check_relpath(part, max_depth=1)
            if ":" in part or part.endswith((".", " ")) or any(ord(c) < 32 for c in part):
                return False
    except ExtractionError:
        return False
    return True


def normalize_upstream_evidence(raw: Any) -> dict[str, Any] | None:
    """sync payload의 upstream 객체 검증·정규화 — 불량이면 None(버림).

    반환 dict는 skills.upstream_json에 저장되는 화이트리스트 형태다:
    evidence/remote_url/host/repo/commit/subpath만 남고 그 외 키는 버린다."""
    if not isinstance(raw, dict):
        return None
    if raw.get("evidence") != EVIDENCE_FORMAT:
        return None
    commit = raw.get("commit")
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
        return None
    subpath = raw.get("subpath")
    if not _valid_subpath(subpath):
        return None
    parsed = parse_remote_url(raw.get("remote_url"))
    if parsed is None:
        return None
    host, repo = parsed
    return {
        "evidence": EVIDENCE_FORMAT,
        "remote_url": str(raw.get("remote_url") or "").strip()[:_REMOTE_URL_MAX],
        "host": host,
        "repo": repo,
        "commit": commit,
        "subpath": subpath,
    }


# ---- 증거 적재 + 검증 큐잉 ---------------------------------------------------


def _failed_entry_stale(updated_at: Any) -> bool:
    try:
        ts = datetime.fromisoformat(str(updated_at))
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return datetime.now(UTC) - ts > timedelta(hours=NEGATIVE_CACHE_TTL_HOURS)


def record_upstream_evidence(
    store: Store, organization_id: str, rows: list[dict[str, Any]]
) -> int:
    """정규화된 스킬 행의 github.com 증거를 검증 캐시에 pending으로 적재.

    반환: 새로 pending이 된 행 수. verified 행은 절대 덮지 않고(불변),
    failed 행은 negative-cache TTL이 지났을 때만 pending으로 되돌린다.
    지원하지 않는 호스트(github.com 외)는 캐시에 싣지 않는다 — API의
    unsupported_host 판정은 증거의 host만으로 충분하다."""
    recorded = 0
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        ev = row.get("upstream") if isinstance(row, dict) else None
        if not isinstance(ev, dict) or ev.get("host") not in SUPPORTED_HOSTS:
            continue
        key = (str(ev["repo"]), str(ev["commit"]), str(ev["subpath"]))
        if key in seen:
            continue
        seen.add(key)
        existing = store.upsert_upstream_digest_pending(organization_id, *key)
        if existing is None:
            continue
        if existing.get("state") == "failed" and _failed_entry_stale(existing.get("updated_at")):
            store.requeue_upstream_digest(organization_id, *key)
            recorded += 1
        elif existing.get("state") == "pending":
            recorded += 1
    return recorded


def _daily_budget() -> int:
    raw = os.environ.get("AGENTCENTER_UPSTREAM_VERIFY_JOBS_DAILY", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return VERIFY_JOBS_DAILY_MAX


def enqueue_pending_verifications(
    store: Store, organization_id: str, *, limit: int = 10
) -> list[dict[str, Any]]:
    """pending 그룹마다 검증 job을 1건씩 큐잉 — 활성 job 중복·일일 예산 제한.

    멱등: 같은 (org,repo,commit)의 활성 job이 있으면 건너뛴다. 동시 큐잉
    경합으로 중복 job이 생겨도 handler가 pending 행을 먼저 확인하므로
    두 번째 job은 fetch 없이 즉시 종료한다(비용 없음)."""
    groups = store.list_pending_upstream_groups(organization_id, limit=limit)
    if not groups:
        return []
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    budget = _daily_budget()
    used = store.count_jobs_since(JOB_KIND, organization_id, since)
    created: list[dict[str, Any]] = []
    for group in groups:
        if used + len(created) >= budget:
            logger.info(
                "upstream verification budget exhausted org=%s (%d/%d in 24h)",
                organization_id, used, budget,
            )
            break
        resource = json.dumps(
            {"org": group["organization_id"], "repo": group["repo"], "commit": group["commit"]},
            sort_keys=True,
        )
        if store.active_job_exists(JOB_KIND, resource):
            continue
        created.append(
            store.create_job(JOB_KIND, organization_id=organization_id, resource_id=resource)
        )
    return created


def sweep_stale_pending(store: Store, *, limit: int = 10) -> list[dict[str, Any]]:
    """crash된 워커 잔여 pending 회수 — 오래된 pending 그룹을 재큐잉.

    worker daemon이 주기적으로 호출한다. handler가 fetch/extract 오류를
    failed로 기록하므로 pending에 오래 남는 것은 worker crash뿐이다."""
    stale_before = (
        datetime.now(UTC) - timedelta(seconds=PENDING_SWEEP_STALE_SECONDS)
    ).isoformat()
    enqueued: list[dict[str, Any]] = []
    for group in store.list_pending_upstream_groups(stale_before=stale_before, limit=limit):
        enqueued.extend(
            enqueue_pending_verifications(store, group["organization_id"], limit=limit)
        )
    return enqueued


# ---- 검증 job handler -------------------------------------------------------


def _fail_entries(
    store: Store, organization_id: str, entries: list[dict[str, Any]], failure: str
) -> None:
    for entry in entries:
        store.complete_upstream_digest(
            organization_id,
            str(entry["repo"]),
            str(entry["commit_sha"]),
            str(entry["subpath"]),
            state="failed",
            failure=failure,
        )


def handle_upstream_verify_job(
    store: Store, settings: Any, job: dict[str, Any], fetch_fn: Any = None
) -> None:
    """(org,repo,commit)의 pending subpath 전부를 아카이브 1회 fetch로 검증.

    fetch/extract 실패는 해당 그룹 전체를 failed로 기록하고 정상 반환한다
    — dispatcher 재시도를 태우지 않는다(negative-cache TTL이 재시도 정책).
    카탈로그 자산·artifact는 만들지 않는다(읽기 전용)."""
    try:
        resource = json.loads(str(job.get("resource_id") or "{}"))
        organization_id = str(resource["org"])
        repo = str(resource["repo"])
        commit = str(resource["commit"])
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"invalid {JOB_KIND} resource_id") from e
    entries = store.list_pending_upstream_entries(
        organization_id, repo, commit, limit=_MAX_SUBPATHS_PER_JOB
    )
    if not entries:
        return
    from .catalog.policy import allowed_hosts

    url = f"https://github.com/{repo}/archive/{commit}.zip"
    hosts = allowed_hosts(store, settings, organization_id)
    max_bytes = int(getattr(settings, "asset_fetch_max_bytes", 50 * 1024 * 1024))
    timeout = float(getattr(settings, "asset_fetch_timeout_seconds", 30.0))
    fetch = fetch_fn or fetch_url
    try:
        result = fetch(url, allowlist_hosts=hosts, max_bytes=max_bytes, timeout=timeout)
    except FetchError as e:
        logger.info(
            "upstream verify fetch failed org=%s repo=%s commit=%s reason=%s",
            organization_id, repo, commit[:12], e.reason,
        )
        _fail_entries(store, organization_id, entries, e.reason)
        return
    except Exception as e:  # noqa: BLE001 - 네트워크 경계의 비규격 예외도 도메인 실패로 수렴
        logger.warning(
            "upstream verify fetch error org=%s repo=%s: %s",
            organization_id,
            repo,
            type(e).__name__,
        )
        _fail_entries(store, organization_id, entries, "fetch_failed")
        return

    data: bytes = result.data
    try:
        files = extractor.extract_archive(data, f"{commit}.zip")
    except ExtractionError as e:
        logger.info(
            "upstream verify extraction failed org=%s repo=%s commit=%s reason=%s",
            organization_id, repo, commit[:12], e.reason,
        )
        _fail_entries(store, organization_id, entries, f"extraction_{e.reason}")
        return

    for entry in entries:
        subpath = str(entry["subpath"])
        try:
            selected, _root = select_files(files, subpath)
            snapshot = package_snapshot(selected)
        except ExtractionError:
            # subpath에 SKILL.md가 없거나(export-ignore·로컬 추가) 패키지가
            # 병리적(대소문자 충돌 등)이면 검증 가능한 상류 패키지가 없다.
            store.complete_upstream_digest(
                organization_id, repo, commit, subpath, state="no_skill"
            )
            continue
        store.complete_upstream_digest(
            organization_id,
            repo,
            commit,
            subpath,
            state="verified",
            package_sha256=str(snapshot["package_sha256"]),
        )
    logger.info(
        "upstream verify done org=%s repo=%s commit=%s entries=%d",
        organization_id, repo, commit[:12], len(entries),
    )


# ---- GET /skills 파생 필드 ---------------------------------------------------

_UPSTREAM_STATES = (
    "matches",
    "diverged",
    "no_upstream_skill",
    "pending",
    "failed",
    "unsupported_host",
    "no_local_digest",
    "no_evidence",
)


def _upstream_block(
    evidence: dict[str, Any] | None,
    cache: dict[tuple[str, str, str], dict[str, Any]],
    local_digest: str,
) -> dict[str, Any]:
    """스킬 1행의 상류 차원 판정 — 계약의 state enum만 만든다."""
    if not evidence:
        return {"state": "no_evidence"}
    block: dict[str, Any] = {
        "state": "",
        "evidence": evidence.get("evidence"),
        "host": evidence.get("host"),
        "repo": evidence.get("repo"),
        "commit": evidence.get("commit"),
        "subpath": evidence.get("subpath"),
    }
    if evidence.get("host") not in SUPPORTED_HOSTS:
        block["state"] = "unsupported_host"
        return block
    if not local_digest:
        # 로컬 digest가 없으면 비교 자체가 불가 — 상류 fetch도 무의미하다.
        block["state"] = "no_local_digest"
        return block
    key = (str(evidence["repo"]), str(evidence["commit"]), str(evidence["subpath"]))
    row = cache.get(key)
    if row is None or row.get("state") == "pending":
        block["state"] = "pending"
        return block
    state = str(row.get("state") or "")
    if state == "verified":
        block["verified_at"] = row.get("verified_at")
        upstream_digest = str(row.get("package_sha256") or "")
        block["state"] = (
            "matches" if upstream_digest and upstream_digest == local_digest else "diverged"
        )
        return block
    if state == "no_skill":
        block["verified_at"] = row.get("verified_at")
        block["state"] = "no_upstream_skill"
        return block
    block["state"] = "failed"
    block["failure"] = str(row.get("failure") or "")
    return block


def finalize_integrity(
    catalog: dict[str, Any], upstream_block: dict[str, Any]
) -> dict[str, Any]:
    """카탈로그 차원(v1) + 상류 차원(v2) → 최종 integrity. 우선순위는 계약대로:

    matches_catalog > matches_upstream > diverged_upstream > modified > no_reference."""
    catalog_state = str(catalog.get("state") or "no_reference")
    upstream_state = str(upstream_block.get("state") or "no_evidence")
    if catalog_state == "matches_catalog":
        state, basis = "matches_catalog", "skill-package-content-v1-exact"
    elif upstream_state == "matches":
        state, basis = "matches_upstream", "upstream-git-pin-v1"
    elif upstream_state in ("diverged", "no_upstream_skill"):
        state, basis = "diverged_upstream", "upstream-git-pin-v1"
    elif catalog_state == "modified":
        state, basis = "modified", "catalog-install-name-v1"
    else:
        state, basis = "no_reference", "none"
    return {"contract": CONTRACT, "state": state, "basis": basis}


def attach_upstream_integrity(
    store: Store, organization_id: str, items: list[dict[str, Any]]
) -> None:
    """items의 upstream_evidence와 캐시를 결합해 upstream 블록 + 최종 integrity 부여.

    item["integrity"]가 이미(v1 카탈로그 차원) 계산돼 있어야 한다 —
    없으면 no_reference로 간주한다. 응답 계약상 upstream 키는 증거가
    없어도 항상 존재한다(state=no_evidence)."""
    keys: list[tuple[str, str, str]] = []
    for item in items:
        ev = item.get("upstream_evidence")
        if isinstance(ev, dict) and ev.get("host") in SUPPORTED_HOSTS:
            key = (str(ev["repo"]), str(ev["commit"]), str(ev["subpath"]))
            if key not in keys:
                keys.append(key)
    cache = store.list_upstream_digests(organization_id, keys) if keys else {}
    for item in items:
        ev = item.get("upstream_evidence")
        evidence = ev if isinstance(ev, dict) else None
        local_digest = str(item.get("package_sha256") or "")
        block = _upstream_block(evidence, cache, local_digest)
        item["upstream"] = block
        base = item.get("integrity")
        if not isinstance(base, dict):
            base = {"state": "no_reference", "basis": "none"}
        item["integrity"] = finalize_integrity(base, block)


register_handler(JOB_KIND, handle_upstream_verify_job)
