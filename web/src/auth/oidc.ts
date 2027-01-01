/** OpenID Connect sign-in for a browser app: authorization-code flow with PKCE, against ANY standards-following provider.
 *  Nothing here is specific to a vendor; the provider is chosen by configuration (issuer, client id, audience). */
import type { AppConfig } from "../config";
import { isSecureEnough } from "../config";
import { challengeFor, randomToken } from "./pkce";

export interface Discovery {
  issuer: string;
  authorization_endpoint: string;
  token_endpoint: string;
  end_session_endpoint?: string;
}

export interface TokenSet {
  accessToken: string;
  /** Epoch milliseconds at which the access token stops being valid. */
  expiresAt: number;
  refreshToken: string | null;
}

/** `code` is a stable identifier the interface maps to a message; `detail` is for the console, never shown raw. */
export class AuthFlowError extends Error {
  constructor(readonly code: "provider_unreachable" | "provider_refused" | "bad_state" | "no_pending_login" | "bad_response" | "session_expired", readonly detail = "") {
    super(`${code}${detail ? `: ${detail}` : ""}`);
  }
}

const PENDING_KEY = "sp.login";
const PENDING_MAX_AGE_MS = 10 * 60 * 1000;

interface Pending {
  state: string;
  verifier: string;
  returnTo: string;
  startedAt: number;
}

/** Only a path inside this app may be returned to: anything else (another site, `//host`, `javascript:`) becomes the home page. */
export function safeReturnTo(value: string | null | undefined): string {
  if (!value || !value.startsWith("/") || value.startsWith("//") || value.includes("\\") || /[\u0000-\u001f]/.test(value)) return "/";
  if (value.startsWith("/auth/")) return "/";
  return value;
}

export function callbackUrl(origin = window.location.origin): string {
  return `${origin}/auth/callback`;
}

let discoveryCache: { issuer: string; value: Discovery } | null = null;

export async function discover(config: AppConfig, fetchImpl: typeof fetch = fetch): Promise<Discovery> {
  if (discoveryCache?.issuer === config.issuer) return discoveryCache.value;
  let body: Partial<Discovery>;
  try {
    const response = await fetchImpl(`${config.issuer.replace(/\/+$/, "")}/.well-known/openid-configuration`, { headers: { Accept: "application/json" } });
    if (!response.ok) throw new AuthFlowError("provider_unreachable", `discovery answered ${response.status}`);
    body = (await response.json()) as Partial<Discovery>;
  } catch (error) {
    throw error instanceof AuthFlowError ? error : new AuthFlowError("provider_unreachable", String(error));
  }
  if (body.issuer !== config.issuer) throw new AuthFlowError("bad_response", "the provider's issuer is not the configured one");
  for (const key of ["authorization_endpoint", "token_endpoint"] as const) {
    const value = body[key];
    if (typeof value !== "string" || !isSecureEnough(value)) throw new AuthFlowError("bad_response", `${key} is missing or not https`);
  }
  const found = body as Discovery;
  discoveryCache = { issuer: config.issuer, value: found };
  return found;
}

export function forgetDiscovery(): void {
  discoveryCache = null;
}

/** The address to send the browser to. The verifier and state are kept for this tab only (sessionStorage) until the provider sends the person back. */
export async function buildAuthorizeUrl(config: AppConfig, returnTo: string, fetchImpl: typeof fetch = fetch, storage: Storage = sessionStorage): Promise<string> {
  const found = await discover(config, fetchImpl);
  const verifier = randomToken(48);
  const pending: Pending = { state: randomToken(24), verifier, returnTo: safeReturnTo(returnTo), startedAt: Date.now() };
  storage.setItem(PENDING_KEY, JSON.stringify(pending));
  const url = new URL(found.authorization_endpoint);
  url.search = new URLSearchParams({
    response_type: "code",
    client_id: config.clientId,
    redirect_uri: callbackUrl(),
    scope: config.scope,
    state: pending.state,
    code_challenge: await challengeFor(verifier),
    code_challenge_method: "S256",
    audience: config.audience,
  }).toString();
  return url.toString();
}

async function tokenRequest(config: AppConfig, form: Record<string, string>, fetchImpl: typeof fetch): Promise<TokenSet> {
  const found = await discover(config, fetchImpl);
  let response: Response;
  try {
    response = await fetchImpl(found.token_endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded", Accept: "application/json" },
      body: new URLSearchParams({ client_id: config.clientId, ...form }).toString(),
    });
  } catch (error) {
    throw new AuthFlowError("provider_unreachable", String(error));
  }
  const body = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) throw new AuthFlowError(response.status >= 500 ? "provider_unreachable" : "provider_refused", String(body.error ?? response.status));
  if (typeof body.access_token !== "string" || !body.access_token) throw new AuthFlowError("bad_response", "no access_token");
  const seconds = typeof body.expires_in === "number" && body.expires_in > 0 ? body.expires_in : 300;
  return { accessToken: body.access_token, expiresAt: Date.now() + seconds * 1000, refreshToken: typeof body.refresh_token === "string" ? body.refresh_token : null };
}

/** Finish sign-in on the callback page. `search` is the query string the provider sent the browser back with. */
export async function completeSignIn(config: AppConfig, search: string, fetchImpl: typeof fetch = fetch, storage: Storage = sessionStorage):
  Promise<{ tokens: TokenSet; returnTo: string }> {
  const raw = storage.getItem(PENDING_KEY);
  storage.removeItem(PENDING_KEY);                      // whatever happens next, this attempt is over: a code or state is never tried twice
  const query = new URLSearchParams(search);
  if (!raw) throw new AuthFlowError("no_pending_login");
  let pending: Pending;
  try {
    pending = JSON.parse(raw) as Pending;
  } catch {
    throw new AuthFlowError("no_pending_login");
  }
  if (Date.now() - pending.startedAt > PENDING_MAX_AGE_MS) throw new AuthFlowError("no_pending_login", "expired");
  if (query.get("state") !== pending.state) throw new AuthFlowError("bad_state");
  if (query.get("error")) throw new AuthFlowError("provider_refused", query.get("error") ?? "");
  const code = query.get("code");
  if (!code) throw new AuthFlowError("bad_response", "no code");
  const tokens = await tokenRequest(config, { grant_type: "authorization_code", code, redirect_uri: callbackUrl(), code_verifier: pending.verifier }, fetchImpl);
  return { tokens, returnTo: safeReturnTo(pending.returnTo) };
}

export async function refreshTokens(config: AppConfig, refreshToken: string, fetchImpl: typeof fetch = fetch): Promise<TokenSet> {
  try {
    const tokens = await tokenRequest(config, { grant_type: "refresh_token", refresh_token: refreshToken }, fetchImpl);
    return { ...tokens, refreshToken: tokens.refreshToken ?? refreshToken };
  } catch (error) {
    if (error instanceof AuthFlowError && error.code === "provider_refused") throw new AuthFlowError("session_expired", error.detail);
    throw error;
  }
}

export async function signOutUrl(config: AppConfig, fetchImpl: typeof fetch = fetch): Promise<string | null> {
  try {
    const found = await discover(config, fetchImpl);
    if (!found.end_session_endpoint) return null;
    const url = new URL(found.end_session_endpoint);
    url.searchParams.set("client_id", config.clientId);
    url.searchParams.set("post_logout_redirect_uri", `${window.location.origin}/`);
    return url.toString();
  } catch {
    return null;
  }
}
