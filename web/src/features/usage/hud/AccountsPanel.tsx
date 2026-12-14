import { useApi } from "../../../api/hooks";
import { fmtTime } from "../../../components/common";
import { t } from "../../../i18n";
import { hudApi, HUD_SLOW_POLL_MS, type HudAccount, type HudAccountsResponse, type HudPrefs, type HudProvider } from "./api";
import { fmtAccountPrice, fmtMonthlySums, iconIdFor, isDefaultVisibleProvider, isShowAllHidden, sumMonthlyPrices } from "./model";
import { ProviderBadge } from "./ProviderBadge";

/** 계정 정보 패널 — plan/월 가격/다음 결제일/크레딧 목록 + staleness 경고
 *  + 월 구독 합계. Accounts.swift·ScreenReadings 포팅 결과 표시. */
export function AccountsPanel({ providers, icons, prefs }: { providers: HudProvider[]; icons?: ReadonlySet<string>; prefs?: HudPrefs | null }) {
  const { data, loading, error } = useApi<HudAccountsResponse>(hudApi.accounts(), HUD_SLOW_POLL_MS);

  const infoOf = (key: string) =>
    providers.find((p) => p.provider === key || p.instance === key)?.info;
  const hiddenList = prefs?.hidden ?? [];
  const showAll = isShowAllHidden(hiddenList);
  const useDefault = hiddenList.length === 0;
  const hidden = new Set(hiddenList);
  const visibleAccount = (key: string) => {
    if (showAll) return true;
    const p = providers.find((x) => x.provider === key || x.instance === key);
    if (useDefault) {
      if (p) return isDefaultVisibleProvider(p);
      const id = key.toLowerCase();
      return ["claude", "codex", "antigravity"].some((n) => id === n || id.startsWith(`${n}-`) || id.startsWith(`${n}_`));
    }
    if (p && (hidden.has(p.instance) || hidden.has(p.provider))) return false;
    return !hidden.has(key);
  };
  const accounts = Object.entries(data?.accounts ?? {}).filter(([key]) => visibleAccount(key));
  const visibleMonthlySums = sumMonthlyPrices(accounts.map(([, acc]) => acc));

  return (
    <section className="panel">
      <header className="panel-head">
        <h2>
          {t("usage.hud.accountsTitle")}{" "}
          <small>{t("usage.hud.accountsSub", { n: accounts.length })}</small>
        </h2>
        <span className="hud-head-actions">
          {visibleMonthlySums && (
            <small className="hud-monthly-sum">
              {t("usage.hud.monthlySum")} <strong>{fmtMonthlySums(visibleMonthlySums)}</strong>
            </small>
          )}
          <a className="panel-link" href={hudApi.eventsExport()} download>
            {t("usage.hud.exportEvents")}
          </a>
        </span>
      </header>
      <div className="panel-body">
        {loading && !data ? (
          <p className="empty" role="status">{t("common.loading")}</p>
        ) : error && !data ? (
          <p className="empty" role="status">{t("usage.hud.accountsFail")}</p>
        ) : !accounts.length ? (
          <p className="empty">{t("usage.hud.accountsEmpty")}</p>
        ) : (
          <div className="hud-accounts">
            {accounts.map(([key, acc]) => (
              <AccountCard key={key} accountKey={key} account={acc} info={infoOf(key)} icons={icons} />
            ))}
          </div>
        )}
      </div>
    </section>
  );
}

function AccountCard({
  accountKey,
  account: acc,
  info,
  icons,
}: {
  accountKey: string;
  account: HudAccount;
  info?: { name: string; monogram: string; color_hex: string };
  icons?: ReadonlySet<string>;
}) {
  const color = info?.color_hex || "#5a7184";
  const price = fmtAccountPrice(acc);
  const credits = acc.credits ?? [];
  return (
    <article className="hud-account">
      <header className="hud-account-head">
        <ProviderBadge
          className="hud-mono hud-mono-sm"
          iconId={iconIdFor(accountKey)}
          icons={icons}
          monogram={info?.monogram || accountKey.slice(0, 1).toUpperCase()}
          color={color}
        />
        <strong>{info?.name ?? accountKey}</strong>
        {acc.plan && <span className="hud-plan">{acc.plan}</span>}
      </header>
      <dl className="hud-account-meta">
        <div><dt>{t("usage.hud.th.price")}</dt><dd>{price ? `${price}/mo` : "–"}</dd></div>
        <div><dt>{t("usage.hud.th.nextBill")}</dt><dd>{acc.next_bill ? fmtTime(acc.next_bill) : "–"}</dd></div>
        {acc.source && <div><dt>{t("usage.hud.th.source")}</dt><dd>{acc.source}</dd></div>}
      </dl>
      {acc.from_screen && acc.from_screen.length > 0 && (
        <div className="hud-from-screen">
          {t("usage.hud.fromScreen")} {acc.from_screen.join(", ")}
        </div>
      )}
      {acc.stale_text && <div className="hud-stale">{acc.stale_text}</div>}
      {credits.length > 0 && (
        <ul className="hud-credits">
          {credits.map((c, i) => (
            <li key={`${c.title}-${i}`}>
              <span>{c.title}</span>
              {c.amount && <b>{c.amount}</b>}
              {c.expires && <small>{t("usage.hud.expires")} {fmtTime(c.expires)}</small>}
            </li>
          ))}
        </ul>
      )}
    </article>
  );
}
