import { beforeEach, describe, expect, it } from "vitest";
import { AuthFlowError, buildAuthorizeUrl, completeSignIn, discover, forgetDiscovery, refreshTokens, safeReturnTo, signOutUrl } from "./oidc";
import { challengeFor } from "./pkce";
import { CONFIG, DISCOVERY, fakeFetch, json, tokenResponse } from "../test/fakes";

const provider = () => fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY, "POST https://idp.example.test/token": () => tokenResponse() });

beforeEach(() => forgetDiscovery());

describe("starting sign-in", () => {
  it("sends the browser to the provider with PKCE, a state, and where to return", async () => {
    const net = provider();
    const url = new URL(await buildAuthorizeUrl(CONFIG, "/stock", net.fetch));
    expect(url.origin + url.pathname).toBe("https://idp.example.test/authorize");
    const q = url.searchParams;
    expect(q.get("response_type")).toBe("code");
    expect(q.get("client_id")).toBe("web");
    expect(q.get("redirect_uri")).toBe(`${window.location.origin}/auth/callback`);
    expect(q.get("code_challenge_method")).toBe("S256");
    expect(q.get("audience")).toBe("api");
    expect(q.get("state")).toMatch(/^[A-Za-z0-9_-]{32}$/);
    const pending = JSON.parse(sessionStorage.getItem("sp.login") ?? "{}");
    expect(pending.state).toBe(q.get("state"));
    expect(q.get("code_challenge")).toBe(await challengeFor(pending.verifier));       // the challenge is the verifier's hash; the verifier itself never leaves the tab
    expect(url.toString()).not.toContain(pending.verifier);
    expect(pending.returnTo).toBe("/stock");
  });

  it("uses a fresh secret and state every time", async () => {
    const net = provider();
    const a = new URL(await buildAuthorizeUrl(CONFIG, "/", net.fetch)).searchParams;
    const b = new URL(await buildAuthorizeUrl(CONFIG, "/", net.fetch)).searchParams;
    expect(a.get("state")).not.toBe(b.get("state"));
    expect(a.get("code_challenge")).not.toBe(b.get("code_challenge"));
  });

  it("reads the provider's address once and remembers it", async () => {
    const net = provider();
    await discover(CONFIG, net.fetch);
    await discover(CONFIG, net.fetch);
    expect(net.calls).toHaveLength(1);
  });

  it("refuses a provider that claims to be someone else, or whose endpoints are not https", async () => {
    const wrongIssuer = fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": { ...DISCOVERY, issuer: "https://other.example/" } });
    await expect(discover(CONFIG, wrongIssuer.fetch)).rejects.toMatchObject({ code: "bad_response" });
    forgetDiscovery();
    const plain = fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": { ...DISCOVERY, token_endpoint: "http://idp.example.test/token" } });
    await expect(discover(CONFIG, plain.fetch)).rejects.toMatchObject({ code: "bad_response" });
  });

  it("reports an unreachable provider as such", async () => {
    forgetDiscovery();
    const down = (async () => { throw new TypeError("network down"); }) as typeof fetch;
    await expect(discover(CONFIG, down)).rejects.toMatchObject({ code: "provider_unreachable" });
    forgetDiscovery();
    const error = fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": json({}, 503) });
    await expect(discover(CONFIG, error.fetch)).rejects.toMatchObject({ code: "provider_unreachable" });
  });
});

