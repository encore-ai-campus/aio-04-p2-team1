import type { EventView } from "../../api/types";
import { dash, fmtTime, RUN_STATUS_LABELS, runPillClass } from "../../components/common";
import { t } from "../../i18n";
import { fmtCost, payloadSummary, sortHistory } from "./model";

/** 실행 이벤트를 단계 목록으로 파생하는 순수 로직 + 단계 표 컴포넌트.
 *  run_step 이벤트는 수집된 단계 payload를 쓰고, 그 외 이벤트는 기존처럼
 *  실제 수집 필드만 요약한다 — 추정해 표시하지 않는다. */

export interface RunStep {
  stepKey: string;
  name: string;
  status: "completed" | "failed";
  durationMs: number | null;
  /** 0이면 재시도 없음. */
  attempt: number;
  error: string | null;
}

export interface TraceStep {
  id: string;
  at: string | null;
  type: string;
  detail: string;
  /** 직전 단계 대비 경과(ms) — 시각 역행·파싱 불가는 null. */
  deltaMs: number | null;
  /** run_step 이벤트에서 파싱한 단계 정보 — 그 외/비정상 payload는 null. */
  runStep: RunStep | null;
}

/** run_step payload를 방어적으로 파싱한다 — 이름·상태가 유효하지 않으면 null. */
export function parseRunStep(payload: unknown): RunStep | null {
  if (typeof payload !== "object" || payload === null || Array.isArray(payload)) {
    return null;
  }
  const p = payload as Record<string, unknown>;
  const name = typeof p.name === "string" ? p.name.trim() : "";
  const status =
    p.status === "completed" || p.status === "failed" ? p.status : null;
  if (!name || !status) return null;
  const durationMs =
    typeof p.duration_ms === "number" &&
    Number.isFinite(p.duration_ms) &&
    p.duration_ms >= 0
      ? p.duration_ms
      : null;
  const attempt =
    typeof p.attempt === "number" &&
    Number.isFinite(p.attempt) &&
    p.attempt > 0
      ? Math.floor(p.attempt)
      : 0;
  const errorText = typeof p.error === "string" ? p.error.trim() : "";
  return {
    stepKey: typeof p.step_key === "string" ? p.step_key : "",
    name,
    status,
    durationMs,
    attempt,
    error: errorText
      ? errorText.length > 160
        ? `${errorText.slice(0, 160)}…`
        : errorText
      : null,
  };
}

/** payload에 존재할 때만 표시 가능한 단계 세부 필드. */
const STEP_FIELDS = [
  "tool",
  "tool_name",
  "tool_call",
  "tool_result",
  "error",
  "retry",
  "retry_count",
];

const USAGE_FIELDS: [string, string][] = [
  ["input_tokens", "runs.th.input"],
  ["output_tokens", "runs.th.output"],
  ["cached_tokens", "runs.th.cache"],
  ["tool_calls", "runs.stepsToolCalls"],
];

/** 수집된 payload만으로 만드는 한 줄 요약. 없으면 "–". */
export function stepDetail(payload: Record<string, unknown>): string {
  const parts: string[] = [];
  const status = typeof payload.status === "string" ? payload.status : "";
  if (status) parts.push(RUN_STATUS_LABELS[status] ?? status);
  const doing = typeof payload.doing === "string" ? payload.doing.trim() : "";
  if (doing) parts.push(doing);

  const usage = USAGE_FIELDS.flatMap(([key, label]) => {
    const value = payload[key];
    return typeof value === "number" && Number.isFinite(value)
      ? [`${t(label)} ${value}`]
      : [];
  });
  const cost = fmtCost(
    typeof payload.estimated_cost === "string" ? payload.estimated_cost : null,
    typeof payload.currency === "string" ? payload.currency : null,
  );
  if (cost !== "–") usage.push(cost);
  if (usage.length) parts.push(usage.join(" · "));

  const model = [payload.response_model, payload.requested_model].find(
    (value) => typeof value === "string" && value.trim(),
  );
  if (typeof model === "string") parts.push(model);

  const text = parts.join(" · ");
  return text ? (text.length > 160 ? `${text.slice(0, 160)}…` : text) : "–";
}

/** 시간순 단계 목록. delta는 occurred_at(없으면 received_at) 기준. */
export function buildSteps(events: EventView[]): TraceStep[] {
  let previous: number | null = null;
  return sortHistory(events).map((event) => {
    const at = event.occurred_at || event.received_at || null;
    const ts = at ? Date.parse(at) : Number.NaN;
    const valid = Number.isFinite(ts);
    const delta = valid && previous !== null ? ts - previous : null;
    if (valid) previous = ts;
    return {
      id: event.id,
      at,
      type: event.type,
      detail: stepDetail(event.payload),
      deltaMs: delta !== null && delta >= 0 ? delta : null,
      runStep:
        event.type === "run_step" ? parseRunStep(event.payload) : null,
    };
  });
}

