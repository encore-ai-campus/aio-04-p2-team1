import { t } from "../../../i18n";
import { type SkillSource } from "../api";
import { sourceLabel } from "../model";

export function SourceSelect({ sources, value, onChange, allowAll, withMachine }: {
  sources: SkillSource[];
  value: string;
  onChange: (v: string) => void;
  allowAll?: boolean;
  /** 다이얼로그용 — "machine_id|source_id" 복합값을 value로 쓴다
   *  (서로 다른 머신이 같은 source_id를 가질 수 있어 구분 필요). */
  withMachine?: boolean;
}) {
  return (
    <select value={value} onChange={(e) => onChange(e.target.value)} aria-label={t("skills.source")}>
      {allowAll && <option value="">{t("skills.allSources")}</option>}
      {sources.map((s) => (
        <option
          key={`${s.machine_id ?? ""}:${s.id}`}
          value={withMachine ? `${s.machine_id ?? ""}|${s.id}` : s.id}
          disabled={s.reachable === false}
        >
          {sourceLabel(s)}{s.reachable === false ? ` (${t("skills.detail.unreachableSource")})` : ""}
        </option>
      ))}
    </select>
  );
}
