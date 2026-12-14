import { active, terminal, type Run } from "../api/metrics";
import { t } from "../i18n";
import { RUN_STATUS_LABELS } from "./common";
import { Icon } from "./icons";
import { elapsed } from "./WorkTable";

// [라벨 키, 상세(키 또는 고유명), 아이콘] — 상세는 "pipe." 접두사면 t() 조회.
const stepDefs = [
  ["pipe.step1", "pipe.detail1", "refresh"],
  ["pipe.step2", "Planner", "check"],
  ["pipe.step3", "Claude", "check"],
  ["pipe.step4", "MCP / Tool", "ring"],
  ["pipe.step5", "Review", "shield"],
  ["pipe.step6", "Security", "shield"],
  ["pipe.step7", "Output", "spark"],
] as const;

export default function Pipeline({ run }: { run?: Run }) {
  const id = run?.session_external_id || run?.session_id || "–";
  // 세션이 종료됐거나 진행이 확인되지 않는(unknown/idle) run은 시간을 멈춘다.
  const ticking = run ? !run.session_ended_at && (active.has(run.status) || run.status === "queued") : false;
  const endedAt = run
    ? terminal.has(run.status)
      ? run.last_observed_at || run.session_ended_at || run.updated_at
      : run.session_ended_at || (ticking ? null : run.last_observed_at || run.updated_at)
    : null;
  const time = run ? elapsed(run.created_at, endedAt ?? Date.now()) : "–";
  const pct = run?.status === "completed" ? 100 : null;
  const statusLabel = run
    ? Object.prototype.hasOwnProperty.call(RUN_STATUS_LABELS, run.status)
      ? RUN_STATUS_LABELS[run.status]
      : String(run.status)
    : null;
  // 단계 데이터(Planner/Coder/Review…)는 수집되지 않는다 — 완료만 마지막
  // 단계에 표시하고, 실패/취소는 상태 배지로만 알린다(실패 지점 추정 금지).
  const lastState = run?.status === "completed" ? "done" : "";
  return <section className="panel pipeline">
    <header className="panel-head"><h2>{t("pipe.title")} <small>{t("pipe.session", { id })}</small></h2>
      <div className="pipeline-summary">
        {statusLabel && <small>{t("pipe.status", { status: statusLabel })}　|　</small>}
        <small>{pct != null && `${t("pipe.progress", { pct })}　|　`}{t("pipe.elapsed", { time })}</small>
        {pct != null && <progress aria-label={t("pipe.progressAria")} value={pct} max={100} />}
      </div>
    </header>
    <ol className="pipeline-steps">
      {stepDefs.map(([labelKey, detail, icon], index) => {
        const state = index === stepDefs.length - 1 ? lastState : "";
        return <li className={`pipeline-step ${state}`} key={labelKey}><Icon name={icon} size={21} />{t(labelKey)}<small>({detail.startsWith("pipe.") ? t(detail) : detail})</small></li>;
      })}
    </ol>
  </section>;
}
