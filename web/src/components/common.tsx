import { useEffect, useRef, type ReactNode } from "react";
import type { RunView } from "../api/types";
import { labelMap, localeTag, t } from "../i18n";

/** 페이지 컴포넌트들이 공유하는 포맷터·라벨·소형 컴포넌트.
 *  페이지별로 의미가 다른 것(예: AuditPage의 decision pillClass,
 *  SessionsPage의 'ended' 세션 상태)은 각 페이지에 로컬로 남긴다. */

export function dash(value: string | number | null | undefined): string {
  return value == null || value === "" ? "–" : String(value);
}

export function fmtTime(iso: string | null | undefined): string {
  if (!iso) return "–";
  const date = new Date(iso);
  return Number.isNaN(date.getTime())
    ? "–"
    : // 명시 필드 + timeZoneName — UTC 저장값을 보는 사람의 로컬
      // 타임존+지역 약칭(KST 등)으로 표시한다.
      date.toLocaleString(localeTag(), {
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
        timeZoneName: "short",
      });
}

/** 시각만 — 이벤트 스트림 등 좁은 공간용. HH:MM:SS 한 줄 표기. */
export function fmtClock(iso: string | null | undefined): string {
  if (!iso) return "–";
  const date = new Date(iso);
  return Number.isNaN(date.getTime())
    ? "–"
    : date.toLocaleTimeString(localeTag(), { hour12: false });
}

export function fmtTokens(n: number | null | undefined): string {
  if (n == null) return "–";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}

export function shortHash(hash: string | null | undefined): string {
  const h = hash || "";
  if (!h) return "–";
  return h.length > 14 ? `${h.slice(0, 12)}…` : h;
}

/** run의 표시용 모델명 — fallback은 호출부 문맥에 맞게 지정한다. */
export function modelOf(run: RunView, fallback = "–"): string {
  return run.response_model || run.requested_model || fallback;
}

const EFFORT_LABELS: Record<string, string> = { low: "Low", medium: "Medium", high: "High" };

/** 모델명 옆에 관측된 추론 강도를 붙인 표시용 문자열 — 예: "gpt-6-sol (Low)".
 *  강도가 low/medium/high가 아니면(미관측·미지 값) 모델명만 돌려준다. */
export function modelWithEffort(
  run: { response_model?: string | null; requested_model?: string | null; reasoning_effort?: string | null },
  fallback = "–",
): string {
  const model = run.response_model || run.requested_model;
  if (!model) return fallback;
  const key = (run.reasoning_effort ?? "").toLowerCase();
  const effort = EFFORT_LABELS[key];
  if (!effort) return model;
  // Antigravity는 모델 id 끝에 강도가 붙어 올 수 있다(예: claude-sonnet-5-5-medium) —
  // 괄호 표기와 중복되므로 같은 접미사만 떼고 보여준다. 저장값은 바꾸지 않는다.
  const base = model.toLowerCase().endsWith(`-${key}`) ? model.slice(0, -(key.length + 1)) : model;
  return `${base} (${effort})`;
}

/** run 상태 → 통일된 pill 톤.
 *  작업 중=초록(running), 승인 대기=노랑(waiting), 실패=빨강(planning),
 *  완료·취소·미확인=회색(end), 대기(queued/idle/waiting_input)=청록(start). */
export function runPillClass(status: string): string {
  if (status === "running") return "running";
  if (status === "waiting_approval") return "waiting";
  if (status === "completed" || status === "cancelled" || status === "unknown") return "end";
  if (status === "failed") return "planning";
  return "start"; // queued / idle / waiting_input
}

export const RUN_STATUSES = [
  "unknown", "idle", "queued", "running", "waiting_input",
  "waiting_approval", "completed", "failed", "cancelled",
] as const;

/** run 상태 → 표시 라벨. getter 기반이라 언어 토글에 반응한다. */
export const RUN_STATUS_LABELS: Record<string, string> = labelMap(RUN_STATUSES, "runStatus");

/** 승인 결정 상태 라벨 — OperationsPage 표시용. */
export const DECISION_LABELS: Record<string, string> = labelMap(
  ["pending", "approved", "rejected", "expired", "invalidated"] as const,
  "decision",
);

export function FieldTable({ rows }: { rows: [string, ReactNode][] }) {
  return (
    <table className="usage-table">
      <tbody>
        {rows.map(([label, value]) => (
          <tr key={label}>
            <th style={{ width: "34%" }}>{label}</th>
            <td style={{ overflowWrap: "anywhere" }}>{value}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** 조건부 모달을 제거할 때도 열기 버튼으로 키보드 포커스를 돌려준다. */
export function useDialogFocus(open: boolean) {
  const ref = useRef<HTMLDialogElement | null>(null);
  useEffect(() => {
    const dialog = ref.current;
    if (!open || !dialog) return;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (!dialog.open) dialog.showModal();
    return () => {
      if (dialog.open) dialog.close();
      if (opener?.isConnected) opener.focus({ preventScroll: true });
    };
  }, [open]);
  return ref;
}

/** 공용 모달 — App.tsx에서 이전. 네이티브 <dialog> 기반. */
export function Modal({
  title,
  close,
  children,
  className,
}: {
  title: string;
  close: () => void;
  children: ReactNode;
  className?: string;
}) {
  const dialogRef = useDialogFocus(true);
  return (
    <dialog
      className={className}
      aria-label={title}
      ref={dialogRef}
      onCancel={(event) => {
        event.preventDefault();
        close();
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget) close();
      }}
    >
      <div className="dialog-content">
        <header className="panel-head">
          <h2>{title}</h2>
          <button className="dialog-close" onClick={close} aria-label={t("common.close")}>
            ✕
          </button>
        </header>
        <div className="panel-body">{children}</div>
      </div>
    </dialog>
  );
}
