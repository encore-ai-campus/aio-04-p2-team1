import { localReadBridge } from "./localReadBridge";

const DEFAULT_TIMEOUT_MS = 8000;

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly code?: string,
    public readonly details?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** AbortSignal.timeout 폴백 — Safari<16 등 미지원 브라우저 대응. */
export function timeoutSignal(ms: number): AbortSignal {
  if (typeof AbortSignal.timeout === "function") return AbortSignal.timeout(ms);
  const ctrl = new AbortController();
  setTimeout(() => ctrl.abort(), ms);
  return ctrl.signal;
}

/** AbortSignal.any 폴백 — Safari<17.4/Firefox<124 대응. */
function anySignal(signals: AbortSignal[]): AbortSignal {
  if (typeof AbortSignal.any === "function") return AbortSignal.any(signals);
  const ctrl = new AbortController();
  for (const s of signals) {
    if (s.aborted) {
      ctrl.abort(s.reason);
      break;
    }
    s.addEventListener("abort", () => ctrl.abort(s.reason), { once: true });
  }
  return ctrl.signal;
}

/** crypto.randomUUID 폴백 — 비보안 컨텍스트(http/localhost 외) 대응. */
export function newIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`;
}

export async function apiGet<T>(path: string, timeoutMs = DEFAULT_TIMEOUT_MS, signal?: AbortSignal): Promise<T> {
  const timeout = timeoutSignal(timeoutMs);
  const requestSignal = signal ? anySignal([signal, timeout]) : timeout;
  const res = await (localReadBridge(path, requestSignal) ?? fetch(path, {
    method: "GET",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
    signal: requestSignal,
  }));
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    const error = new ApiError(res.status, `GET ${path} -> HTTP ${res.status}`, body?.error?.code, body?.error?.details);
    if (path.startsWith("/api/v1/radar/") && !/^\/api\/v1\/radar\/(access|status)(?:[?]|$)/.test(path)
      && (res.status === 401 || res.status === 403 || res.status >= 500)) {
      if (typeof window !== "undefined") window.dispatchEvent(new CustomEvent("radar-access-denied", { detail: error }));
    }
    throw error;
  }
  return (await res.json()) as T;
}

export async function apiPatch<T>(path: string, body: unknown, idempotencyKey: string): Promise<T> {
  const timeout = timeoutSignal(DEFAULT_TIMEOUT_MS);
  const res = await fetch(path, {
    method: "PATCH",
    credentials: "same-origin",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "Idempotency-Key": idempotencyKey,
    },
    body: JSON.stringify(body),
    signal: timeout,
  });
  if (!res.ok) throw new ApiError(res.status, `PATCH ${path} -> HTTP ${res.status}`);
  return (await res.json()) as T;
}

export type ApiErrorKind = "conflict" | "forbidden" | "auth" | "other";

export interface ApiErrorTexts {
  /** 409 — 상태 충돌/전제 조건 불일치. */
  conflict: string;
  /** 403 — 권한 부족. */
  forbidden: string;
  /** 401 — 인증 만료. */
  auth: string;
  /** 422 — 생략 시 fallback으로 처리한다. */
  invalid?: string;
  /** 404 — 생략 시 fallback으로 처리한다. */
  notFound?: string;
  /** 그 외 ApiError 상태·네트워크 오류. */
  fallback: string;
}

export interface ApiErrorInfo {
  kind: ApiErrorKind;
  /** ApiError의 HTTP 상태, 그 외 0. */
  status: number;
  text: string;
}

/** 쓰기 요청 실패를 페이지별 문구로 매핑하는 공통 골격.
 *  각 페이지는 문맥에 맞는 텍스트를 texts로 넘기고, 반환된 kind로
 *  충돌/인증 만료 시 재조회를 판단한다. */
export function apiErrorInfo(err: unknown, texts: ApiErrorTexts): ApiErrorInfo {
  if (err instanceof ApiError) {
    if (err.status === 409) return { kind: "conflict", status: 409, text: texts.conflict };
    if (err.status === 403) return { kind: "forbidden", status: 403, text: texts.forbidden };
    if (err.status === 401) return { kind: "auth", status: 401, text: texts.auth };
    if (err.status === 422 && texts.invalid != null) {
      return { kind: "other", status: 422, text: texts.invalid };
    }
    if (err.status === 404 && texts.notFound != null) {
      return { kind: "other", status: 404, text: texts.notFound };
    }
    return { kind: "other", status: err.status, text: texts.fallback };
  }
  return { kind: "other", status: 0, text: texts.fallback };
}

export async function apiPut<T>(path: string, body: unknown): Promise<T> {
  const timeout = timeoutSignal(DEFAULT_TIMEOUT_MS);
  const res = await fetch(path, {
    method: "PUT",
    credentials: "same-origin",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
    signal: timeout,
  });
  if (!res.ok) throw new ApiError(res.status, `PUT ${path} -> HTTP ${res.status}`);
  return (await res.json()) as T;
}

export async function apiPost<T>(
  path: string,
  body: unknown,
  opts: { idempotencyKey?: string; timeoutMs?: number } = {},
): Promise<T> {
  const timeout = timeoutSignal(opts.timeoutMs ?? DEFAULT_TIMEOUT_MS);
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (opts.idempotencyKey) headers["Idempotency-Key"] = opts.idempotencyKey;
  const res = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers,
    body: JSON.stringify(body),
    signal: timeout,
  });
  if (!res.ok) {
    let code: string | undefined;
    try {
      const data = await res.json() as { error?: { code?: unknown } };
      if (typeof data.error?.code === "string" && /^[a-z_]{1,80}$/.test(data.error.code)) code = data.error.code;
    } catch { /* HTTP status remains authoritative for non-JSON responses. */ }
    throw new ApiError(res.status, `POST ${path} -> HTTP ${res.status}`, code);
  }
  return (await res.json()) as T;
}
