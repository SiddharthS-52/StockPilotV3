/** The one place that talks to the StockPilot API. It adds the sign-in token and the organisation/store choice, gives every request an id
 *  the person can quote to support, retries once after a 401 with a fresh token, and turns every failure into an `ApiError`. */

export class ApiError extends Error {
  constructor(readonly status: number, readonly detail: string, readonly requestId: string | null = null, readonly findings: unknown = null) {
    super(detail);
  }
  /** 0 means the request never got an answer (offline, server down, blocked). */
  get isNetwork(): boolean {
    return this.status === 0;
  }
}

export interface Scope {
  tenantId?: string | null;
  storeId?: string | null;
}

export interface RequestOptions extends Scope {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  query?: Record<string, string | number | boolean | null | undefined>;
  signal?: AbortSignal;
}

export interface ApiDeps {
  baseUrl: string;
  /** Returns a usable access token; with `force`, a newly refreshed one. Rejects if the person must sign in again. */
  token: (force?: boolean) => Promise<string>;
  /** Called when the API still says 401 after a fresh token: the session is over. */
  onSessionEnded: () => void;
  fetchImpl?: typeof fetch;
}

function newRequestId(): string {
  return crypto.randomUUID().replace(/-/g, "");
}

function detailOf(body: unknown, status: number): string {
  if (body && typeof body === "object" && "detail" in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) return detail.map((d) => (d && typeof d === "object" && "msg" in d ? String((d as { msg: unknown }).msg) : String(d))).join("; ");
  }
  return `the server answered ${status}`;
}

export type Api = ReturnType<typeof createApi>;

export function createApi(deps: ApiDeps) {
  const doFetch = deps.fetchImpl ?? fetch;

  async function send(path: string, options: RequestOptions, token: string): Promise<Response> {
    const url = new URL(deps.baseUrl + path);
    for (const [key, value] of Object.entries(options.query ?? {})) if (value !== null && value !== undefined && value !== "") url.searchParams.set(key, String(value));
    const headers: Record<string, string> = { Accept: "application/json", Authorization: `Bearer ${token}`, "X-Request-Id": newRequestId() };
    if (options.tenantId) headers["X-Tenant-Id"] = options.tenantId;
    if (options.storeId) headers["X-Store-Id"] = options.storeId;
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    try {
      return await doFetch(url.toString(), { method: options.method ?? "GET", headers, body: options.body === undefined ? undefined : JSON.stringify(options.body), signal: options.signal });
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") throw error;
      throw new ApiError(0, "the server could not be reached", headers["X-Request-Id"] ?? null);
    }
  }

  async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
    let response = await send(path, options, await deps.token());
    if (response.status === 401) {
      let fresh: string;
      try {
        fresh = await deps.token(true);
      } catch {
        deps.onSessionEnded();
        throw new ApiError(401, "your session has ended", response.headers.get("X-Request-Id"));
      }
      response = await send(path, options, fresh);
      if (response.status === 401) {
        deps.onSessionEnded();
        throw new ApiError(401, "your session has ended", response.headers.get("X-Request-Id"));
      }
    }
    const requestId = response.headers.get("X-Request-Id");
    const body: unknown = response.status === 204 ? null : await response.json().catch(() => null);
    if (!response.ok) {
      const findings = body && typeof body === "object" && "findings" in body ? (body as { findings: unknown }).findings : null;
      throw new ApiError(response.status, detailOf(body, response.status), requestId, findings);
    }
    return body as T;
  }

  return { request, get: <T,>(path: string, options: Omit<RequestOptions, "method" | "body"> = {}) => request<T>(path, { ...options, method: "GET" }) };
}
