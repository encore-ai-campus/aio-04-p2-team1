/**
 * useEventStream — GET /api/v1/events/stream SSE 구독 훅 (spec 005 US5, T044).
 *
 * EventSource 대신 fetch+ReadableStream을 쓰는 이유: EventSource는 HTTP
 * 상태 코드를 노출하지 않아 410 cursor_expired를 구분할 수 없다. 이 훅은
 * 상태를 직접 읽어 아래 재동기화 플로우를 구현한다:
 *
 * - 정상: `id:` 필드(=receive_cursor)를 Last-Event-ID로 기억하고,
 *   재연결 시 `?cursor=<last>`로 이어 받는다(서버는 Last-Event-ID 헤더도
 *   받지만 쿼리로 통일).
 * - 410 cursor_expired: 보존 기간이 지난 커서 — GET /api/v1/events로 최신
 *   페이지를 다시 받아 gap을 메운 뒤(resync), 마지막 receive_cursor부터
 *   스트림을 재구독한다. 재동기화 중 `resyncing` 상태를 노출한다.
 * - 기타 네트워크 오류: 지수 백오프(최대 30s)로 재연결.
 *
 * 빈 이벤트 ≠ 완료 — 스트림은 연결이 끊길 때까지 계속 폴링한다.
 */
import { useCallback, useEffect, useRef, useState } from "react";

export interface ObservabilityEvent {
  id: string;
  event_id: string;
  type: string;
  occurred_at: string;
  received_at: string;
  receive_cursor: number;
  machine_id?: string | null;
  session_id: string;
  run_id: string;
  resolved_session_id: string;
  resolved_run_id: string;
  payload: Record<string, unknown>;
}

export interface EventStreamState {
  events: ObservabilityEvent[];
  /** 마지막으로 처리한 receive_cursor — 재개 기준. */
  lastCursor: number;
  connected: boolean;
  /** 410 후 GET /events 스냅샷 재조회 중. */
  resyncing: boolean;
  /** 마지막 오류 메시지(없으면 null). */
  error: string | null;
}

const MAX_EVENTS = 2000;
const BASE_BACKOFF_MS = 1000;
const MAX_BACKOFF_MS = 30000;

function parseSseBlock(block: string): { id: string; event: string; data: string } | null {
  let id = "";
  let event = "message";
  const dataLines: string[] = [];
  for (const line of block.split("\n")) {
    if (line.startsWith(":")) continue; // keep-alive 주석
    if (line.startsWith("id:")) id = line.slice(3).trim();
    else if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
  }
  if (dataLines.length === 0) return null;
  return { id, event, data: dataLines.join("\n") };
}

