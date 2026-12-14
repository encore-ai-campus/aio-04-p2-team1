import { t } from "../../i18n";
import type { Page, Run } from "../../api/metrics";

/** StalePanel 순수 로직 — API 경로·표시 라벨·무활동 시간 계산.
 *  서버 측 판정 규칙은 services/run_projection.py의
 *  STALE_RUN_INACTIVE_MINUTES/STALE_RUN_STATUSES와 동일해야 한다 —
 *  여기는 표시용 상수·포맷만 담당한다. */

export const STALE_LIMIT = 50;
export const STALE_POLL_MS = 15000;
/** 서버 STALE_RUN_INACTIVE_MINUTES와 동일 값 — 패널 부제 표기용. */
export const STALE_AFTER_MINUTES = 30;

/** 실행 상세 딥링크 빌더는 RunsPage와 같은 계약(#runs?run=...)을 쓴다. */
export { runHref } from "../runs/model";

export function staleApiPath(): string {
  const query = new URLSearchParams({ stale: "1", limit: String(STALE_LIMIT) });
  return `/api/v1/runs?${query.toString()}`;
}

/** 잘린 큐 안내 — meta.total이 있으면 남은 건수, 없고 next_cursor만
 *  있으면 개수 없이 "더 있음". 전부 표시 중이면 null. */
export function staleMoreLabel(data: Page<Run> | null | undefined): string | null {
  const shown = data?.items.length ?? 0;
  const total = data?.meta?.total;
  if (total != null && total > shown) return t("stale.more", { n: total - shown });
  if (data?.next_cursor) return t("stale.moreUnknown");
  return null;
}

/** 마지막 활동 시각 — last_observed_at이 비어 있으면 updated_at 폴백
 *  (서버의 COALESCE(NULLIF(last_observed_at,''), updated_at)와 동일 규칙). */
export function lastActivityAt(run: Run): string {
  return run.last_observed_at || run.updated_at;
}

/** 작업 표시명 — WorkTable.toWorkRow와 같은 우선순위. */
export function workLabel(run: Run): string {
  return run.external_run_id || run.session_external_id || run.id;
}

/** 무활동 시간 라벨 — "45분" / "3시간" / "2일". 음수·파싱 불가는 "–". */
export function idleLabel(iso: string, now: number = Date.now()): string {
  const ms = now - Date.parse(iso);
  if (!Number.isFinite(ms) || ms < 0) return "–";
  const minutes = Math.floor(ms / 60000);
  if (minutes < 60) return t("stale.idleMin", { n: minutes });
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return t("stale.idleHour", { n: hours });
  return t("stale.idleDay", { n: Math.floor(hours / 24) });
}
