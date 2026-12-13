import { Buffer } from "node:buffer";
import type { ClientRequest, IncomingMessage, ServerResponse } from "node:http";

/** User-authorized local management only: never permit arbitrary collector operations. */
export function isAllowedLocalSkillRequest(value: unknown): boolean {

  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const body = value as Record<string, unknown>;
  if (Object.keys(body).length !== 3 || !["op", "machine_id", "payload"].every(key => Object.hasOwn(body, key))) return false;
  const identifier = (id: unknown) => typeof id === "string" && id.length > 0 && id.length <= 512
    && id.trim() === id && !/[\u0000-\u001f\u007f]/.test(id);
  if (!identifier(body.machine_id) || !body.payload || typeof body.payload !== "object" || Array.isArray(body.payload)) return false;
  const payload = body.payload as Record<string, unknown>;
  if (!identifier(payload.source_id) || !identifier(payload.name)) return false;
  const name = payload.name as string;
  if (name.length > 128 || name === "." || name === ".." || /[/\\]/.test(name)) return false;
  // Deletion is explicitly confirmed by the UI; recovery is not guaranteed.
  if (body.op === "uninstall") return Object.keys(payload).length === 2;
  return body.op === "set_enabled" && Object.keys(payload).length === 3 && typeof payload.enabled === "boolean";
}
export function createLocalApiGuard(
  localOrigin = "http://127.0.0.1:5173",
  upstreamOrigin = "https://agentcenter.tail9fdb3c.ts.net",
) {
  // Stream is consumed for validation, then the exact validated bytes are replayed to the proxy.
  const bodies = new WeakMap<IncomingMessage, Buffer>();
  return {
    middleware(request: IncomingMessage, response: ServerResponse, next: () => void) {
      if (!(request.url ?? "").startsWith("/api")) return next();
      const oidc = /^\/api\/v1\/auth\/oidc\//.test(request.url ?? "");
      if (!oidc && ["GET", "HEAD", "OPTIONS"].includes(request.method ?? "")) return next();
      const deny = () => {
        if (response.writableEnded || response.destroyed) return;
        response.statusCode = oidc ? 401 : 403;
        response.setHeader("Content-Type", "application/json");
        response.end(JSON.stringify({ error: {
          code: oidc ? "dev_session_required" : "dev_read_only",
          message: oidc ? "Configure the private development session to view live data."
            : "Only set_enabled and uninstall with the exact approved schemas are allowed in this local preview.",
        } }));
      };
      if (oidc || request.method !== "POST" || request.url !== "/api/v1/skills/ops"
        || !/^application\/json(?:\s*;.*)?$/i.test(request.headers["content-type"] ?? "")
        || (request.headers["content-encoding"] && request.headers["content-encoding"] !== "identity")) return deny();
      // Check the fixed development origin before attaching the private session upstream.
      // Never trust the incoming Host to determine which origin is trusted.
      if (request.headers.origin !== localOrigin) return deny();
      const chunks: Buffer[] = [];
      let size = 0;
      const cleanup = () => {
        clearTimeout(timer); request.off("data", data); request.off("end", end);
        request.off("error", fail); request.off("aborted", fail);
      };
      const fail = () => { cleanup(); deny(); request.resume(); };
      const data = (chunk: Buffer | string) => {
        const bytes = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        size += bytes.length;
        if (size > 8192) { fail(); return; }
        chunks.push(bytes);
      };
      const end = () => {
        cleanup();
        const body = Buffer.concat(chunks);
        try { if (!isAllowedLocalSkillRequest(JSON.parse(body.toString("utf8")))) return deny(); }
        catch { return deny(); }
        bodies.set(request, body); next();
      };
      const timer = setTimeout(fail, 5000); timer.unref();
      request.on("data", data); request.once("end", end); request.once("error", fail); request.once("aborted", fail);
    },
    forward(outgoing: ClientRequest, incoming: IncomingMessage) {
      const body = bodies.get(incoming);
      if (!body) return;
      bodies.delete(incoming);
      // Only a same-origin request with an allowlisted, validated body reaches this point.
      outgoing.setHeader("origin", upstreamOrigin);
      outgoing.removeHeader("referer");
      outgoing.removeHeader("transfer-encoding"); outgoing.setHeader("content-length", body.length);
      outgoing.write(body);
      // http-proxy pipes the ended IncomingMessage and ends the outgoing request itself.
    },
  };
}