export function useEventStream(
  path = "/api/v1/events/stream",
  opts: { maxEvents?: number; enabled?: boolean; initialCursor?: number } = {},
): EventStreamState {
  const maxEvents = opts.maxEvents ?? MAX_EVENTS;
  const enabled = opts.enabled ?? true;
  const initialCursor = opts.initialCursor ?? 0;
  const [state, setState] = useState<EventStreamState>({
    events: [],
    lastCursor: 0,
    connected: false,
    resyncing: false,
    error: null,
  });
  const lastCursorRef = useRef(0);
  // 시작 커서는 한 번만 고정한다 — 이력 폴링이 갱신한 커서로 재연결하면
  // 끊긴 동안의 이벤트를 건너뛴다.
  const initialCursorRef = useRef(initialCursor);
  if (initialCursorRef.current === 0 && initialCursor > 0) {
    initialCursorRef.current = initialCursor;
  }
  const lastPathRef = useRef(path);

  const pushEvent = useCallback(
    (ev: ObservabilityEvent) => {
      if (!Number.isFinite(ev.receive_cursor) || ev.receive_cursor <= lastCursorRef.current) return;
      lastCursorRef.current = ev.receive_cursor;
      setState((prev) => {
        const next = [...prev.events, ev];
        return {
          ...prev,
          events: next.length > maxEvents ? next.slice(next.length - maxEvents) : next,
          lastCursor: ev.receive_cursor,
        };
      });
    },
    [maxEvents],
  );

  /** 410 복구 — GET /events를 보존 최소 커서까지 거슬러 페이지네이션해
   *  gap을 메운 뒤 스트림을 재구독한다. 단일 페이지(200건)만 받으면
   *  만료 구간의 갭이 영구히 남을 수 있다. 스트림과 동일한 필터
   *  (type/machine_id/run_id/session_id)를 쿼리로 전달한다. */
  const resync = useCallback(async (signal: AbortSignal): Promise<void> => {
    setState((prev) => ({ ...prev, resyncing: true }));
    try {
      // path의 쿼리에서 커서 파라미터만 제거하고 나머지 필터를 유지한다.
      const qs = new URLSearchParams(path.includes("?") ? path.slice(path.indexOf("?") + 1) : "");
      qs.delete("cursor");
      const filterQs = qs.toString();
      // 페이지는 각각 receive_cursor DESC(최신→과거)로 내려온다. 적용은
      // 커서가 단조 증가해야 하므로 가장 오래된 페이지부터 순서대로 넣어야
      // 한다 — 페이지 단위로 모아 두고 역순으로 병합한다.
      const pages: ObservabilityEvent[][] = [];
      let before: string | null = null;
      let total = 0;
      // 페이지 상한 10 × 200건 = 화면 버퍼(2,000건)와 같은 범위.
      // maxEvents만큼 모으면 이후 페이지는 전부 더 오래된 이벤트라 최종
      // 버퍼(최신 maxEvents만 유지)에는 반영되지 않으므로 수집을 멈춘다.
      for (let page = 0; page < 10; page++) {
        const params = new URLSearchParams({ limit: "200" });
        if (before) params.set("cursor", before);
        if (filterQs) {
          const extra = new URLSearchParams(filterQs);
          extra.forEach((v, k) => params.set(k, v));
        }
        const res = await fetch(`/api/v1/events?${params.toString()}`, {
          credentials: "same-origin",
          headers: { Accept: "application/json" },
          signal,
        });
        if (!res.ok) throw new Error(`resync HTTP ${res.status}`);
        const body = (await res.json()) as {
          items?: Array<Record<string, unknown>>;
          next_cursor?: string | null;
        };
        const pageEvents: ObservabilityEvent[] = [];
        for (const r of body.items ?? []) {
          const ev: ObservabilityEvent = {
            id: String(r.id ?? ""),
            event_id: String(r.event_id ?? ""),
            type: String(r.type ?? ""),
            occurred_at: String(r.occurred_at ?? ""),
            received_at: String(r.received_at ?? ""),
            receive_cursor: Number(r.receive_cursor ?? 0),
            session_id: String(r.session_id ?? ""),
            run_id: String(r.run_id ?? ""),
            resolved_session_id: String(r.resolved_session_id ?? ""),
            resolved_run_id: String(r.resolved_run_id ?? ""),
            payload: (r.payload ?? {}) as Record<string, unknown>,
          };
          if (ev.receive_cursor > 0) pageEvents.push(ev);
        }
        // 페이지 내 이벤트를 receive_cursor ASC로 정렬해 두고,
        // 페이지 간 역순 적용 시 전체가 단조 증가하도록 한다.
        pageEvents.sort((a, b) => a.receive_cursor - b.receive_cursor);
        pages.push(pageEvents);
        total += pageEvents.length;
        before =
          typeof body.next_cursor === "string" && body.next_cursor
            ? body.next_cursor
            : null;
        if (!before || total >= maxEvents) break;
      }
      if (signal.aborted) return;
      // 가장 오래된 페이지부터 페이지당 1회 setState로 병합한다 —
      // 이벤트 수만큼 pushEvent를 호출하면 그만큼 리렌더가 발생한다.
      // lastCursorRef 이하는 이미 반영된 이벤트(만료 커서 이전 구간)라 건너뛴다.
      for (let i = pages.length - 1; i >= 0; i--) {
        if (signal.aborted) return;
        const fresh: ObservabilityEvent[] = [];
        for (const ev of pages[i]) {
          if (ev.receive_cursor <= lastCursorRef.current) continue;
          lastCursorRef.current = ev.receive_cursor;
          fresh.push(ev);
        }
        if (!fresh.length) continue;
        const cursor = lastCursorRef.current;
        setState((prev) => {
          const next = [...prev.events, ...fresh];
          return {
            ...prev,
            events: next.length > maxEvents ? next.slice(next.length - maxEvents) : next,
            lastCursor: cursor,
          };
        });
      }
    } finally {
      if (!signal.aborted) {
        setState((prev) => ({ ...prev, resyncing: false }));
      }
    }
  }, [path, maxEvents]);

  useEffect(() => {
    // 필터(path)가 바뀐 경우에만 버퍼를 비운다 — 다른 머신의 이벤트가
    // 필터된 화면에 남지 않게. enabled 토글(라이브 on/off)로는 지우지
    // 않는다 — 재구독 커서 이하 이벤트는 다시 오지 않아 표시 중이던
    // 이벤트가 복구 불가하게 사라진다. 커서(lastCursorRef)는 유지해
    // 필터 변경 재개 시에도 유실이 없다.
    if (lastPathRef.current !== path) {
      lastPathRef.current = path;
      setState((prev) => ({ ...prev, events: [], resyncing: false, error: null }));
    }
    if (!enabled) {
      setState((prev) => ({ ...prev, connected: false, resyncing: false }));
      return;
    }
    const ctrl = new AbortController();
    let backoff = BASE_BACKOFF_MS;

    const connect = async (): Promise<void> => {
      while (!ctrl.signal.aborted) {
        try {
          // 첫 연결은 초기 이력의 최신 커서에서 시작해 조회와 구독 사이 이벤트를 받는다.
          const cursor = lastCursorRef.current || initialCursorRef.current;
          // path가 이미 쿼리를 포함할 수 있다 — ?/ & 구분을 정확히.
          const sep = path.includes("?") ? "&" : "?";
          const url = cursor > 0 ? `${path}${sep}cursor=${cursor}` : path;
          const res = await fetch(url, {
            credentials: "same-origin",
            headers: { Accept: "text/event-stream" },
            signal: ctrl.signal,
          });
          if (res.status === 410) {
            // 커서 만료 — 스냅샷 재동기화 후 커서부터 재구독.
            // res.ok가 false라 아래 throw로 떨어지면 안 된다 — 재연결.
            // resync가 커서를 전진시키지 못하면(신규 이벤트 없음) 같은
            // 만료 커서로 즉시 재접속해 410→resync를 핫루프하지 않도록
            // 백오프 경로로 보낸다.
            await resync(ctrl.signal);
            if (lastCursorRef.current > cursor) {
              backoff = BASE_BACKOFF_MS;
              continue;
            }
          }
          if (!res.ok || !res.body) {
            throw new Error(`stream HTTP ${res.status}`);
          }
          if (ctrl.signal.aborted) break;
          setState((prev) => ({ ...prev, connected: true, error: null }));
          backoff = BASE_BACKOFF_MS;

          const reader = res.body.getReader();
          const decoder = new TextDecoder();
          let buf = "";
          for (;;) {
            const { done, value } = await reader.read();
            if (done || ctrl.signal.aborted) break;
            // SSE 프레임 구분은 LF 기준 — 프록시가 CRLF로 내려도
            // "\n\n" 경계가 맞도록 디코딩 시점에 정규화한다.
            buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
            let idx = buf.indexOf("\n\n");
            while (idx >= 0) {
              const block = buf.slice(0, idx);
              buf = buf.slice(idx + 2);
              const parsed = parseSseBlock(block);
              if (parsed && parsed.data) {
                try {
                  const ev = JSON.parse(parsed.data) as ObservabilityEvent;
                  // 커서 전진은 pushEvent 내부에서 중복 판정 통과 후에만 —
                  // 여기서 미리 전진시키면 ev.receive_cursor <= cursor가
                  // 되어 모든 이벤트가 폐기된다.
                  pushEvent(ev);
                } catch {
                  /* 손상 프레임은 무시 — 다음 프레임으로 진행 */
                }
              }
              idx = buf.indexOf("\n\n");
            }
          }
          // 서버가 정상 종료 — 재연결.
          if (!ctrl.signal.aborted) setState((prev) => ({ ...prev, connected: false }));
        } catch (err) {
          if (ctrl.signal.aborted) break;
          setState((prev) => ({
            ...prev,
            connected: false,
            error: err instanceof Error ? err.message : "stream error",
          }));
        }
        if (ctrl.signal.aborted) break;
        await new Promise((r) => setTimeout(r, backoff));
        backoff = Math.min(backoff * 2, MAX_BACKOFF_MS);
      }
    };

    void connect();
    return () => ctrl.abort();
  }, [path, enabled, pushEvent, resync]);

  return state;
}
