import { t } from "../../../i18n";

export function SkillRequestState({ loading, error, status, retry }: {
  loading: boolean; error: boolean; status?: number; retry?: () => void;
}) {
  if (!loading && !error) return null;
  return <div className="notice" role="status">
    {loading ? t("common.loading") : t(status === 401 ? "skillFlow.error401" : status === 403 ? "skillFlow.error403"
      : status === 404 ? "skillFlow.error404" : "skillFlow.errorNetwork")}
    {status === 401 && <a href="/api/v1/auth/oidc/login">{t("common.login")}</a>}
    {error && retry && <button type="button" onClick={retry}>{t("common.refresh")}</button>}
  </div>;
}
