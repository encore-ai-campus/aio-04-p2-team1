"""Prepare all repository Skills before any candidate can enter the public Radar list."""

import json
import logging
import time
from datetime import UTC, datetime, timedelta

from ..workers.jobs import register_handler
from . import radar_install as ri
from . import radar_skill_korean
from .catalog import run_import
from .catalog.importer import _default_fetch_url
from .conflict_rules import manifest_of
from .radar_skill_cards import PUBLISHABLE_RISKS
from .rules import RULE_SET_VERSION
from .scanner import execute_scan, scan_report_matches

JOB_KIND = "radar_publish_prepare"
DESCRIBE_JOB_KIND = "radar_korean_describe"
logger = logging.getLogger(__name__)


def enqueue(store, organization_id, repo):
    if store.radar_repo_latest(repo) is None:
        raise ValueError("repository not in Radar")
    payload = {"repo": repo, "rules": RULE_SET_VERSION}
    cutoff = datetime.now(UTC) - timedelta(minutes=10)
    with store.tx(immediate=True):
        for job in store.list_jobs(organization_id, limit=1000):
            if job["kind"] != JOB_KIND:
                continue
            try:
                resource = json.loads(job["resource_id"])
            except (TypeError, ValueError):
                continue
            if resource.get("repo") != repo or resource.get("rules") != RULE_SET_VERSION:
                continue
            if job["state"] in {"queued", "running"}:
                return job
            if datetime.fromisoformat(job["updated_at"]) > cutoff:
                latest = store.latest_radar_install_candidates(repo)
                if not latest or latest["updated_at"] <= job["updated_at"]:
                    return job
        return store.create_job(
            JOB_KIND,
            organization_id=organization_id,
            resource_id=json.dumps(payload, sort_keys=True),
        )


def _candidates(store, settings, org, repo, owner):
    known = store.latest_radar_install_candidates(repo, statuses=("completed",))
    row, _ = ri.enqueue_candidates(store, organization_id=org, repo=repo, requested_by=owner)
    if known is not None and row["status"] != "completed":
        # A known immutable commit can be checked even while GitHub HEAD refresh is limited.
        return ri.candidates_json(known)
    deadline = time.monotonic() + 75
    while row["status"] in {"queued", "running"}:
        if time.monotonic() > deadline:
            raise TimeoutError("candidate discovery timed out")
        job = store.claim_job(kind=ri.CANDIDATES_JOB_KIND, owner=owner, lease_seconds=180)
        if job:
            try:
                ri.handle_candidates_job(store, settings, job)
                store.finish_job(job["id"], fencing_token=job["fencing_token"], state="completed")
            except Exception:
                store.finish_job(
                    job["id"],
                    fencing_token=job["fencing_token"],
                    state="failed",
                    error_code="candidate_prepare_failed",
                )
                raise
        else:
            if time.monotonic() > deadline:
                raise TimeoutError("candidate discovery timed out")
            time.sleep(0.5)
        row = store.get_radar_install_candidates(row["id"])
    return ri.candidates_json(row)


def _existing(store, org, repo, path, commit):
    for link in store.list_skill_review_links(org, radar_repo=repo, limit=2000):
        if link["skill_path"] == path and link["commit_sha"] == commit:
            version = store.get_asset_version(link["asset_version_id"])
            if (
                version
                and manifest_of(version).get("provenance", {}).get("selected_skill_path") == path
            ):
                return version
    return None


def _describe_ready(store, settings, org, repo, commit, path, version, scan):
    """Korean description only for Skills that already passed the publication gate."""
    if not (
        scan.get("status") == "completed"
        and scan.get("risk") in PUBLISHABLE_RISKS
        and scan.get("completeness") == "complete"
    ):
        return
    digest = (manifest_of(version).get("skill_package") or {}).get("package_sha256")
    if not digest:
        return
    try:
        radar_skill_korean.describe(
            store,
            settings,
            organization_id=org,
            repo=repo,
            commit=commit,
            skill_path=path,
            version=version,
            package_sha256=digest,
        )
    except Exception as error:
        reason = getattr(error, "reason", "") or type(error).__name__
        logger.warning(
            "Radar Korean description skipped repo=%s path=%s reason=%s detail=%s",
            repo,
            path,
            reason,
            str(error)[:200],
        )


