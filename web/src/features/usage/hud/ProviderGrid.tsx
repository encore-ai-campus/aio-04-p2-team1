import { t } from "../../../i18n";
import type { HudMonthlyTotal, HudProvider, HudWindow } from "./api";
import { iconIdFor, providerKey, type HudRow } from "./model";
import { ProviderBadge } from "./ProviderBadge";
import { QuotaWindow } from "./QuotaWindow";
import { HealthDot } from "./StatusDots";

interface ProviderGridProps {
  rows: HudRow[];
  collapsed: Set<string>;
  onToggleGroup: (key: string) => void;
  onToggleEnabled: (provider: HudProvider) => void;
  monthlyTotal?: HudMonthlyTotal | null;
  icons?: ReadonlySet<string>;
}

/** 프로바이더 쿼터 카드 그리드 — phosphor-hud ProviderRow 포팅.
 *  모노그램+색, plan 배지, 상태 점, 윈도우 바, enabled 토글,
 *  Google AI 패밀리 그룹(헤더+접기+멤버 들여쓰기). */
export function ProviderGrid({ rows, collapsed, onToggleGroup, onToggleEnabled, monthlyTotal, icons }: ProviderGridProps) {
  if (!rows.length) {
    return <p className="empty">{t("usage.hud.noProviders")}</p>;
  }
  return (
    <div className="hud-grid">
      {monthlyTotal?.text && (
        <div className="hud-monthly">
          {t("usage.hud.monthlyTotal")} <strong>{monthlyTotal.text}</strong>
          <small>{t("usage.hud.monthlyRead", { read: monthlyTotal.read, of: monthlyTotal.of })}</small>
        </div>
      )}
      {rows.map((row) =>
        row.type === "group" ? (
          <section key={row.key} className="hud-group">
            <button
              className="hud-group-head"
              aria-expanded={!collapsed.has(row.key)}
              onClick={() => onToggleGroup(row.key)}
            >
              <span className={`hud-caret${collapsed.has(row.key) ? "" : " open"}`}>▸</span>
              <strong>{row.name}</strong>
              <small>{t("usage.hud.groupMembers", { n: row.members.length })}</small>
            </button>
            {!collapsed.has(row.key) && (
              <div className="hud-group-members">
                {row.members.map((p) => (
                  <ProviderCard key={providerKey(p)} provider={p} onToggleEnabled={onToggleEnabled} icons={icons} />
                ))}
              </div>
            )}
          </section>
        ) : (
          <ProviderCard key={providerKey(row.provider)} provider={row.provider} onToggleEnabled={onToggleEnabled} icons={icons} />
        ),
      )}
    </div>
  );
}

function ProviderCard({
  provider: p,
  onToggleEnabled,
  icons,
}: {
  provider: HudProvider;
  onToggleEnabled: (p: HudProvider) => void;
  icons?: ReadonlySet<string>;
}) {
  const color = p.info.color_hex || "#04dbf2";
  return (
    <article className={`hud-card hud-state-${p.state}${p.enabled ? "" : " hud-card-off"}`}>
      <header className="hud-card-head">
        <ProviderBadge
          iconId={iconIdFor(p.instance)}
          icons={icons}
          monogram={p.info.monogram || p.info.name.slice(0, 1)}
          color={color}
        />
        <div className="hud-card-title">
          <strong>{p.info.name}</strong>
          {p.machine && <small className="hud-machine">{p.machine}</small>}
          {p.plan && <span className="hud-plan">{p.plan}</span>}
        </div>
        <HealthDot health={p.health} />
        <button
          type="button"
          className={`skill-switch${p.enabled ? " on" : ""}`}
          role="switch"
          aria-checked={p.enabled}
          title={p.enabled ? t("usage.hud.disableProvider") : t("usage.hud.enableProvider")}
          onClick={() => onToggleEnabled(p)}
        >
          <span className="skill-switch-knob" />
        </button>
      </header>

      <ProviderBody provider={p} color={color} />

      {(p.stale_note || p.detected || p.updated_at) && (
        <footer className="hud-card-foot">
          {p.stale_note && <span className="hud-stale">{p.stale_note}</span>}
          {p.detected && <span className="hud-detected" title={p.detected}>{p.detected}</span>}
        </footer>
      )}
    </article>
  );
}

function ProviderBody({ provider: p, color }: { provider: HudProvider; color: string }) {
  if (p.state === "loading") {
    return <p className="hud-state" role="status">{t("common.loading")}</p>;
  }
  if (p.state !== "ok") {
    return (
      <div className="hud-state-wrap">
        <p className={`hud-state hud-state-${p.state}`}>
          {p.state_message || t(`usage.hud.state.${p.state}`)}
        </p>
        {p.state === "unavailable" && p.detected && (
          <p className="hud-hint">{t("usage.hud.signInHint")}</p>
        )}
      </div>
    );
  }
  if (!p.windows?.length) {
    return <p className="hud-state">{t("usage.hud.noWindows")}</p>;
  }
  return (
    <div className="hud-windows">
      {p.windows.map((w: HudWindow, i: number) => (
        <QuotaWindow key={`${w.label}-${i}`} win={w} color={color} />
      ))}
    </div>
  );
}
