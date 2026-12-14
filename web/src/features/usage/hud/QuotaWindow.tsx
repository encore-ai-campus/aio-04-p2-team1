import { t } from "../../../i18n";
import type { HudWindow } from "./api";
import { forecastText, fmtCountdown, hudBarTone, windowAmountText, windowKind } from "./model";
import { Sparkline } from "./Sparkline";

/** 프로바이더 카드 안의 윈도우 한 줄 — quota 바/balance·meter 텍스트,
 *  used%, 리셋 카운트다운, pace 마커, forecast 문구, 주간 스파크라인. */
export function QuotaWindow({ win, color }: { win: HudWindow; color: string }) {
  const kind = windowKind(win);
  const tone = kind === "quota" ? hudBarTone(win.used_percent) : null;
  const fc = forecastText(win);
  const amount = windowAmountText(win);
  const pct = win.used_percent;

  return (
    <div className={`hud-window hud-window-${kind}`}>
      <div className="hud-window-head">
        <span className="hud-window-label">{win.label}</span>
        {win.is_weekly && <span className="hud-tag">{t("usage.hud.weekly")}</span>}
        {win.active_session && <span className="hud-tag hud-tag-live">{t("usage.hud.live")}</span>}
        {win.tags?.map((tag) => (
          <span key={tag} className="hud-tag">{tag}</span>
        ))}
      </div>

      {kind === "quota" ? (
        <div
          className={`hud-bar${tone ? ` ${tone}` : ""}`}
          role="meter"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={pct ?? undefined}
          aria-label={win.label}
        >
          <i style={{ width: `${Math.min(100, Math.max(0, pct ?? 0))}%` }} />
          {/* pace 마커 — 리셋 대비 기대 소진 위치 */}
          {win.pace_percent != null && (
            <em className="hud-pace" style={{ left: `${Math.min(100, Math.max(0, win.pace_percent))}%` }} />
          )}
        </div>
      ) : (
        <div className="hud-amount">{amount ?? "–"}</div>
      )}

      <div className="hud-window-meta">
        {kind === "quota" && pct != null && (
          <strong className={tone ?? ""}>{Math.round(pct)}%</strong>
        )}
        {amount && kind === "quota" && <span className="hud-amount-inline">{amount}</span>}
        {win.resets_at && (
          <span className="hud-reset" title={win.resets_at}>
            {t("usage.hud.resetIn")} {fmtCountdown(win.resets_at)}
          </span>
        )}
        {fc && <span className={`hud-fc hud-fc-${win.forecast?.kind}`}>{fc}</span>}
        {win.is_weekly && win.sparkline && win.sparkline.length > 1 && (
          <Sparkline values={win.sparkline} color={color} />
        )}
      </div>
      {win.detail && kind === "quota" && <div className="hud-detail">{win.detail}</div>}
    </div>
  );
}