describe("finishing sign-in", () => {
  async function started(net = provider()) {
    const url = new URL(await buildAuthorizeUrl(CONFIG, "/stock", net.fetch));
    return { net, state: url.searchParams.get("state") ?? "", verifier: JSON.parse(sessionStorage.getItem("sp.login") ?? "{}").verifier as string };
  }

  it("exchanges the code together with the verifier and returns where the person was going", async () => {
    const { net, state, verifier } = await started();
    const { tokens, returnTo } = await completeSignIn(CONFIG, `?code=abc&state=${state}`, net.fetch);
    expect(returnTo).toBe("/stock");
    expect(tokens).toMatchObject({ accessToken: "access-1", refreshToken: "refresh-1" });
    expect(tokens.expiresAt).toBeGreaterThan(Date.now() + 3_000_000);
    const form = new URLSearchParams(net.calls.at(-1)?.body ?? "");
    expect(Object.fromEntries(form)).toMatchObject({ grant_type: "authorization_code", code: "abc", code_verifier: verifier, client_id: "web", redirect_uri: `${window.location.origin}/auth/callback` });
    expect(sessionStorage.getItem("sp.login")).toBeNull();
  });

  it("rejects a callback whose state is not the one this tab created (a forged or replayed link)", async () => {
    const { net } = await started();
    await expect(completeSignIn(CONFIG, "?code=abc&state=forged", net.fetch)).rejects.toMatchObject({ code: "bad_state" });
    expect(net.calls.some((c) => c.url.pathname === "/token")).toBe(false);           // no code was ever exchanged
  });

  it("gives an attempt one chance: the pending login is gone even after a failure", async () => {
    const { net, state } = await started();
    await expect(completeSignIn(CONFIG, `?code=abc&state=wrong`, net.fetch)).rejects.toThrow();
    await expect(completeSignIn(CONFIG, `?code=abc&state=${state}`, net.fetch)).rejects.toMatchObject({ code: "no_pending_login" });
  });

  it("refuses a callback that no sign-in in this tab started", async () => {
    await expect(completeSignIn(CONFIG, "?code=abc&state=x", provider().fetch)).rejects.toMatchObject({ code: "no_pending_login" });
  });

  it("refuses a sign-in started too long ago", async () => {
    const { net, state } = await started();
    const pending = JSON.parse(sessionStorage.getItem("sp.login") ?? "{}");
    sessionStorage.setItem("sp.login", JSON.stringify({ ...pending, startedAt: Date.now() - 11 * 60 * 1000 }));
    await expect(completeSignIn(CONFIG, `?code=abc&state=${state}`, net.fetch)).rejects.toMatchObject({ code: "no_pending_login" });
  });

  it("reports the provider's refusal (for example the person pressed cancel)", async () => {
    const { net, state } = await started();
    await expect(completeSignIn(CONFIG, `?error=access_denied&state=${state}`, net.fetch)).rejects.toMatchObject({ code: "provider_refused", detail: "access_denied" });
  });

  it("reports a token endpoint that refuses or fails", async () => {
    let { net, state } = await started(fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY, "POST https://idp.example.test/token": json({ error: "invalid_grant" }, 400) }));
    await expect(completeSignIn(CONFIG, `?code=abc&state=${state}`, net.fetch)).rejects.toMatchObject({ code: "provider_refused" });
    ({ net, state } = await started(fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY, "POST https://idp.example.test/token": json({}, 502) })));
    await expect(completeSignIn(CONFIG, `?code=abc&state=${state}`, net.fetch)).rejects.toMatchObject({ code: "provider_unreachable" });
    ({ net, state } = await started(fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY, "POST https://idp.example.test/token": json({ token_type: "Bearer" }) })));
    await expect(completeSignIn(CONFIG, `?code=abc&state=${state}`, net.fetch)).rejects.toMatchObject({ code: "bad_response" });
  });
});

describe("where to return to", () => {
  it.each([["/stock", "/stock"], ["/stock?q=milk", "/stock?q=milk"], ["/", "/"]])("keeps %s", (input, output) => expect(safeReturnTo(input)).toBe(output));
  it.each(["https://evil.example", "//evil.example", "/\\evil.example", "javascript:alert(1)", "stock", "", "/auth/callback", "/auth/callback?code=1", "/a\nb"])(
    "turns %j into the home page", (input) => expect(safeReturnTo(input)).toBe("/"));
  it("copes with nothing at all", () => {
    expect(safeReturnTo(null)).toBe("/");
    expect(safeReturnTo(undefined)).toBe("/");
  });
});

describe("refreshing and signing out", () => {
  it("keeps the old refresh token when the provider does not send a new one, and takes the new one when it does", async () => {
    const net = fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY, "POST https://idp.example.test/token": () => tokenResponse("a2", null) });
    expect((await refreshTokens(CONFIG, "r0", net.fetch)).refreshToken).toBe("r0");
    const rotating = fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY, "POST https://idp.example.test/token": () => tokenResponse("a2", "r1") });
    expect((await refreshTokens(CONFIG, "r0", rotating.fetch)).refreshToken).toBe("r1");
  });

  it("turns a refused refresh into 'session expired' but leaves an outage as an outage", async () => {
    const refused = fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY, "POST https://idp.example.test/token": json({ error: "invalid_grant" }, 400) });
    await expect(refreshTokens(CONFIG, "r0", refused.fetch)).rejects.toMatchObject({ code: "session_expired" });
    const outage = fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY, "POST https://idp.example.test/token": json({}, 503) });
    await expect(refreshTokens(CONFIG, "r0", outage.fetch)).rejects.toMatchObject({ code: "provider_unreachable" });
  });

  it("builds the provider's sign-out address, returning to this app's home page, or nothing if the provider has none", async () => {
    const url = new URL((await signOutUrl(CONFIG, provider().fetch)) ?? "");
    expect(url.origin + url.pathname).toBe("https://idp.example.test/logout");
    expect(url.searchParams.get("post_logout_redirect_uri")).toBe(`${window.location.origin}/`);
    forgetDiscovery();
    const without = fakeFetch({ "GET https://idp.example.test/.well-known/openid-configuration": { ...DISCOVERY, end_session_endpoint: undefined } });
    expect(await signOutUrl(CONFIG, without.fetch)).toBeNull();
  });

  it("the error type carries a stable code for the screen to translate", () => {
    const error = new AuthFlowError("bad_state", "x");
    expect(error.code).toBe("bad_state");
    expect(error.message).toContain("bad_state");
  });
});
