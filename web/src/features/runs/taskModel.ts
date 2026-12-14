/** 작업 목록 조회 응답의 방어적 파싱 — 비정형 필수 구조는 null로 돌린다. */

export interface TaskItem {
  content: string;
  /** 알려진 값 외 원시 상태도 변형 없이 보존한다. */
  status: string;
}

export interface TaskPhase {
  name: string;
  tasks: TaskItem[];
}

export interface TaskProgress {
  done: number;
  total: number;
}

export type TasksModel =
  | {
      collectionState: "collected";
      agentClient: string | null;
      phases: TaskPhase[];
      progress: TaskProgress | null;
      truncated: boolean;
      fingerprint: string | null;
      sourceObservedAt: string | null;
      updatedAt: string | null;
    }
  | {
      collectionState: "not_available";
      phases: null;
      progress: null;
    }
  | {
      collectionState: "unsupported";
      phases: null;
      progress: null;
    };

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function optionalString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

function parseProgress(value: unknown): TaskProgress | null {
  if (!isRecord(value)) return null;
  const { done, total } = value;
  if (
    typeof done !== "number" || !Number.isInteger(done) || done < 0 ||
    typeof total !== "number" || !Number.isInteger(total) || total < 0
  ) {
    return null;
  }
  return { done, total };
}

function parseTask(value: unknown): TaskItem | null {
  if (!isRecord(value)) return null;
  if (typeof value.content !== "string" || typeof value.status !== "string") return null;
  if (!value.content.trim() || !value.status.trim()) return null;
  // content는 식별자이고 status는 미지 값 보존 계약이라 표시용으로 다듬지 않는다.
  return { content: value.content, status: value.status };
}

function parsePhase(value: unknown): TaskPhase | null {
  if (!isRecord(value) || typeof value.name !== "string" || !Array.isArray(value.tasks)) {
    return null;
  }
  const tasks: TaskItem[] = [];
  for (const item of value.tasks) {
    const task = parseTask(item);
    if (!task) return null;
    tasks.push(task);
  }
  return { name: value.name.trim(), tasks };
}

/** `/runs/{id}/tasks` 응답을 화면 모델로 변환한다.
 *  필수 구조가 계약과 다르면 null — 렌더러는 절대 예외로 죽지 않는다. */
export function parseTasksResponse(payload: unknown): TasksModel | null {
  if (!isRecord(payload)) return null;
  const state = payload.collection_state;
  if (state !== "collected" && state !== "not_available" && state !== "unsupported") {
    return null;
  }

  if (state !== "collected") {
    const carriesList = payload.phases !== null && payload.phases !== undefined;
    const carriesProgress = payload.progress !== null && payload.progress !== undefined;
    if (carriesList || carriesProgress) return null;
    return { collectionState: state, phases: null, progress: null };
  }

  if (!Array.isArray(payload.phases)) return null;
  const phases: TaskPhase[] = [];
  for (const item of payload.phases) {
    const phase = parsePhase(item);
    if (!phase) return null;
    phases.push(phase);
  }

  return {
    collectionState: "collected",
    agentClient: optionalString(payload.agent_client),
    phases,
    progress: parseProgress(payload.progress),
    truncated: payload.truncated === true,
    fingerprint: optionalString(payload.fingerprint),
    sourceObservedAt: optionalString(payload.source_observed_at),
    updatedAt: optionalString(payload.updated_at),
  };
}

/** closed 의미론 — contracts/tasks-api.md의 done = completed + abandoned. */
export function isTaskDone(status: string): boolean {
  return status === "completed" || status === "abandoned";
}

export function phaseProgress(phase: TaskPhase): TaskProgress {
  return {
    done: phase.tasks.filter((task) => isTaskDone(task.status)).length,
    total: phase.tasks.length,
  };
}

export function tasksProgress(phases: TaskPhase[]): TaskProgress {
  return phases.reduce<TaskProgress>(
    (acc, phase) => {
      const progress = phaseProgress(phase);
      return { done: acc.done + progress.done, total: acc.total + progress.total };
    },
    { done: 0, total: 0 },
  );
}

/** 상태는 화면 클래스에만 매핑하고, 미지 값은 원시 status를 따로 보존한다. */
export function taskStatusClass(status: string): string {
  if (status === "pending") return "task-status-pending";
  if (status === "in_progress") return "task-status-in-progress";
  if (status === "completed") return "task-status-completed";
  if (status === "abandoned") return "task-status-abandoned";
  return "task-status-unknown";
}
