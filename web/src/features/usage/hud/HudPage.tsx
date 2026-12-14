import { useEffect, useMemo, useRef, useState } from "react";
import { useApi } from "../../../api/hooks";
import { t } from "../../../i18n";
import {
  hudApi,
  HUD_POLL_MS,
  HUD_SLOW_POLL_MS,
  putHudPrefs,
  type HudPrefs,
  type HudProvidersResponse,
  type HudStatusResponse,
} from "./api";
import { AccountsPanel } from "./AccountsPanel";
import { AlertsFeed } from "./AlertsFeed";
import { DevStatsStrip } from "./DevStatsStrip";
import { hudRows } from "./model";
import { PrefsBar } from "./PrefsBar";
import { ProviderGrid } from "./ProviderGrid";
import { TokensSection } from "./TokensSection";

/** 토큰 사용량 HUD(spec 011) — phosphor-hud 포팅 페이지.
 *  providers 폴링 60s, prefs는 GET 후 변경 시 PUT. */
export default function HudPage() {
  const providersRes = useApi<HudProvidersResponse>(hudApi.providers(), HUD_POLL_MS);
  const statusRes = useApi<HudStatusResponse>(hudApi.status(), HUD_POLL_MS);
  const prefsRes = useApi<HudPrefs | { prefs?: HudPrefs }>(hudApi.prefs(), HUD_SLOW_POLL_MS);

  // 서버 폴링값과 로컬 낙관적 수정을 합성 — PUT 응답/에러 시 재조회된다.
  const [prefsLocal, setPrefsLocal] = useState<HudPrefs | null>(null);
  const [saveError, setSaveError] = useState(false);
  const serverPrefs = useMemo<HudPrefs | null>(() => {
    const raw = prefsRes.data;
    if (!raw) return null;
    // 계약이 플랫/래핑 어느 쪽이든 흡수한다.
    return ("prefs" in raw && raw.prefs ? raw.prefs : raw) as HudPrefs;
  }, [prefsRes.data]);
  useEffect(() => {
    if (serverPrefs) setPrefsLocal(serverPrefs);
  }, [serverPrefs]);
  const prefs = prefsLocal ?? serverPrefs;
  const prefsRef = useRef<HudPrefs | null>(null);
  useEffect(() => {
    prefsRef.current = prefs;
  }, [prefs]);

  // PUT을 직렬화하고 patch를 최신 prefs에 머지한다 — 빠른 연속 변경이
  // stale 스냅샷으로 서로를 덮어쓰지 않게 한다.
  const saveQueue = useRef<Promise<void>>(Promise.resolve());
  const savePrefs = (patch: HudPrefs) => {
    const merged = { ...(prefsRef.current ?? {}), ...patch };
    prefsRef.current = merged;
    setPrefsLocal(merged);
    saveQueue.current = saveQueue.current
      .then(() => putHudPrefs(merged))
      .then((saved) => {
        prefsRef.current = saved;
        setPrefsLocal(saved);
        setSaveError(false);
      })
      .catch(() => {
        // 저장 실패 — 다음 폴링(120s) 때 서버 값으로 자연 복귀.
        prefsRef.current = serverPrefs;
        setPrefsLocal(serverPrefs);
        setSaveError(true);
      });
  };

  const providers = providersRes.data?.providers ?? [];
  // provider_overrides가 있으면 서버 enabled 대신 로컬 effective 값을 쓴다 —
  // PUT 왕복(최대 60s) 동안 스위치가 되돌아가지 않게 한다.
  const effProviders = useMemo(
    () =>
      providers.map((p) => {
        const ov =
          prefs?.provider_overrides?.[p.provider] ?? prefs?.provider_overrides?.[p.instance];
        return ov == null ? p : { ...p, enabled: ov };
      }),
    [providers, prefs?.provider_overrides],
  );
  const groups = providersRes.data?.groups ?? [];
  const visibleProviders = useMemo(
    () =>
      prefs?.show_unavailable === false
        ? effProviders.filter((p) => p.state !== "unavailable")
        : effProviders,
    [effProviders, prefs?.show_unavailable],
  );
  const iconIds = useMemo(
    () => new Set(providersRes.data?.icons ?? []),
    [providersRes.data?.icons],
  );
  const rows = useMemo(
    () => hudRows(visibleProviders, groups, prefs),
    [visibleProviders, groups, prefs],
  );
  const collapsed = useMemo(() => {
    // "group:google"/"google" 두 표기를 모두 허용하도록 양쪽 형태를 넣는다.
    const set = new Set<string>();
    for (const key of prefs?.collapsed_groups ?? []) {
      set.add(key);
      set.add(key.startsWith("group:") ? key.slice(6) : `group:${key}`);
    }
    return set;
  }, [prefs?.collapsed_groups]);

  const toggleGroup = (key: string) => {
    const set = new Set(prefsRef.current?.collapsed_groups ?? prefs?.collapsed_groups ?? []);
    const alt = key.replace(/^group:/, "");
    if (set.has(key) || set.has(alt)) {
      set.delete(key);
      set.delete(alt);
    } else {
      set.add(key);
    }
    savePrefs({ collapsed_groups: [...set] });
  };

  const toggleEnabled = (p: { provider: string; instance: string; enabled: boolean }) => {
    const cur = prefsRef.current?.provider_overrides ?? prefs?.provider_overrides ?? {};
    savePrefs({
      provider_overrides: { ...cur, [p.provider]: !p.enabled },
    });
  };

  if (providersRes.status === 401 || providersRes.status === 403) {
    return (
      <p className="notice" role="status">
        {t("usage.loginPre")}
        <a href="/api/v1/auth/oidc/login">{t("common.login")}</a>
        {t("usage.loginPost")}
      </p>
    );
  }

  const feeds = statusRes.data?.feeds ?? {};
  const feedEntries = Object.entries(feeds);

  return (
    <div className="hud-page">
      <section className="panel hud-providers-panel">
        <header className="panel-head">
          <h2>
            {t("usage.hud.providersTitle")}{" "}
            <small>{t("usage.hud.providersSub", { n: providers.length })}</small>
          </h2>
          {providersRes.latency != null && (
            <small className="hud-latency">{providersRes.latency}ms</small>
          )}
        </header>
        <div className="panel-body">
          {providersRes.loading && !providersRes.data ? (
            <p className="empty" role="status">{t("common.loading")}</p>
          ) : providersRes.error && !providersRes.data ? (
            <p className="empty" role="status">{t("usage.hud.providersFail")}</p>
          ) : (
            <ProviderGrid
              rows={rows}
              collapsed={collapsed}
              onToggleGroup={toggleGroup}
              onToggleEnabled={toggleEnabled}
              monthlyTotal={(prefs?.hidden?.length ?? 0) > 0 ? providersRes.data?.monthly_total : undefined}
              icons={iconIds}
            />
          )}
          {feedEntries.length > 0 && (
            <div className="hud-feeds">
              {feedEntries.map(([name, f]) => (
                <span key={name} className="hud-feed" title={f.error ?? name}>
                  {name}
                  {f.checked_at ? ` · ${new Date(f.checked_at).toLocaleTimeString()}` : ""}
                </span>
              ))}
            </div>
          )}
        </div>
      </section>

      <TokensSection providers={visibleProviders} costDefault={prefs?.chart_cost === true} />

      <div className="hud-two-col">
        <AccountsPanel providers={effProviders} icons={iconIds} prefs={prefs} />
        <AlertsFeed prefs={prefs} onSavePrefs={savePrefs} />
      </div>

      {prefs?.show_devstats !== false && <DevStatsStrip />}

      {saveError && <p className="notice" role="status">{t("usage.hud.prefsSaveFail")}</p>}
      <PrefsBar providers={effProviders} groups={groups} prefs={prefs} onSavePrefs={savePrefs} />
    </div>
  );
}
