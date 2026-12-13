import type { SkillInspection, SkillIntegrity, SkillReview } from "../api";
import { t } from "../../../i18n";

/** 로컬 패키지에 바인딩된 검사 결과만 표시한다. 해시 존재는 통과가 아니다.
 *  dismiss 결정이 현재 다이제스트에 바인딩돼 있으면 위험도 경고 대신 검토 완료로 표시한다 —
 *  결정은 (machine,source,name,digest,ruleset) 결합키라 내용이 바뀌면 자동으로 원래 표시로 돌아간다. */
export function SkillInspectionTags({ neutral = false, inspection, integrity, review }: {
  inspection?: SkillInspection; integrity?: SkillIntegrity; review?: SkillReview; neutral?: boolean;
}) {
  const current = !!inspection && inspection.state !== "uninspected" && !inspection.uninspected_reason;
  const risk = inspection?.risk ?? null;
  const findingCount = inspection?.finding_count;
  const dismissed = review?.decision?.decision === "dismiss";
  const inspectedLabel = inspection?.uninspected_reason === "stale" ? t("skills.check.stale")
    : inspection?.uninspected_reason === "unavailable" ? t("skills.check.unavailable")
    : current && (inspection?.state === "partial" || inspection?.completeness === "partial") ? t("skills.check.partial")
    : dismissed && current && inspection?.completeness === "complete" && typeof findingCount === "number" ? t("skills.check.dismissed", { n: findingCount })
    : current && inspection?.completeness === "complete" && risk !== null && typeof findingCount === "number" ? t("skills.check.inspected", { risk: t(`radarList.risk.${risk}`), n: findingCount })
    : t("skills.check.security");
  const securityLabel = inspection ? inspectedLabel : t("skills.check.security");
  const className = neutral ? "pill" : "pill stale";
  const integrityState = integrity?.state ?? "no_reference";
  const integrityLabel = integrityState === "matches_catalog" ? t("skills.check.integrity.matchesCatalog")
    : integrityState === "modified" ? t("skills.check.integrity.modified")
    : t("skills.check.integrity.noReference");
  const integrityClass = integrityState === "matches_catalog" ? "pill online"
    : integrityState === "modified" ? "pill danger"
    : className;
  const danger = !dismissed && Boolean(current && ["high", "critical"].includes(inspection?.risk ?? ""));
  return <div className="skills-card-chips">
    <span className={danger ? "pill danger" : className}>{securityLabel}</span>
    <span className={integrityClass}>{integrityLabel}</span>
  </div>;
}
