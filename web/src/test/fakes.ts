import type { Me, Store } from "../api/types";
import type { AppConfig } from "../config";

export const CONFIG: AppConfig = {
  apiBaseUrl: "https://api.example.test", issuer: "https://idp.example.test/", clientId: "web", audience: "api", scope: "openid email",
};

export interface Call {
  method: string;
  url: URL;
  headers: Record<string, string>;
  body: string | null;
}

export type Handler = (call: Call) => Response | object | undefined | Promise<Response | object | undefined>;

export function json(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
}

/** A fake network: each route is `"METHOD host/path"` -> a Response, or a plain object (sent as 200 JSON). Unknown routes fail the test loudly. */
export function fakeFetch(routes: Record<string, Handler | Response | object>) {
  const calls: Call[] = [];
  const impl = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url);
    const method = (init?.method ?? "GET").toUpperCase();
    const call: Call = { method, url, headers: Object.fromEntries(Object.entries((init?.headers ?? {}) as Record<string, string>)), body: typeof init?.body === "string" ? init.body : null };
    calls.push(call);
    const key = `${method} ${url.origin}${url.pathname}`;
    const route = routes[key];
    if (route === undefined) throw new Error(`unexpected request: ${key}`);
    const answer = typeof route === "function" ? await route(call) : route;
    return answer instanceof Response ? answer.clone() : json(answer ?? {});
  }) as typeof fetch;
  return { fetch: impl, calls, to: (path: string) => calls.filter((c) => c.url.pathname === path) };
}

export const DISCOVERY = {
  issuer: CONFIG.issuer, authorization_endpoint: "https://idp.example.test/authorize", token_endpoint: "https://idp.example.test/token",
  end_session_endpoint: "https://idp.example.test/logout",
};

export const tokenResponse = (access = "access-1", refresh: string | null = "refresh-1", expiresIn = 3600) =>
  json({ access_token: access, token_type: "Bearer", expires_in: expiresIn, ...(refresh ? { refresh_token: refresh } : {}) });

export const STORE: Store = { id: "s1", name: "Main St", timezone: "America/Toronto", currency: "CAD" };

export function me(orgs: { id: string; name: string; role: "owner" | "manager" | "staff" }[], name = "Olivia Owner"): Me {
  return { user_id: "u1", email: "olivia@example.test", email_verified: true, name, organisations: orgs.map((o) => ({ tenant_id: o.id, name: o.name, role: o.role })) };
}
