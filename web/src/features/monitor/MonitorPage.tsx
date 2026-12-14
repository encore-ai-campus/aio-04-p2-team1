import { useEffect, useState } from "react";
import { useApi } from "../../api/hooks";
import { apiPost, newIdempotencyKey } from "../../api/client";
import type { Agent, Page } from "../../api/metrics";
import type { EventView, RunView } from "../../api/types";
import {
  fmtTime,
  RUN_STATUS_LABELS,
  runPillClass,
} from "../../components/common";
import { StackedBars } from "../../components/charts";
import { Icon } from "../../components/icons";
import { t } from "../../i18n";
import { monitorApi, MONITOR_POLL_MS } from "./api";
import {
  aggregateAgentStates,
  aggregateByClient,
  aggregateByModel,
  aggregateEventTypes,
  filterByUser,
  filterEventsByCutoff,
  filterRunsByCutoff,
  hourlyEventCounts,
  PALETTE,
  PERIODS,
  pct,
  summarizeRuns,
  type Period,
} from "./model";

export default function MonitorPage() {
  const [period, setPeriod] = useState<Period>("7d");
  const [manualMachine, setManualMachine] = useState("");
  const [manualModel, setManualModel] = useState("");
  const [manualMessage, setManualMessage] = useState("");
  const [manualSaving, setManualSaving] = useState(false);
  const machines = useApi<Page<{ id: string; name: string; owner_user_id?: string }>>("/api/v1/machines?limit=200", MONITOR_POLL_MS);
  const members = useApi<{ items: { user_id: string; display_name: string; email: string; role: string }[] }>("/api/v1/org/members", false);
  const [userFilter, setUserFilter] = useState("");
  const runs = useApi<Page<RunView>>(monitorApi.runs(), MONITOR_POLL_MS);
  const agents = useApi<Page<Agent>>(monitorApi.agents(), MONITOR_POLL_MS);
  const events = useApi<Page<EventView>>(monitorApi.events(), MONITOR_POLL_MS);

  const denied = [runs, agents, events].some((r) => r.status === 401 || r.status === 403);
  if (denied) {
    return (
      <div className="page-head">
        <h1>{t("monitor.titlePre")}<em>{t("monitor.titleEm")}</em></h1>
        <p className="notice" role="status">
          {t("monitor.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("monitor.loginPost")}
        </p>
      </div>
    );
  }

  // 클라이언트 측 기간 필터 — /runs·/events 엔드포인트에 from/to가 없어
  // 최근 수집 페이지(각 최대 200건) 안에서만 집계한다.
  const cutoff = Date.now() - PERIODS[period].hours * 3600_000;
  const machineOwners = new Map(
    (machines.data?.items ?? []).map((m) => [m.id, m.owner_user_id ?? ""]),
  );
  // 사용자 필터 드롭다운은 머신을 하나라도 소유한 사용자만 표시 —
  // 머신 없는 사용자는 수집 데이터를 낼 수 없어 선택 의미가 없다.
  const machineOwnerIds = new Set(
    [...machineOwners.values()].filter((id) => id !== ""),
  );
  const filterableMembers = (members.data?.items ?? []).filter((m) =>
    machineOwnerIds.has(m.user_id),
  );
  // 선택한 사용자의 머신이 모두 사라지면 옵션에서 빠진다 — 표시는 전체인데
  // 집계만 필터되는 어중간한 상태를 막기 위해 선택을 해제한다.
  useEffect(() => {
    if (userFilter && members.data && machines.data && !filterableMembers.some((m) => m.user_id === userFilter)) {
      setUserFilter("");
    }
  }, [userFilter, filterableMembers, members.data, machines.data]);
  const runItems = filterRunsByCutoff(
    filterByUser(runs.data?.items ?? [], machineOwners, userFilter), cutoff,
  );
  const eventItems = filterEventsByCutoff(
    filterByUser(events.data?.items ?? [], machineOwners, userFilter), cutoff,
  );
  const agentItems = filterByUser(agents.data?.items ?? [], machineOwners, userFilter);

  const {
    totalRuns, statusCounts, terminalCount, failedCount, cancelledCount,
    activeCount, failureRate, orderedStatuses,
  } = summarizeRuns(runItems);

  const modelRows = aggregateByModel(runItems);
  const clientRows = aggregateByClient(runItems);

  const { rows: typeRows, total: typeTotal } = aggregateEventTypes(eventItems);

  // 시간대 히스토그램은 선택 기간과 무관하게 "최근 24시간" 고정 —
  // 기간 필터 전 원본 events.items 전체를 버킷팅한다.
  const { counts: hourCounts, labels: hourLabels } = hourlyEventCounts(
    filterByUser(events.data?.items ?? [], machineOwners, userFilter),
  );

  const agentStateRows = aggregateAgentStates(agentItems);

  const refreshFailed =
    (runs.error && runs.data) || (agents.error && agents.data) || (events.error && events.data);

  const bootLoading = runs.loading && !runs.data;
  const bootError = runs.error && !runs.data;
  const periodLabel = PERIODS[period].label;

  return (
    <>
      <div className="page-head">
        <div className="page-head-main">
          <h1>{t("monitor.titlePre")}<em>{t("monitor.titleEm")}</em></h1>
          <p>
            {t("monitor.descPre")}<a href="#usage">{t("monitor.descLink")}</a>{t("monitor.descPost")}
          </p>
        </div>
      </div>

      <div className="usage-controls">
        <div className="work-controls" role="tablist" aria-label={t("monitor.periodAria")}>
          {(Object.keys(PERIODS) as Period[]).map((key) => (
            <button
              key={key}
              className={period === key ? "selected" : ""}
              onClick={() => setPeriod(key)}
              aria-pressed={period === key}
            >
              {PERIODS[key].label}
            </button>
          ))}
        </div>
        <div style={{ marginLeft: "auto", display: "flex", flexDirection: "column", alignItems: "flex-end", gap: 4 }}>
          <div className="work-controls" style={{ padding: 0 }}>
            <label>
              {t("monitor.userFilter")}{" "}
              <select
                value={userFilter}
                onChange={(event) => setUserFilter(event.target.value)}
                aria-label={t("monitor.userFilterAria")}
                style={{ minWidth: 240 }}
              >
                <option value="">{t("monitor.userAll")}</option>
                {filterableMembers.map((m) => (
                  <option key={m.user_id} value={m.user_id}>
                    {m.email || m.display_name || m.user_id}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <small className="usage-since">
            {t("monitor.summaryNote", { period: periodLabel })}
          </small>
          {runs.data?.meta && (
            <small className="usage-since">
              {t("runs.collectMeta", {
                shown: runs.data.meta.shown,
                total: runs.data.meta.total,
                last: fmtTime(runs.data.meta.last_observed_at),
              })}
            </small>
          )}
        </div>
      </div>

      <section className="panel">
        <header className="panel-head"><h2>{t("monitor.manualTitle")}</h2></header>
        <form className="panel-body manual-agent-form" onSubmit={async (event) => {
          event.preventDefault();
          setManualSaving(true);
          setManualMessage("");
          try {
            await apiPost("/api/v1/manual-agents", {
              machine_id: manualMachine,
              client_name: "codex",
              provider_family: "openai",
              surface: "cli",
              model_label: manualModel.trim(),
            }, { idempotencyKey: newIdempotencyKey() });
            setManualModel("");
            setManualMessage(t("monitor.manualSaved"));
          } catch {
            setManualMessage(t("monitor.manualFailed"));
          } finally {
            setManualSaving(false);
          }
        }}>
          <p>{t("monitor.manualHelp")}</p>
          <label>{t("monitor.manualMachine")}
            <select required value={manualMachine} onChange={(event) => setManualMachine(event.target.value)}>
              <option value="">{t("monitor.manualChoose")}</option>
              {(machines.data?.items ?? []).map((machine) =>
                <option key={machine.id} value={machine.id}>{machine.name}</option>)}
            </select>
          </label>
          <label>{t("monitor.manualModel")}
            <input required value={manualModel} onChange={(event) => setManualModel(event.target.value)} />
          </label>
          <button type="submit" disabled={manualSaving || !manualMachine}>{t("monitor.manualAdd")}</button>
          {manualMessage && <p role="status">{manualMessage}</p>}
        </form>
      </section>

      {bootLoading ? (
        <p className="empty" role="status">{t("common.loading")}</p>
      ) : bootError ? (
        <p className="empty" role="status">{t("monitor.bootFail")}</p>
      ) : (
        <>
          {refreshFailed && (
            <p className="notice" role="status">{t("monitor.staleSome")}</p>
          )}

          <section className="kpi-grid kpi-grid-6" aria-label={t("monitor.kpiAria")}>
            <KpiCard icon="play" tone="blue" label={t("monitor.kpiTotalRuns", { period: periodLabel })} value={String(totalRuns)} />
            <KpiCard icon="ring" tone="green" label={t("monitor.kpiActive")} value={String(activeCount)} />
            <KpiCard
              icon="bell"
              tone="purple"
              label={t("monitor.kpiFailCancel")}
              value={`${failedCount + cancelledCount} (${pct(failedCount + cancelledCount, terminalCount)})`}
            />
            <KpiCard
              icon="shield"
              tone="green"
              label={t("monitor.kpiFailRate")}
              value={failureRate != null ? `${(failureRate * 100).toFixed(1)}%` : "–"}
            />
            <KpiCard icon="message" tone="blue" label={t("monitor.kpiEvents", { period: periodLabel })} value={String(eventItems.length)} />
            <KpiCard icon="user" tone="purple" label={t("monitor.kpiClients")} value={String(clientRows.length)} />
          </section>

          <div className="usage-grid">
            <section className="panel">
              <header className="panel-head">
                <h2>{t("monitor.statusDist")} <small>{t("monitor.statusDistSub", { period: periodLabel, n: totalRuns })}</small></h2>
              </header>
              <div className="panel-body">
                {totalRuns > 0 && (
                  <div className="usage-pace" style={{ marginBottom: 14 }}>
                    <div><span>{t("monitor.stat.terminal")}</span><strong>{terminalCount}</strong></div>
                    <div><span>{t("monitor.stat.failed")}</span><strong>{failedCount}</strong></div>
                    <div><span>{t("monitor.stat.failRate")}</span><strong>{failureRate != null ? `${(failureRate * 100).toFixed(1)}%` : "–"}</strong></div>
                  </div>
                )}
                {totalRuns === 0 ? (
                  <p className="empty">{t("monitor.emptyRuns")}</p>
                ) : (
                  <table className="usage-table">
                    <thead>
                      <tr>
                        <th>{t("runs.f.status")}</th>
                        <th className="num">{t("monitor.th.count")}</th>
                        <th className="num">{t("monitor.th.share")}</th>
                        <th style={{ width: "30%" }} />
                      </tr>
                    </thead>
                    <tbody>
                      {orderedStatuses.map((s) => {
                        const count = statusCounts.get(s) ?? 0;
                        return (
                          <tr key={s}>
                            <td>
                              <span className={`pill ${runPillClass(s)}`}>
                                {RUN_STATUS_LABELS[s] ?? s}
                              </span>
                            </td>
                            <td className="num">{count}</td>
                            <td className="num">{pct(count, totalRuns)}</td>
                            <td>
                              <span className="usage-share-track" style={{ width: "100%" }}>
                                <i style={{ width: `${totalRuns ? (count / totalRuns) * 100 : 0}%`, background: "#099fff" }} />
                              </span>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                )}
              </div>
            </section>

            <section className="panel">
              <header className="panel-head">
                <h2>{t("monitor.modelTitle")} <small>{t("monitor.modelSub", { n: modelRows.length })}</small></h2>
              </header>
              <div className="panel-body" style={{ flex: 1, display: "flex", flexDirection: "column", justifyContent: "center" }}>
                {modelRows.length === 0 ? (
                  <p className="empty">{t("monitor.emptyAgg")}</p>
                ) : (
                  <table className="usage-table">
                    <thead>
                      <tr>
                        <th>{t("monitor.th.model")}</th>
                        <th className="num">{t("monitor.th.runs")}</th>
                        <th className="num">{t("monitor.th.successRate")}</th>
                        <th className="num">{t("monitor.stat.failed")}</th>
                        <th>{t("runs.f.lastObserved")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {modelRows.map(([model, agg]) => (
                        <tr key={model}>
                          <td>{model}</td>
                          <td className="num">{agg.total}</td>
                          <td className="num">
                            {pct(agg.completed, agg.reported)}
                            {" "}
                            <small>{t("monitor.reportedOf", { n: agg.reported, total: agg.total })}</small>
                          </td>
                          <td className="num">{agg.failed}</td>
                          <td style={{ whiteSpace: "nowrap" }}>{fmtTime(agg.lastSeen)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            </section>
          </div>

          <div className="usage-grid">
            <section className="panel">
              <header className="panel-head">
                <h2>{t("monitor.clientTitle")} <small>{t("monitor.clientSub", { n: clientRows.length })}</small></h2>
              </header>
              <div className="panel-body" style={{ flex: 1, display: "flex", flexDirection: "column", justifyContent: "center" }}>
                {clientRows.length === 0 ? (
                  <p className="empty">{t("monitor.emptyAgg")}</p>
                ) : (
                  <table className="usage-table">
                    <thead>
                      <tr>
                        <th>{t("monitor.th.client")}</th>
                        <th className="num">{t("monitor.th.runs")}</th>
                        <th className="num">{t("monitor.th.active")}</th>
                        <th className="num">{t("monitor.stat.failed")}</th>
                        <th className="num">{t("monitor.th.share")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {clientRows.map(([client, agg]) => (
                        <tr key={client}>
                          <td>{client}</td>
                          <td className="num">{agg.total}</td>
                          <td className="num">{agg.active}</td>
                          <td className="num">{agg.failed}</td>
                          <td className="num">
                            <span className="usage-share">
                              <span className="usage-share-track">
                                <i style={{ width: `${totalRuns ? (agg.total / totalRuns) * 100 : 0}%` }} />
                              </span>
                              {pct(agg.total, totalRuns)}
                            </span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            </section>

            <section className="panel">
              <header className="panel-head">
                <h2>{t("monitor.agentTitle")} <small>{t("monitor.agentSub", { n: agentItems.length })}</small></h2>
              </header>
              <div className="panel-body" style={{ flex: 1, display: "flex", flexDirection: "column", justifyContent: "center" }}>
                {agents.loading && !agents.data ? (
                  <p className="empty" role="status">{t("common.loading")}</p>
                ) : agents.error && !agents.data ? (
                  <p className="empty" role="status">{t("monitor.agentListFail")}</p>
                ) : agentStateRows.length === 0 ? (
                  <p className="empty">{t("monitor.agentEmpty")}</p>
                ) : (
                  <table className="usage-table">
                    <thead>
                      <tr>
                        <th>{t("monitor.th.connState")}</th>
                        <th className="num">{t("monitor.th.agentCount")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {agentStateRows.map(([state, count]) => (
                        <tr key={state}>
                          <td>{state}</td>
                          <td className="num">{count}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            </section>
          </div>

          <div className="usage-grid">
            <section className="panel">
              <header className="panel-head">
                <h2>{t("monitor.eventTypes")} <small>{t("monitor.eventSub", { n: typeRows.length, period: periodLabel })}</small></h2>
              </header>
              <div className="panel-body" style={{ flex: 1, display: "flex", flexDirection: "column", justifyContent: "center" }}>
                {typeRows.length === 0 ? (
                  <p className="empty">{t("monitor.emptyEvents")}</p>
                ) : (
                  <table className="usage-table">
                    <thead>
                      <tr>
                        <th>{t("monitor.th.type")}</th>
                        <th className="num">{t("monitor.th.count")}</th>
                        <th className="num">{t("monitor.th.share")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {typeRows.map(([type, count], i) => (
                        <tr key={type}>
                          <td>
                            <span className="usage-provider">
                              <i className="usage-swatch" style={{ background: PALETTE[i % PALETTE.length] }} />
                              {type}
                            </span>
                          </td>
                          <td className="num">{count}</td>
                          <td className="num">
                            <span className="usage-share">
                              <span className="usage-share-track">
                                <i style={{ width: `${typeTotal ? (count / typeTotal) * 100 : 0}%`, background: PALETTE[i % PALETTE.length] }} />
                              </span>
                              {pct(count, typeTotal)}
                            </span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            </section>

            <section className="panel">
              <header className="panel-head">
                <h2>{t("monitor.eventFlow")} <small>{t("monitor.eventFlowSub")}</small></h2>
              </header>
              <div className="panel-body" style={{ flex: 1, display: "flex", flexDirection: "column", justifyContent: "center" }}>
                {hourCounts.every((c) => c === 0) ? (
                  <p className="empty">{t("monitor.emptyFlow")}</p>
                ) : (
                  <StackedBars
                    labels={hourLabels}
                    series={[{ id: "events", name: t("monitor.seriesEvents"), color: "#099fff", values: hourCounts }]}
                  />
                )}
              </div>
            </section>
          </div>
        </>
      )}
    </>
  );
}

function KpiCard({
  icon,
  tone,
  label,
  value,
}: {
  icon: "play" | "ring" | "bell" | "shield" | "message" | "user";
  tone: string;
  label: string;
  value: string;
}) {
  return (
    <article className={`kpi-card ${tone}`}>
      <Icon name={icon} size={33} />
      <div>
        <div className="kpi-label">{label}</div>
        <div className="kpi-value">{value}</div>
      </div>
    </article>
  );
}
