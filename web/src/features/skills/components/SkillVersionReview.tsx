import { useRef, useState, type ReactNode } from "react";
import { apiGet, apiPost, ApiError, newIdempotencyKey } from "../../../api/client";
import { useApi } from "../../../api/hooks";
import { FieldTable, fmtTime } from "../../../components/common";
import { t } from "../../../i18n";
import { publicationApi, blockLabel, stateLabel, skillUiError, SHA256,
  type SkillReview, type EvidenceResponse } from "../publication";
import { KoreanContent } from "./KoreanContent";
import { SkillRequestState } from "./SkillRequestState";
import { InstalledCandidateComparison } from "./InstalledCandidateComparison";

export interface SkillReviewTarget { assetId: string; versionId: string }
export function SkillVersionReview({ assetId, versionId, onSelect, expectedPackageHash }: SkillReviewTarget & {
  onSelect?: (target: SkillReviewTarget) => void;
  expectedPackageHash?: string;
}) {
  const [tick, setTick] = useState(0);
  const [tab, setTab] = useState("evidence");
  // 저장 확인은 재조회 중 본문이 잠시 언마운트되어도 남도록 이 컴포넌트가 보관한다.
  const [saved, setSaved] = useState(false);
  const refresh = () => setTick((old) => old + 1);
  const savedAndRefresh = () => { setSaved(true); refresh(); };
  const review = useApi<SkillReview>(`${publicationApi.review(assetId, versionId)}&_r=${tick}`, 15_000);
  const evidence = useApi<EvidenceResponse>(`${publicationApi.evidence(assetId, versionId)}&_r=${tick}`, 15_000);
  const data = review.data;
  const matches = !!data && data.asset_id === assetId && data.asset_version_id === versionId
    && (!expectedPackageHash || data.package?.package_sha256 === expectedPackageHash);
  const evidenceMatches = evidence.data?.asset_version_id === versionId;
  return <section className="skill-review">
    <SkillRequestState loading={review.loading || evidence.loading} error={review.error || evidence.error}
      status={review.error ? review.status : evidence.status} retry={refresh} />
    {saved && <p className="notice" role="status">{t("skillFlow.recordSaved")}</p>}
    {data && !matches && <p className="notice" role="alert">{t("skillFlow.identityMismatch")}</p>}
    {matches && data && <>
      <div className="work-controls">
        <span className={`pill ${data.service_catalog_eligible === true && data.registration_state === "approved" ? "online" : "waiting"}`}>
          {stateLabel(data.registration_state)}
        </span>
        <button type="button" onClick={refresh}>{t("common.refresh")}</button>
      </div>
      <p className="panel-sub">{t("skillFlow.distinction")}</p>
      <p className="pill">{t(data.service_catalog_eligible === true && data.registration_state === "approved" ? "skillFlow.publishable" : "skillFlow.notPublishable")}</p>
      {data.review_readiness === "review_records_complete_not_publishable" && <p className="notice">{t("skillFlow.recordsComplete")}</p>}
      {(data.registration_block_reasons ?? []).includes("publication_policy_disabled") && <p className="notice">{t("skillFlow.policyDisabled")}</p>}
      <FieldTable rows={[[t("skillFlow.asset"), assetId], [t("skillFlow.version"), versionId],
        [t("skillFlow.commit"), data.source_ref || "—"], [t("skillFlow.packageHash"), data.package?.package_sha256 || "—"],
        [t("skillFlow.archiveHash"), data.archive_sha256 || "—"]]} />
      {!!data.registration_block_reasons?.length && <div>
        <h3>{t("skillFlow.blockReasons")}</h3><ul>{data.registration_block_reasons.map((reason) => <li key={reason}>{blockLabel(reason)}</li>)}</ul>
      </div>}
      {!!data.missing_review_conditions?.length && <div><h3>{t("skillFlow.missingConditions")}</h3>
        <ul>{data.missing_review_conditions.map((reason) => <li key={reason}>{blockLabel(reason)}</li>)}</ul></div>}
      <div className="skill-tabs" role="tablist" aria-label={t("skillFlow.review")}>
        {["evidence", "history", "comparison", "analysis"].map((key) => <button type="button" key={key}
          role="tab" aria-selected={tab === key} aria-controls={`skill-review-${key}`} id={`skill-review-tab-${key}`}
          onClick={() => setTab(key)}>{t(`skillFlow.tab.${key}`)}</button>)}
      </div>
      <div role="tabpanel" id={`skill-review-${tab}`} aria-labelledby={`skill-review-tab-${tab}`}>
        {tab === "evidence" && <>
          <FieldTable rows={["source", "security", "license", "approval"].map((kind): [string, ReactNode] => [t(`skillFlow.kind.${kind}`),
            <span key={kind}>{stateLabel(data.review_evidence?.[kind]?.state)}
              {data.review_evidence?.[kind]?.expires_at && <> · {fmtTime(data.review_evidence[kind].expires_at)}</>}</span>])} />
          <h3>{t("skillFlow.sourceLinks")}</h3>
          {!data.radar_links?.length && <p>{t("skillFlow.mappingMissing")}</p>}
          <ul>{(data.radar_links ?? []).map((link) => <li key={link.id}>
            <code>{link.radar_repo} · {link.skill_path} · {link.commit_sha}</code><p className="panel-sub">{t("skillFlow.linkAttestation")}</p>
          </li>)}</ul>
          <h3>{t("skillFlow.reports")}</h3>
          {!data.scan_history?.length && <p>{t("skills.detail.inspectionMissing")}</p>}
          <ul>{(data.scan_history ?? []).map((report) => <li key={report.id}>
            <code>{report.id}</code> · {report.status} · {report.risk} · {report.completeness}
          </li>)}</ul>
          <p className="panel-sub">{t("skillFlow.humanReview")}</p>
          {!review.error && !evidence.error && evidenceMatches && evidence.data &&
            <ReviewEvidenceForm key={`${versionId}:${data.package?.package_sha256}:${data.archive_sha256}`}
              review={data} evidence={evidence.data} onSaved={savedAndRefresh} />}
        </>}
        {tab === "history" && <>
          <p className="panel-sub">{t("skillFlow.historyLimit")}</p>
          {!data.evidence_history?.length && <p>{t("skillFlow.emptyHistory")}</p>}
          <ul className="skill-history-list">{(data.evidence_history ?? []).map((record) => <li key={record.id}>
            <strong>{t(`skillFlow.kind.${record.kind}`)}</strong> · {stateLabel(record.decision)} · {fmtTime(record.created_at)}
            <p>{record.note}</p><p className="panel-sub">{t("skillFlow.actor")}: {record.created_by || "—"} · {t("skillFlow.expiry")}: {fmtTime(record.expires_at)}</p>
          </li>)}</ul>
        </>}
        {tab === "comparison" && <>
          <p className="panel-sub">{t("skillFlow.comparisonScope")}</p>
          {data.candidates?.status !== "completed" && <p className="notice">{t("skillFlow.candidatesUnavailable")}</p>}
          {data.candidates?.status === "completed" && !data.candidates.items?.length && <p>{t("skillFlow.emptyCandidates")}</p>}
          <div className="skills-card-grid">{(data.candidates?.items ?? []).map((candidate) => <article className="skills-card" key={candidate.version_id}>
            <strong>{candidate.name || candidate.asset_id}</strong><code>{candidate.version_id}</code>
            <span>{candidate.exact_duplicate === true ? t("skillFlow.exactDuplicate") : t("skillFlow.functionalUnverified")}</span>
            {onSelect && <button type="button" onClick={() => onSelect({ assetId: candidate.asset_id, versionId: candidate.version_id })}>
              {t("skillFlow.reviewVersion")}</button>}
          </article>)}</div>
          {data.candidates?.truncated && <p>{t("skillFlow.truncated")}</p>}
          {data.candidates?.status === "completed" && <InstalledCandidateComparison candidates={data.candidates.items ?? []} />}
        </>}
        {tab === "analysis" && <KoreanContent content={data.korean_content} loading={review.loading} error={review.error} />}
      </div>
    </>}
  </section>;
}

