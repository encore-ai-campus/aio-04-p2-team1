import { useCallback, useEffect, useRef, useState } from "react";
import { decodeFrame, takeSseFrames } from "./model";
import type { SkillCardBundle } from "./skill-cards";

export interface RunStreamState {
  label: string;
  done: { status: string; answer: string; errorCode: string; skillCards?: SkillCardBundle | null; structuredContracts?: string[] } | null;
  /** 연결·시간 초과 등 스트림 자체의 오류 코드. */
  error: string;
}

const EMPTY: RunStreamState = { label: "", done: null, error: "" };
const MAX_RECONNECT = 3;

/** GET /runtime/runs/{id}/stream 을 구독한다. 끊기면 마지막 id로 이어 받는다. */
export function useRunStream(runId: string | null): RunStreamState {
  const [state, setState] = useState<RunStreamState>(EMPTY);
  const cursorRef = useRef("");

  const reset = useCallback(() => {
    cursorRef.current = "";
    setState(EMPTY);
  }, []);

  useEffect(() => {
    reset();
    if (!runId) return;
    const ctrl = new AbortController();
    let finished = false;

    const connect = async (attempt: number): Promise<void> => {
      const qs = cursorRef.current ? `?cursor=${encodeURIComponent(cursorRef.current)}` : "";
      try {
        const res = await fetch(`/api/v1/runtime/runs/${encodeURIComponent(runId)}/stream${qs}`, {
          credentials: "same-origin",
          headers: { Accept: "text/event-stream" },
          signal: ctrl.signal,
        });
        if (!res.ok || !res.body) {
          finished = true;
          setState((s) => ({ ...s, error: res.status === 401 ? "unauthorized" : res.status === 403 || res.status === 404 ? "forbidden" : "generic" }));
          return;
        }
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (ctrl.signal.aborted) return;
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const { frames, rest } = takeSseFrames(buffer);
          buffer = rest;
          for (const frame of frames) {
            if (finished || ctrl.signal.aborted) break;
            const ev = decodeFrame(frame);
            if (!ev) continue;
            if (ev.kind === "progress") {
              cursorRef.current = ev.cursor || cursorRef.current;
              setState((s) => ({ ...s, label: ev.label }));
            } else if (ev.kind === "done") {
              finished = true;
              setState({ label: "", done: { status: ev.status, answer: ev.answer, errorCode: ev.errorCode, skillCards:ev.skillCards, structuredContracts:ev.structuredContracts }, error: "" });
            } else {
              finished = true;
              setState((s) => ({ ...s, label: "", error: ev.code || "generic" }));
            }
          }
        }
      } catch {
        if (ctrl.signal.aborted) return;
      }
      if (finished || ctrl.signal.aborted) return;
      if (attempt >= MAX_RECONNECT) {
        setState((s) => ({ ...s, label: "", error: "stream_timeout" }));
        return;
      }
      await new Promise((r) => setTimeout(r, 1000 * (attempt + 1)));
      if (!ctrl.signal.aborted) await connect(attempt + 1);
    };

    void connect(0);
    return () => ctrl.abort();
  }, [runId, reset]);

  return state;
}
