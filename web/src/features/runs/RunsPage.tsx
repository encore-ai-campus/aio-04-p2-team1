import { useEffect, useState } from "react";
import { apiGet } from "../../api/client";
import { useApi, useCursorStack } from "../../api/hooks";
import type { Page, RunView } from "../../api/types";
import {
  dash,
  FieldTable,
  fmtTime,
  fmtTokens,
  modelOf,
  RUN_STATUS_LABELS,
  runPillClass,
} from "../../components/common";
import { t } from "../../i18n";
import { Pager } from "../../components/Pager";
import { MachineField } from "../infra/MachineDirectory";
import { fmtSessionTime } from "../sessions/model";
import { runsApi, RUNS_POLL_MS, type RunDetail } from "./api";
import { fmtCost, parseRunFromHash, pick, pickTime, runHref } from "./model";
import StepTrace from "./StepTrace";
import TaskList from "./TaskList";

export function RunDetailPanel({
  runId,
  onClose,
  onNotFound,
}: {
  runId: string;
  onClose: () => void;
  onNotFound?: () => void;
}) {
  const detail = useApi<RunDetail>(runsApi.detail(runId), RUNS_POLL_MS);
  const run = detail.data?.run ?? null;
  const [tasksResponse, setTasksResponse] = useState<{ runId: string; data?: unknown; error: boolean } | null>(null);

  // detail의 기존 폴링이 성공할 때만 tasks를 함께 가져온다 — 별도 타이머를 만들지 않는다.
  useEffect(() => {
    if (!detail.data) return;
    const controller = new AbortController();
    void apiGet<unknown>(runsApi.tasks(runId), undefined, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setTasksResponse({ runId, data, error: false });
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setTasksResponse((previous) => previous?.runId === runId && "data" in previous
          ? { ...previous, error: true }
          : { runId, error: true });
      });
    return () => controller.abort();
  }, [detail.data, runId]);

  useEffect(() => {
    if (detail.status === 404 && onNotFound) onNotFound();
  }, [detail.status, onNotFound]);

  return (
    <section className="panel">
      <header className="panel-head">
        <h2>
          {t("runs.detailTitle")} <small>– {run ? (run.external_run_id || run.id) : runId}</small>
        </h2>
        <button className="panel-link" type="button" onClick={onClose}>{t("common.close")}</button>
      </header>
      <div className="panel-body">
        {detail.loading && !detail.data ? (
          <p className="empty" role="status">{t("runs.detailLoading")}</p>
        ) : detail.error && !detail.data ? (
          <p className="empty" role="status">{t("runs.detailFail")}</p>
        ) : run ? (
          <>
            <h3 style={{ fontSize: 14, margin: "8px 0 4px" }}>{t("runs.sectionRun")}</h3>
            <FieldTable rows={[
              [t("runs.f.internalId"), run.id],
              [t("runs.f.externalRunId"), dash(run.external_run_id)],
              [t("runs.f.status"), RUN_STATUS_LABELS[run.status] ?? run.status],
              [t("runs.f.model"), modelOf(run)],
              [t("runs.f.requestedModel"), dash(run.requested_model)],
              [t("runs.f.responseModel"), dash(run.response_model)],
              [t("runs.f.modelMatch"), run.requested_model && run.response_model
                ? t(run.requested_model === run.response_model
                  ? "runs.modelMatch.yes" : "runs.modelMatch.no")
                : t("runs.modelMatch.unknown")],
              [t("runs.f.modelEvidence"), dash(run.model_evidence)],
              [t("runs.f.project"), dash(run.project_id)],
              [t("runs.f.machine"), <MachineField key="m" id={run.machine_id} />],
              [t("runs.f.snapshot"), dash(run.snapshot_id)],
              [t("runs.f.version"), dash(run.version)],
              [t("runs.f.lastSource"), run.last_source_epoch || run.last_source_sequence != null
                ? `${dash(run.last_source_epoch)}#${dash(run.last_source_sequence)}`
                : "–"],
              [t("runs.f.created"), fmtTime(run.created_at)],
              [t("runs.f.updated"), fmtTime(run.updated_at)],
              [t("runs.f.lastObserved"), fmtTime(run.last_observed_at)],
            ]} />

            <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>{t("runs.sectionSession")}</h3>
            <FieldTable rows={[
              [t("runs.f.sessionId"), dash(run.session_id)],
              [t("runs.f.externalSessionId"), dash(run.session_external_id)],
              [t("runs.f.sessionProject"), pick(detail.data!.session, "project_id")],
              [t("runs.f.sessionStart"), pickTime(detail.data!.session, "started_at")],
              [t("runs.f.sessionEnd"), pickTime(detail.data!.session, "ended_at")],
              [t("runs.f.agent"), pick(detail.data!.agent, "display_name") !== "–" ? pick(detail.data!.agent, "display_name") : pick(detail.data!.agent, "client_name")],
              [t("runs.f.client"), pick(detail.data!.agent, "client_name")],
              [t("runs.f.provider"), pick(detail.data!.agent, "provider_family")],
              [t("runs.f.modelLabel"), pick(detail.data!.agent, "model_label")],
              [t("runs.f.registration"), pick(detail.data!.agent, "registration_mode")],
              [t("runs.f.lastConfirmed"), pickTime(detail.data!.agent, "last_confirmed_at")],
            ]} />

            {tasksResponse?.runId === runId && (
              "data" in tasksResponse ? (
                <>
                  <TaskList data={tasksResponse.data} />
                  {tasksResponse.error && (
                    <p className="notice" role="status">{t("common.staleDetail")}</p>
                  )}
                </>
              ) : tasksResponse.error ? (
                <>
                  <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>{t("runs.tasksTitle")}</h3>
                  <p className="empty" role="status">{t("common.detailFail")}</p>
                </>
              ) : null
            )}

            <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>{t("runs.sectionSnapshot")}</h3>
            <FieldTable rows={[
              [t("runs.f.snapshotId"), dash(detail.data!.configuration.snapshot_id)],
              [t("runs.f.configHash"), dash(detail.data!.configuration.configuration_hash)],
              [t("runs.f.machine"), <MachineField key="m" id={detail.data!.configuration.machine_id} />],
              [t("runs.f.observedAt"), fmtTime(detail.data!.configuration.observed_at)],
            ]} />

            <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>
              {t("runs.usageTitle")} <small>{t("runs.usageSub", { n: detail.data!.usage.length })}</small>
            </h3>
            {detail.data!.usage.length === 0 ? (
              <p className="empty">{t("runs.usageEmpty")}</p>
            ) : (
              <div className="table-frame">
                <table className="usage-table">
                  <thead>
                    <tr>
                      <th>{t("runs.th.timeUtc")}</th>
                      <th className="num">{t("runs.th.input")}</th>
                      <th className="num">{t("runs.th.output")}</th>
                      <th className="num">{t("runs.th.cache")}</th>
                      <th>{t("runs.th.cost")}</th>
                      <th>{t("runs.th.evidence")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {detail.data!.usage.map((u) => (
                      <tr key={u.id}>
                        <td className="td-mono">{fmtSessionTime(u.created_at)}</td>
                        <td className="num td-mono">{fmtTokens(u.input_tokens)}</td>
                        <td className="num td-mono">{fmtTokens(u.output_tokens)}</td>
                        <td className="num td-mono">{fmtTokens(u.cached_tokens)}</td>
                        <td className="td-mono">{fmtCost(u.estimated_cost, u.currency)}</td>
                        <td className="td-mono td-muted">{dash(u.evidence)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            <StepTrace events={detail.data!.history} />
            {detail.error && (
              <p className="notice" role="status">{t("common.staleDetail")}</p>
            )}
          </>
        ) : null}
      </div>
    </section>
  );
}

const WAITING_GROUP = "__waiting__";
const WAITING_SET = new Set(["idle", "queued", "waiting_input"]);
const RUN_FILTER_OPTIONS = [
  { value: "running", labelKey: "runStatus.running" },
  { value: WAITING_GROUP, labelKey: "runStatus.idle" },
  { value: "waiting_approval", labelKey: "runStatus.waiting_approval" },
  { value: "completed", labelKey: "runStatus.completed" },
  { value: "failed", labelKey: "runStatus.failed" },
  { value: "cancelled", labelKey: "runStatus.cancelled" },
  { value: "unknown", labelKey: "runStatus.unknown" },
] as const;

export default function RunsPage({ embedded = false }: { embedded?: boolean }) {
  const [status, setStatus] = useState("");
  const { cursor, canPrev, push, pop, reset } = useCursorStack();
  const [selectedId, setSelectedId] = useState<string | null>(() =>
    parseRunFromHash(location.hash),
  );
  const [goneNotice, setGoneNotice] = useState(false);

  const isWaitingGroup = status === WAITING_GROUP;
  const list = useApi<Page<RunView>>(
    runsApi.list({
      status: isWaitingGroup ? "" : status,
      cursor,
      limit: isWaitingGroup ? 200 : undefined,
    }),
    RUNS_POLL_MS,
  );

  // 딥링크 동기화 — "#runs?run=..." 진입/이동 시 선택을 맞춘다.
  useEffect(() => {
    const sync = () => setSelectedId(parseRunFromHash(location.hash));
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);

  const openRun = (id: string) => {
    setSelectedId(id);
    setGoneNotice(false);
    // replaceState — 뒤로가기에 선택 이력이 쌓이지 않게.
    window.history.replaceState(null, "", runHref(id));
  };

  const closeRun = () => {
    setSelectedId(null);
    window.history.replaceState(null, "", "#runs");
  };

  const denied = list.status === 401 || list.status === 403;
  if (denied) {
    return (
      <>
        {!embedded && (
          <div className="page-head">
            <div className="page-head-main">
              <h1>{t("runs.titlePre")}<em>{t("runs.titleEm")}</em></h1>
            </div>
          </div>
        )}
        <p className="notice" role="status">
          {t("runs.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("runs.loginPost")}
        </p>
      </>
    );
  }

  const rawItems = list.data?.items ?? [];
  const baseItems = rawItems.filter(
    (item) =>
      item.client_name !== "local-agent" &&
      item.client_name !== "agentcenter-runtime" &&
      !item.session_external_id?.startsWith("host:") &&
      !item.session_external_id?.startsWith("runtime:") &&
      !(item as { is_review_thread?: boolean }).is_review_thread,
  );
  const items = isWaitingGroup
    ? baseItems.filter((item) => WAITING_SET.has(item.status))
    : baseItems;
  const next = list.data?.next_cursor ?? null;

  return (
    <>
      {!embedded && (
        <div className="page-head">
          <div className="page-head-main">
            <h1>{t("runs.titlePre")}<em>{t("runs.titleEm")}</em></h1>
            <p>{t("runs.desc")}</p>
          </div>
        </div>
      )}

      <section className="panel-section">
        <div className="panel-section-head">
          <div className="panel-section-title">
            <h2>{t("runs.listTitle")}</h2>
            {list.data?.meta ? (
              <span className="panel-section-meta">
                {t("runs.collectMeta", {
                  shown: list.data.meta.shown,
                  total: list.data.meta.total,
                  last: fmtSessionTime(list.data.meta.last_observed_at),
                })}
              </span>
            ) : (
              <span className="panel-section-meta">{t("runs.listSub")}</span>
            )}
          </div>
          <div className="work-controls" style={{ padding: 0 }}>
            <label>
              {t("runs.f.status")}{" "}
              <select
                value={status}
                onChange={(event) => {
                  setStatus(event.target.value);
                  reset();
                }}
                aria-label={t("runs.statusFilter")}
              >
                <option value="">{t("common.all")}</option>
                {RUN_FILTER_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>{t(opt.labelKey)}</option>
                ))}
              </select>
            </label>
            {(canPrev || next) && (
              <Pager
                canPrev={canPrev}
                canNext={Boolean(next)}
                loading={list.loading}
                onPrev={pop}
                onNext={() => push(next)}
              />
            )}
          </div>
        </div>

        {list.loading && !list.data ? (
          <p className="empty" role="status">{t("common.loading")}</p>
        ) : list.error && !list.data ? (
          <p className="empty" role="status">{t("runs.listFail")}</p>
        ) : items.length === 0 ? (
          <p className="empty">
            {status
              ? t("runs.emptyStatus", {
                  status: isWaitingGroup ? t("runStatus.idle") : (RUN_STATUS_LABELS[status] ?? status),
                })
              : t("runs.empty")}
          </p>
        ) : (
          <div className="table-frame">
            <table className="usage-table">
              <thead>
                <tr>
                  <th>{t("runs.f.status")}</th>
                  <th>{t("runs.th.taskProgress")}</th>
                  <th>{t("runs.th.workId")}</th>
                  <th>{t("runs.f.client")}</th>
                  <th>{t("runs.f.model")}</th>
                  <th>{t("runs.th.session")}</th>
                  <th>{t("runs.f.lastObserved")}</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr
                    key={item.id}
                    onClick={() => openRun(item.id)}
                    style={{ cursor: "pointer" }}
                    aria-selected={selectedId === item.id}
                  >
                    <td>
                      <span className={`pill ${runPillClass(item.status)}`}>
                        {RUN_STATUS_LABELS[item.status] ?? item.status}
                      </span>
                    </td>
                    <td>
                      {item.task_progress != null && item.task_progress.total > 0 && (
                        <span className="pill task-progress">
                          {t("runs.taskProgress", {
                            done: item.task_progress.done,
                            total: item.task_progress.total,
                          })}
                        </span>
                      )}
                    </td>
                    <td title={item.external_run_id ?? item.id} className="td-id">
                      {dash(item.external_run_id) !== "–" ? item.external_run_id : item.id}
                    </td>
                    <td className="td-mono td-muted">{dash(item.client_name)}</td>
                    <td title={modelOf(item)} className="td-secondary">{modelOf(item)}</td>
                    <td title={item.session_title || item.session_external_id || ""} className="td-secondary">
                      {dash(item.session_title || item.session_external_id)}
                    </td>
                    <td className="td-mono td-muted">{fmtSessionTime(item.last_observed_at || item.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {list.error && list.data && (
          <p className="notice" role="status">{t("common.staleList")}</p>
        )}
        {goneNotice && (
          <p className="notice" role="status">{t("runs.goneNotice")}</p>
        )}
      </section>

      {selectedId && (
        <RunDetailPanel
          runId={selectedId}
          onClose={closeRun}
          onNotFound={() => {
            setSelectedId(null);
            setGoneNotice(true);
            window.history.replaceState(null, "", "#runs");
          }}
        />
      )}
    </>
  );
}