def handle_job(store, settings, job):
    resource = json.loads(job["resource_id"])
    org, repo = job["organization_id"], resource["repo"]
    discovery = _candidates(store, settings, org, repo, "radar-prepare:" + job["id"])
    if discovery["status"] != "completed":
        return
    commit = discovery["commit_sha"]
    candidates = discovery["candidates"]
    offset = int(resource.get("offset", 0)) if resource.get("commit") == commit else 0
    cached = {}
    fetch = _default_fetch_url()

    def cached_fetch(url, **kwargs):
        if url not in cached:
            cached[url] = fetch(url, **kwargs)
        return cached[url]

    # Bound each claim to less than the normal 300-second lease. Continue in a new job.
    started = time.monotonic()
    scan_settings = settings.model_copy(update={"analysis_max_seconds": 20.0})
    for index, candidate in enumerate(candidates[offset:], offset):
        if time.monotonic() - started > 150:
            continuation = {
                "repo": repo,
                "rules": RULE_SET_VERSION,
                "offset": index,
                "commit": commit,
            }
            store.create_job(
                JOB_KIND, organization_id=org, resource_id=json.dumps(continuation, sort_keys=True)
            )
            break
        current = store.get_job(job["id"])
        if (
            not current
            or current["fencing_token"] != job["fencing_token"]
            or current["state"] != "running"
        ):
            raise RuntimeError("preparation lease lost")
        path = candidate["skill_path"]
        report = None
        try:
            version = _existing(store, org, repo, path, commit)
            if version:
                reports = store.list_scan_reports(org, asset_version_id=version["id"], limit=1)
                if reports and scan_report_matches(
                    reports[0], content_hash=version["content_hash"], rule_version=RULE_SET_VERSION
                ):
                    continue
            else:
                imported = run_import(
                    store,
                    settings,
                    organization_id=org,
                    source_url=f"https://github.com/{repo}/archive/{commit}.zip",
                    ref=commit,
                    skill_path=path,
                    radar_repo=repo,
                    requested_by="radar-prepare",
                    fetch_fn=cached_fetch,
                )
                version = store.get_asset_version(imported["asset_version_id"])
            report = store.create_scan_report(
                organization_id=org,
                asset_version_id=version["id"],
                content_hash=version["content_hash"],
                rule_version=RULE_SET_VERSION,
                status="running",
            )
            outcome = execute_scan(store, scan_settings, organization_id=org, version=version)
            store.update_scan_report(
                report["id"],
                status=outcome.status,
                risk=outcome.risk,
                completeness=outcome.completeness,
                findings=outcome.findings,
                uninspected=outcome.uninspected,
                finding_count=outcome.finding_count,
                findings_truncated=outcome.findings_truncated,
            )
        except Exception as error:
            if report:
                store.update_scan_report(
                    report["id"], status="failed", risk="unknown", completeness="unknown"
                )
            # AssetImportError는 reason 속성이 분류다 — type(error).__name__만 찍으면
            # 전부 "AssetImportError"로 보여 원인이 안 보인다(실제 발생한 장애).
            reason = getattr(error, "reason", "") or type(error).__name__
            logger.warning(
                "Radar candidate withheld repo=%s path=%s reason=%s detail=%s",
                repo,
                path,
                reason,
                str(error)[:200],
            )
    else:
        # Korean descriptions never run inside the scan loop: a slow or failing model call must
        # not delay scanning or publication. They run as their own job after the scan pass.
        enqueue_describe(store, org, repo, commit)
    logger.info("Radar preparation processed repo=%s commit=%s", repo, commit)


def enqueue_describe(store, organization_id, repo, commit):
    payload = {"repo": repo, "commit": commit, "rules": RULE_SET_VERSION}
    resource_id = json.dumps(payload, sort_keys=True)
    with store.tx(immediate=True):
        for job in store.list_jobs(organization_id, limit=1000):
            if (
                job["kind"] == DESCRIBE_JOB_KIND
                and job["resource_id"] == resource_id
                and job["state"] in {"queued", "running"}
            ):
                return job
        return store.create_job(
            DESCRIBE_JOB_KIND, organization_id=organization_id, resource_id=resource_id
        )


def handle_describe_job(store, settings, job):
    """Korean description for already published Skills of one repository commit.

    Reads only: the pinned candidate list, the linked version and its current scan report.
    Failures are logged per Skill and never raised (the list and scans never depend on this)."""
    resource = json.loads(job["resource_id"])
    org, repo, commit = job["organization_id"], resource["repo"], resource["commit"]
    known = store.latest_radar_install_candidates(repo, statuses=("completed",))
    if known is None or known.get("commit_sha") != commit:
        return  # a newer commit was discovered; its own preparation schedules its own job
    started = time.monotonic()
    for candidate in ri.candidates_json(known)["candidates"]:
        if time.monotonic() - started > 150:
            enqueue_describe(store, org, repo, commit)  # continue in a new claim
            return
        path = candidate["skill_path"]
        version = _existing(store, org, repo, path, commit)
        if not version:
            continue
        reports = store.list_scan_reports(org, asset_version_id=version["id"], limit=1)
        if reports and scan_report_matches(
            reports[0], content_hash=version["content_hash"], rule_version=RULE_SET_VERSION
        ):
            _describe_ready(store, settings, org, repo, commit, path, version, reports[0])


register_handler(JOB_KIND, handle_job)
register_handler(DESCRIBE_JOB_KIND, handle_describe_job)
