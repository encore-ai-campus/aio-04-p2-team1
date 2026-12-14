/** Local development only. The browser extension performs read-only requests;
 * session cookies stay in the browser and are never sent to this application. */
export function localReadBridge(path: string, signal: AbortSignal): Promise<Response> | null {
  if (!import.meta.env.DEV || typeof window === "undefined" ||
      window.location.origin !== "http://127.0.0.1:5173" ||
      document.documentElement.getAttribute("data-agentcenter-local-read-bridge") !== "1" ||
      !/^\/api\/v1\/(?:me(?:\/[^?#]*)?|radar(?:\/[^?#]*)?|skills(?:\/[^?#]*)?|machines(?:\/[^?#]*)?|org\/members)(?:\?[^#]*)?$/.test(path)) return null;
  const id = crypto.randomUUID();
  return new Promise((resolve, reject) => {
    const cleanup = () => { window.removeEventListener("message", receive); signal.removeEventListener("abort", abort); };
    const abort = () => { cleanup(); reject(signal.reason || new DOMException("Aborted", "AbortError")); };
    const receive = (event: MessageEvent) => {
      const d = event.data;
      if (event.source !== window || event.origin !== window.location.origin ||
          d?.channel !== "agentcenter-local-read-bridge" || d.type !== "response" || d.id !== id ||
          !Number.isInteger(d.status) || d.status < 200 || d.status > 599 || typeof d.body !== "string") return;
      cleanup(); resolve(new Response(d.body, {status: d.status, headers: {"Content-Type": "application/json"}}));
    };
    if (signal.aborted) return abort();
    window.addEventListener("message", receive);
    signal.addEventListener("abort", abort, {once: true});
    window.postMessage({channel: "agentcenter-local-read-bridge", type: "request", id, path}, window.location.origin);
  });
}