/** 경과 시간 라벨 — "1초 미만" / "5초" / "1분 5초" / "2분". */
export function fmtDelta(ms: number | null): string {
  if (ms === null) return "–";
  if (ms < 1000) return t("runs.deltaNow");
  const total = Math.floor(ms / 1000);
  if (total < 60) return t("runs.deltaSec", { n: total });
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return seconds
    ? t("runs.deltaMinSec", { n: minutes, s: seconds })
    : t("runs.deltaMin", { n: minutes });
}

/** 어떤 이벤트에도 도구/오류/재시도 필드가 없으면 true — 수집 갭 안내용. */
export function hasStepDetailGap(events: EventView[]): boolean {
  return !events.some(
    (event) =>
      event.type === "run_step" ||
      STEP_FIELDS.some((key) => key in (event.payload ?? {})),
  );
}

/** 서버가 실행 상세의 event history를 200건으로 자른다 — 상한에 닿으면
 *  이전 단계가 생략됐음을 알린다. */
export const HISTORY_LIMIT = 200;

/** 실행 이벤트를 시간순 단계 표로 보여 주고, 원문 payload는 접어서 유지한다. */
export default function StepTrace({ events }: { events: EventView[] }) {
  const steps = buildSteps(events);

  return (
    <>
      <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>
        {t("runs.stepsTitle")} <small>{t("runs.stepsSub", { n: steps.length })}</small>
      </h3>
      {steps.length === 0 ? (
        <p className="empty">{t("runs.eventsEmpty")}</p>
      ) : (
        <>
          {steps.length === 1 && (
            <p className="notice" role="status">{t("runs.stepsSingle", { n: steps.length })}</p>
          )}
          {events.length >= HISTORY_LIMIT && (
            <p className="notice" role="status">{t("runs.stepsTruncated", { n: HISTORY_LIMIT })}</p>
          )}
          <table className="usage-table">
            <thead>
              <tr>
                <th>{t("runs.th.timeUtc")}</th>
                <th>{t("runs.th.type")}</th>
                <th>{t("runs.th.detail")}</th>
                <th>{t("runs.th.delta")}</th>
              </tr>
            </thead>
            <tbody>
              {steps.map((step) => (
                <tr key={step.id}>
                  <td style={{ whiteSpace: "nowrap" }}>{fmtTime(step.at)}</td>
                  <td>{dash(step.type)}</td>
                  <td style={{ overflowWrap: "anywhere" }}>
                    {step.runStep ? (
                      <>
                        {step.runStep.name}{" "}
                        <span className={`pill ${runPillClass(step.runStep.status)}`}>
                          {RUN_STATUS_LABELS[step.runStep.status] ??
                            step.runStep.status}
                        </span>
                        {step.runStep.durationMs !== null && (
                          <> · {fmtDelta(step.runStep.durationMs)}</>
                        )}
                        {step.runStep.attempt > 0 && (
                          <> · {t("runs.stepRetry", { n: step.runStep.attempt })}</>
                        )}
                        {step.runStep.error && (
                          <span style={{ color: "#ff8f8f" }}>
                            {" "}
                            · {step.runStep.error}
                          </span>
                        )}
                      </>
                    ) : (
                      step.detail
                    )}
                  </td>
                  <td style={{ whiteSpace: "nowrap" }}>{fmtDelta(step.deltaMs)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {hasStepDetailGap(events) && (
            <p className="notice" role="status">{t("runs.stepsGap")}</p>
          )}
          <details style={{ marginTop: 8 }}>
            <summary>{t("runs.stepsRaw", { n: events.length })}</summary>
            <table className="usage-table">
              <thead>
                <tr>
                  <th>{t("runs.th.timeUtc")}</th>
                  <th>{t("runs.th.type")}</th>
                  <th>{t("runs.th.payload")}</th>
                </tr>
              </thead>
              <tbody>
                {events.map((event) => (
                  <tr key={event.id}>
                    <td style={{ whiteSpace: "nowrap" }}>
                      {fmtTime(event.occurred_at || event.received_at)}
                    </td>
                    <td>{dash(event.type)}</td>
                    <td title={payloadSummary(event.payload)} style={{ overflowWrap: "anywhere" }}>
                      {payloadSummary(event.payload)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </details>
        </>
      )}
    </>
  );
}
