import { labelMap, t } from "../../i18n";
import {
  parseTasksResponse,
  phaseProgress,
  taskStatusClass,
  tasksProgress,
  type TaskItem,
} from "./taskModel";

const TASK_STATUSES = ["pending", "in_progress", "completed", "abandoned"] as const;
const TASK_STATUS_LABELS: Record<string, string> = labelMap(TASK_STATUSES, "runs.taskStatus");

function statusMarker(status: string): string {
  if (status === "completed") return "✓";
  if (status === "in_progress") return "●";
  if (status === "abandoned") return "×";
  if (status === "pending") return "○";
  return "?";
}

function statusLabel(task: TaskItem): string {
  return TASK_STATUS_LABELS[task.status] ?? task.status;
}

/** Run 상세의 작업 목록 — 수집 상태 3치를 원인 단정 없이 구분 표시한다. */
export default function TaskList({ data }: { data: unknown }) {
  const model = parseTasksResponse(data);
  const collected = model?.collectionState === "collected" ? model : null;
  const progress = collected ? collected.progress ?? tasksProgress(collected.phases) : null;

  return (
    <>
      <h3 style={{ fontSize: 14, margin: "12px 0 4px" }}>
        {t("runs.tasksTitle")}
        {progress && progress.total > 0 && (
          <small> {t("runs.tasksSub", { done: progress.done, total: progress.total })}</small>
        )}
      </h3>
      {!model ? (
        <p className="empty">{t("runs.tasksMalformed")}</p>
      ) : model.collectionState === "not_available" ? (
        <p className="empty">{t("runs.tasksNotAvailable")}</p>
      ) : model.collectionState === "unsupported" ? (
        <p className="empty">{t("runs.tasksUnsupported")}</p>
      ) : model.phases.every((phase) => phase.tasks.length === 0) ? (
        <p className="empty">{t("runs.tasksCleared")}</p>
      ) : (
        <>
          {model.truncated && (
            <p className="notice" role="status">{t("runs.tasksTruncated")}</p>
          )}
          <div className="task-list">
            {model.phases.map((phase, phaseIndex) => {
              const phaseDone = phaseProgress(phase);
              return (
                <section className="task-phase" key={`${phaseIndex}-${phase.name}`}>
                  <header className="task-phase-head">
                    <h4>{phase.name || t("runs.tasksDefaultPhase")}</h4>
                    <span
                      className="task-phase-count"
                      aria-label={t("runs.tasksPhaseProgressAria", {
                        done: phaseDone.done,
                        total: phaseDone.total,
                      })}
                    >
                      {phaseDone.done}/{phaseDone.total}
                    </span>
                  </header>
                  <ul className="task-items">
                    {phase.tasks.map((task, taskIndex) => (
                      <li
                        className={`task-item ${taskStatusClass(task.status)}`}
                        key={`${taskIndex}-${task.content}`}
                      >
                        <span className="task-check" aria-hidden="true">{statusMarker(task.status)}</span>
                        <span className="task-content">{task.content}</span>
                        <span className="task-state" title={task.status}>{statusLabel(task)}</span>
                      </li>
                    ))}
                  </ul>
                </section>
              );
            })}
          </div>
        </>
      )}
    </>
  );
}
