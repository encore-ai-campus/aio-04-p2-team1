import { useState } from "react";
import { t } from "../../../i18n";
import type { HudGroup, HudPrefs, HudProvider } from "./api";
import { hudRows, isDefaultVisibleProvider, isGroupCollapsed, isShowAllHidden, providerKey, SHOW_ALL_HIDDEN_SENTINEL, type HudRow } from "./model";

/** HUD 표시 설정 바 — 행 순서(드래그), 숨김, 그룹 접기,
 *  More Providers(provider_overrides), 표시 플래그.
 *  변경 즉시 PUT /usage/hud/prefs로 저장한다. */
export function PrefsBar({
  providers,
  groups,
  prefs,
  onSavePrefs,
}: {
  providers: HudProvider[];
  groups: HudGroup[];
  prefs: HudPrefs | null;
  onSavePrefs: (prefs: HudPrefs) => void;
}) {
  const [open, setOpen] = useState(false);
  const [dragKey, setDragKey] = useState<string | null>(null);

  // onSavePrefs는 patch를 받는다 — HudPage가 최신 prefs에 머지해 PUT한다.
  const save = (patch: HudPrefs) => onSavePrefs(patch);

  // 숨김과 무관하게 전체 행을 순서 편집 대상으로 쓴다 — 빈 hidden은
  // 기본 표시 세트 필터로 해석되므로 show-all sentinel을 쓴다.
  const rows = hudRows(providers, groups, { ...(prefs ?? {}), hidden: [SHOW_ALL_HIDDEN_SENTINEL] });
  // row_order는 instance/그룹 키 단위 — React key는 머신 복합키(providerKey).
  const orderKey = (r: HudRow) => (r.type === "group" ? r.key : r.provider.instance);
  const reactKey = (r: HudRow) => (r.type === "group" ? r.key : providerKey(r.provider));
  const rowLabel = (r: HudRow) => (r.type === "group" ? r.name : r.provider.info.name);

  function moveRow(from: HudRow, to: HudRow) {
    const fromK = orderKey(from);
    const toK = orderKey(to);
    if (fromK === toK) return;
    const keys = rows.map(orderKey);
    const fi = keys.indexOf(fromK);
    const ti = keys.indexOf(toK);
    if (fi < 0 || ti < 0) return;
    keys.splice(ti, 0, keys.splice(fi, 1)[0]);
    save({ row_order: keys });
  }

  function effectiveHiddenSet(): Set<string> {
    const h = prefs?.hidden ?? [];
    if (isShowAllHidden(h)) return new Set<string>();
    if (h.length === 0) {
      // 기본: claude/codex/antigravity만 표시.
      return new Set(
        providers
          .filter((p) => !isDefaultVisibleProvider(p))
          .flatMap((p) => [p.instance, p.provider].filter(Boolean) as string[]),
      );
    }
    return new Set(h);
  }

  function toggleHidden(instance: string, providerId: string, hidden: boolean) {
    const set = effectiveHiddenSet();
    set.delete(SHOW_ALL_HIDDEN_SENTINEL);
    if (hidden) {
      set.add(instance);
      set.delete(providerId);
    } else {
      set.delete(instance);
      set.delete(providerId);
    }
    save({ hidden: [...set] });
  }

  function isHidden(p: HudProvider): boolean {
    const h = prefs?.hidden ?? [];
    if (isShowAllHidden(h)) return false;
    if (h.length === 0) return !isDefaultVisibleProvider(p);
    return h.includes(p.instance) || h.includes(p.provider);
  }

  function toggleGroup(key: string) {
    const set = new Set(prefs?.collapsed_groups ?? []);
    const alt = key.replace(/^group:/, "");
    if (set.has(key) || set.has(alt)) {
      set.delete(key);
      set.delete(alt);
    } else {
      set.add(key);
    }
    save({ collapsed_groups: [...set] });
  }

  function toggleOverride(id: string, enabled: boolean) {
    save({ provider_overrides: { ...(prefs?.provider_overrides ?? {}), [id]: enabled } });
  }

  // show_unavailable/show_devstats는 미설정 시 기본 ON — HudPage 필터와 맞춘다.
  const DEFAULT_ON = new Set(["show_unavailable", "show_devstats"]);
  const flagOn = (key: "show_unavailable" | "show_devstats" | "chart_cost" | "claude_reset_credits") =>
    DEFAULT_ON.has(key) ? prefs?.[key] !== false : Boolean(prefs?.[key]);

  function toggleFlag(key: "show_unavailable" | "show_devstats" | "chart_cost" | "claude_reset_credits") {
    save({ [key]: !flagOn(key) } as HudPrefs);
  }

  const moreProviders = providers.filter((p) => !p.detected);
  const flags: { key: "show_unavailable" | "show_devstats" | "chart_cost" | "claude_reset_credits"; label: string }[] = [
    { key: "show_unavailable", label: t("usage.hud.flagUnavailable") },
    { key: "show_devstats", label: t("usage.hud.flagDevstats") },
    { key: "chart_cost", label: t("usage.hud.flagChartCost") },
    { key: "claude_reset_credits", label: t("usage.hud.flagResetCredits") },
  ];

  return (
    <section className="panel">
      <header className="panel-head">
        <h2>{t("usage.hud.prefsTitle")}</h2>
        <button className="panel-link" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
          {open ? t("usage.hud.prefsHide") : t("usage.hud.prefsShow")}
        </button>
      </header>
      {open && (
        <div className="panel-body hud-prefs">
          <div className="hud-prefs-col">
            <h3>{t("usage.hud.orderTitle")}</h3>
            <p className="hud-prefs-hint">{t("usage.hud.orderHint")}</p>
            <div className="work-controls" style={{ gap: 6, marginBottom: 8 }}>
              <button type="button" className="hud-mini-btn" onClick={() => save({ hidden: [] })}>{t("usage.hud.defaultVisible")}</button>
              <button type="button" className="hud-mini-btn" onClick={() => save({ hidden: [SHOW_ALL_HIDDEN_SENTINEL] })}>{t("usage.hud.showAllProviders")}</button>
            </div>
            <ul className="hud-order-list">
              {rows.map((r) => {
                const hidden = r.type === "provider" && isHidden(r.provider);
                return (
                  <li
                    key={reactKey(r)}
                    className={hidden ? "hud-order-hidden" : ""}
                    draggable
                    onDragStart={() => setDragKey(reactKey(r))}
                    onDragOver={(e) => e.preventDefault()}
                    onDrop={() => {
                      const from = rows.find((x) => reactKey(x) === dragKey);
                      if (from) moveRow(from, r);
                      setDragKey(null);
                    }}
                    onDragEnd={() => setDragKey(null)}
                  >
                    <span className="hud-grip" aria-hidden="true">⠿</span>
                    <span className="hud-order-name">{rowLabel(r)}</span>
                    {r.type === "provider" && (
                      <label className="hud-hide">
                        <input
                          type="checkbox"
                          checked={!hidden}
                          onChange={(e) => toggleHidden(r.provider.instance, r.provider.provider, !e.target.checked)}
                        />
                        {t("usage.hud.showRow")}
                      </label>
                    )}
                  </li>
                );
              })}
            </ul>
          </div>

          <div className="hud-prefs-col">
            <h3>{t("usage.hud.groupsTitle")}</h3>
            {groups.length === 0 && <p className="empty">{t("usage.hud.noGroups")}</p>}
            {groups.map((g) => (
              <label key={g.key} className="hud-check">
                <input
                  type="checkbox"
                  checked={!isGroupCollapsed(prefs, g.key)}
                  onChange={() => toggleGroup(g.key)}
                />
                {g.name} <small>({g.members.length})</small>
              </label>
            ))}

            {moreProviders.length > 0 && (
              <>
                <h3>{t("usage.hud.moreTitle")}</h3>
                {moreProviders.map((p) => {
                  const override = prefs?.provider_overrides?.[p.provider] ?? prefs?.provider_overrides?.[p.instance];
                  const enabled = override ?? p.enabled;
                  return (
                    <label key={p.instance} className="hud-check">
                      <input
                        type="checkbox"
                        checked={Boolean(enabled)}
                        onChange={(e) => toggleOverride(p.provider, e.target.checked)}
                      />
                      {p.info.name} <small>{p.provider}</small>
                    </label>
                  );
                })}
              </>
            )}

            <h3>{t("usage.hud.flagsTitle")}</h3>
            {flags.map((f) => (
              <label key={f.key} className="hud-check">
                <input
                  type="checkbox"
                  checked={flagOn(f.key)}
                  onChange={() => toggleFlag(f.key)}
                />
                {f.label}
              </label>
            ))}
            <p className="hud-prefs-hint">
              {t("usage.hud.refreshEvery", { sec: Math.round(60000 / 1000) })}
            </p>
          </div>
        </div>
      )}
    </section>
  );
}
