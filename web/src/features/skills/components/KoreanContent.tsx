import { t } from "../../../i18n";
import type { KoreanContentResponse } from "../../radar/api";

const STATES = new Set(["reading", "missing", "queued", "running", "failed", "stale", "original_fallback", "partial", "available_needs_review"]);
export function KoreanContent({ content, loading, error, section = "all", compactNotice = false }: {
  content?: KoreanContentResponse | null; loading: boolean; error: boolean;
  section?: "all" | "summary" | "usage"; compactNotice?: boolean;
}) {
  if (loading) return <p role="status">{t("common.loading")}</p>;
  if (error) return <p role="status">{t("skills.koreanFail")}</p>;
  const generation = content as (KoreanContentResponse & { request?: { status?: string; failure_reason?: string | null } | null; details_generation?: { status?: string; failure_reason?: string | null } | null; snapshot_binding?: string }) | null | undefined;
  const request = generation?.details_generation ?? generation?.request;
  const pending = [content?.content_state, request?.status].some(s => ["reading", "queued", "running"].includes(s ?? ""));
  const state = pending ? (request?.status ?? content?.content_state ?? "queued") : content?.content_state ?? "missing";
  return <section>
    <span className="pill waiting">{t(`skills.korean.${STATES.has(state) ? state : "missing"}`)}</span>
    {compactNotice ? <details className="radar-content-note"><summary>{t("radarDetail.contentNote")}</summary>
      <p className="panel-sub">{t("skills.koreanReview")}</p></details> : <p className="panel-sub">{t("skills.koreanReview")}</p>}
    {request?.failure_reason && <p role="status">{t("koreanGen.failed")}: {request.failure_reason}</p>}
    {generation?.snapshot_binding && <p className="panel-sub">{t("koreanGen.snapshot")}: <code>{generation.snapshot_binding}</code></p>}
    {pending && <p role="status">{t("koreanGen.pending")}</p>}
    {section !== "usage" && <>
      {content?.description_ko && <p>{content.description_ko}</p>}
      {!!content?.summary_ko?.length && <ul>{content.summary_ko.map((line, i) => <li key={i}>{line}</li>)}</ul>}
    </>}
    {section !== "summary" && (content?.usage_ko ? <pre className="skill-md-view">{content.usage_ko}</pre> : pending ? null : <p className="radar-content-empty">{t(section === "usage" ? "radarDetail.usageMissing" : "skills.detail.usageMissing")}</p>)}
  </section>;
}

