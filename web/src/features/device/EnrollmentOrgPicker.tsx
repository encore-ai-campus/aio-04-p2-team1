import { useId } from "react";
import { t } from "../../i18n";
import type { CrossOrgMatch } from "./api";

export interface EnrollmentOrganization {
  id: string;
  name: string;
  role: string;
}

/** enrollment 대상 조직 선택 — 다중 조직 사용자에게만 필요한 control이다. */
export default function EnrollmentOrgPicker({
  organizations,
  value,
  onChange,
}: {
  organizations: EnrollmentOrganization[];
  value: string;
  onChange: (organizationId: string) => void;
}) {
  const selectId = useId();
  if (organizations.length <= 1) return null;
  return (
    <label htmlFor={selectId}>
      {t("enrollmentOrg.label")}
      <select
        id={selectId}
        value={value}
        onChange={(event) => onChange(event.target.value)}
      >
        {organizations.map((org) => (
          <option key={org.id} value={org.id} disabled={org.role !== "operator"}>
            {org.name}{org.role === "operator" ? "" : ` — ${t("enrollmentOrg.unavailable")}`}
          </option>
        ))}
      </select>
    </label>
  );
}

/** fingerprint가 다른 운영 조직의 live 머신과도 맞을 때 보여 주는 비차단 경고. */
export function CrossOrgWarning({ matches }: { matches: CrossOrgMatch[] }) {
  if (matches.length === 0) return null;
  const names = matches.map((match) => match.organization_name).join(", ");
  return (
    <p className="notice" role="status">
      {t("enrollmentOrg.crossOrgWarning", { organizations: names })}
    </p>
  );
}
