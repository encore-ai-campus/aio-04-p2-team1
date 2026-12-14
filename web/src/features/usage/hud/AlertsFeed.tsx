import { useState } from "react";
import { useApi } from "../../../api/hooks";
import { fmtClock, fmtTime } from "../../../components/common";
import { t } from "../../../i18n";
import {
  hudApi,
  HUD_POLL_MS,
  type HudAlert,
  type HudAlertsResponse,
  type HudPrefs,
} from "./api";

/** 알림 피드 + 활동 로그(combat log) + 알림 설정 폼.
 *  AlertEngine 결과 표시와 AlertSettings 편집(PUT prefs)을 담당. */
export function AlertsFeed({
  prefs,
  onSavePrefs,
}: {
  prefs: HudPrefs | null;
  onSavePrefs: (prefs: HudPrefs) => void;
}) {
  const { data, loading, error } = useApi<HudAlertsResponse>(hudApi.alerts(), HUD_POLL_MS);
  const alerts = data?.alerts ?? [];
  const activity = data?.activity ?? [];
  const settings = prefs?.alert_settings ?? {};
  const [form, setForm] = useState<Record<string, string> | null>(null);
  const [saving, setSaving] = useState(false);

  const fields: { key: keyof typeof settings; label: string; hint: string }[] = [
    { key: "warn_at", label: t("usage.hud.setWarn"), hint: t("usage.hud.setWarnHint") },
    { key: "critical_at", label: t("usage.hud.setCritical"), hint: t("usage.hud.setCriticalHint") },
    { key: "reset_from", label: t("usage.hud.setReset"), hint: t("usage.hud.setResetHint") },
    { key: "bill_days", label: t("usage.hud.setBill"), hint: t("usage.hud.setBillHint") },
    { key: "credit_days", label: t("usage.hud.setCredit"), hint: t("usage.hud.setCreditHint") },
  ];

  const values: Record<string, string> =
    form ??
    Object.fromEntries(fields.map((f) => [f.key, String(settings[f.key] ?? "")]));

  function save() {
    const alert_settings: Record<string, number | null> = {};
    for (const f of fields) {
      const raw = (values[f.key] ?? "").toString().trim();
      if (raw === "") {
        alert_settings[f.key] = null;
      } else {
        const n = Number(raw);
        if (!Number.isFinite(n)) return;
        alert_settings[f.key] = n;
      }
    }
    setSaving(true);
    // patch만 보낸다 — HudPage가 최신 prefs에 머지해 PUT한다.
    onSavePrefs({ alert_settings: alert_settings as HudPrefs["alert_settings"] });
    setForm(null);
    setSaving(false);
  }

  return (
    <section className="panel">
      <header className="panel-head">
        <h2>
          {t("usage.hud.alertsTitle")}{" "}
          <small>{t("usage.hud.alertsSub", { n: alerts.length })}</small>
        </h2>
      </header>
      <div className="panel-body hud-alerts-body">
        {loading && !data ? (
          <p className="empty" role="status">{t("common.loading")}</p>
        ) : error && !data ? (
          <p className="empty" role="status">{t("usage.hud.alertsFail")}</p>
        ) : (
          <div className="hud-alerts-grid">
            <div className="hud-alert-list">
              {!alerts.length && <p className="empty">{t("usage.hud.alertsEmpty")}</p>}
              {alerts.map((a: HudAlert) => (
                <div key={a.id} className={`hud-alert hud-alert-${a.kind}`}>
                  <div className="hud-alert-head">
                    <span className="hud-alert-kind">{a.kind}</span>
                    {a.provider && <span className="hud-alert-provider">{a.provider}</span>}
                    {a.window && <span className="hud-tag">{a.window}</span>}
                    <time dateTime={a.fired_at ?? undefined} title={a.fired_at ? fmtTime(a.fired_at) : undefined}>{a.fired_at ? fmtClock(a.fired_at) : ""}</time>
                  </div>
                  <strong>{a.title}</strong>
                  {a.body && <p>{a.body}</p>}
                </div>
              ))}
            </div>
            <div className="hud-activity">
              <h3>{t("usage.hud.activityTitle")}</h3>
              {!activity.length && <p className="empty">{t("usage.hud.activityEmpty")}</p>}
              <ul>
                {activity.slice(0, 30).map((ev, i) => (
                  <li key={i} className={`hud-act hud-act-${ev.kind}`}>
                    <time dateTime={ev.at ?? undefined} title={ev.at ? fmtTime(ev.at) : undefined}>{ev.at ? fmtClock(ev.at) : ""}</time>
                    <span>{ev.text}</span>
                  </li>
                ))}
              </ul>
            </div>
          </div>
        )}

        <form
          className="hud-alert-form"
          onSubmit={(e) => {
            e.preventDefault();
            save();
          }}
        >
          <h3>{t("usage.hud.alertSettings")}</h3>
          <div className="hud-alert-fields">
            {fields.map((f) => (
              <label key={f.key} title={f.hint}>
                <span>{f.label}</span>
                <input
                  type="number"
                  min={0}
                  value={values[f.key] ?? ""}
                  onChange={(e) =>
                    setForm({ ...values, [f.key]: e.target.value })
                  }
                  placeholder="–"
                />
              </label>
            ))}
          </div>
          <button type="submit" disabled={saving} className="hud-save">
            {t("common.apply")}
          </button>
        </form>
      </div>
    </section>
  );
}