function ReviewEvidenceForm({ review, evidence, onSaved }: { review: SkillReview; evidence: EvidenceResponse; onSaved: () => void }) {
  const [kind, setKind] = useState("approval");
  const [decision, setDecision] = useState("needs_review");
  const [note, setNote] = useState("");
  const [expiry, setExpiry] = useState("");
  const [license, setLicense] = useState("");
  const [scope, setScope] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const sending = useRef(false);
  const requestKey = useRef(newIdempotencyKey());
  const packageHash = review.package?.package_sha256 ?? "";
  const archiveHash = review.archive_sha256 ?? "";
  const approval = decision === "approved";
  const expiryTime = new Date(expiry).getTime();
  const validExpiry = !approval || (Number.isFinite(expiryTime) && expiryTime > Date.now()
    && (kind !== "approval" || expiryTime <= Date.now() + 30 * 86400_000));
  const sourceLink = review.radar_links?.find((link) => link.asset_version_id === review.asset_version_id && link.package_sha256 === packageHash);
  const report = review.scan_history?.[0];
  const prerequisites = !approval || (kind !== "approval" || ["review_ready", "approved"].includes(review.registration_state ?? ""));
  const referenceAvailable = !approval || (kind !== "source" || !!sourceLink?.id) && (kind !== "security" || !!report?.id);
  const valid = SHA256.test(packageHash) && SHA256.test(archiveHash) && evidence.policy_version === "skill-review-policy-v1"
    && validExpiry && prerequisites && referenceAvailable && !!note.trim() && note.trim().length <= 1000 && new TextEncoder().encode(note.trim()).length <= 4000
    && (kind !== "license" || !approval || (!!license.trim() && !!scope.trim()));
  const submit = async () => {
    if (!valid || !confirm || busy || sending.current || uncertain) return;
    sending.current = true; setBusy(true); setMessage("");
    try {
      const fresh = await apiGet<SkillReview>(publicationApi.review(review.asset_id, review.asset_version_id));
      if (fresh.asset_id !== review.asset_id || fresh.asset_version_id !== review.asset_version_id
        || fresh.package?.package_sha256 !== packageHash || fresh.archive_sha256 !== archiveHash)
        throw new Error(t("skillFlow.identityMismatch"));
      await apiPost(publicationApi.postEvidence(review.asset_id), {
        version_id: review.asset_version_id, kind, decision,
        expected_package_sha256: packageHash, expected_archive_sha256: archiveHash,
        policy_version: evidence.policy_version, note: note.trim(),
        ...(approval ? { expires_at: new Date(expiry).toISOString() } : {}),
        ...(kind === "source" && approval ? { link_id: sourceLink?.id } : {}),
        ...(kind === "security" && approval ? { scan_report_id: report?.id } : {}),
        metadata: kind === "approval" ? { scope: "catalog", contract: "skill-registration-v2" }
          : kind === "license" && approval ? { license: license.trim(), scope: scope.trim() } : {},
      }, { idempotencyKey: requestKey.current });
      setMessage(""); setConfirm(false); setNote("");
      requestKey.current = newIdempotencyKey(); onSaved();
    } catch (error) {
      setMessage(error instanceof Error && error.message === t("skillFlow.identityMismatch") ? error.message : skillUiError(error));
      if (!(error instanceof ApiError) || error.status >= 500) setUncertain(true);
    } finally { sending.current = false; setBusy(false); }
  };
  return <section className="panel skill-review-form">
    <h3>{t("skillFlow.recordEvidence")}</h3>
    <p className="panel-sub">{t("skillFlow.publicationNotExecution")}</p>
    <fieldset disabled={busy || uncertain}>
      <div className="skill-form">
        <label>{t("skillFlow.evidenceKind")}<select value={kind} onChange={(e) => { setKind(e.target.value); setConfirm(false); }}>
          {["source", "security", "license", "approval"].map((key) => <option key={key} value={key}>{t(`skillFlow.kind.${key}`)}</option>)}</select></label>
        <label>{t("skillFlow.decision")}<select value={decision} onChange={(e) => { setDecision(e.target.value); setConfirm(false); }}>
          {["needs_review", "approved", "rejected"].map((key) => <option key={key} value={key}>{stateLabel(key)}</option>)}</select></label>
        {kind === "approval" && <p>{t("skillFlow.approvalScope")}</p>}
        {approval && <label>{t("skillFlow.expiry")}<input type="datetime-local" value={expiry} onChange={(e) => { setExpiry(e.target.value); setConfirm(false); }} /></label>}
        {kind === "source" && approval && <p>{t("skillFlow.reference")}: {sourceLink?.id || t("skillFlow.mappingMissing")}</p>}
        {kind === "security" && approval && <p>{t("skillFlow.reference")}: {report?.id || t("skills.detail.inspectionMissing")}</p>}
        {kind === "license" && approval && <>
          <label>{t("skillFlow.licenseId")}<input value={license} onChange={(e) => { setLicense(e.target.value); setConfirm(false); }} /></label>
          <label>{t("skillFlow.licenseScope")}<input value={scope} onChange={(e) => { setScope(e.target.value); setConfirm(false); }} /></label>
        </>}
        <label>{t("skillFlow.note")}<textarea value={note} maxLength={1000} onChange={(e) => { setNote(e.target.value); setConfirm(false); }} /></label>
        <p>{t("skillFlow.approvalConditions")}</p>
        {kind === "approval" && decision === "rejected" && <p className="notice">{t("skillFlow.noAutoRemoval")}</p>}
        <label className="skill-confirm-label"><input type="checkbox" checked={confirm} onChange={(e) => setConfirm(e.target.checked)} />{t("skillFlow.confirmEvidence")}</label>
        <button type="button" disabled={!valid || !confirm} onClick={() => void submit()}>{t("skillFlow.submitEvidence")}</button>
      </div>
    </fieldset>
    {message && <p className="notice" role="status">{message}</p>}
    {uncertain && <p>{t("skillFlow.noAutomaticRetry")}</p>}
  </section>;
}
