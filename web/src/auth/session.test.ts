import { beforeEach, describe, expect, it } from "vitest";
import { forgetDiscovery } from "./oidc";
import { Session } from "./session";
import { CONFIG, DISCOVERY, fakeFetch, json, tokenResponse } from "../test/fakes";
import type { TokenSet } from "./oidc";

beforeEach(() => forgetDiscovery());

const discovery = { "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY };
const tokens = (over: Partial<TokenSet> = {}): TokenSet => ({ accessToken: "a1", expiresAt: Date.now() + 3_600_000, refreshToken: "r1", ...over });

describe("the session", () => {
  it("keeps the access token in memory only, and the refresh token in this tab's storage", () => {
    const session = new Session(CONFIG, fakeFetch(discovery).fetch);
    session.adopt(tokens());
    expect(sessionStorage.getItem("sp.refresh")).toBe("r1");
    expect(JSON.stringify({ ...sessionStorage })).not.toContain("a1");
    expect(JSON.stringify({ ...localStorage })).not.toContain("a1");
    expect(JSON.stringify({ ...localStorage })).not.toContain("r1");
  });

  it("uses the token it has while it is comfortably valid", async () => {
    const net = fakeFetch(discovery);
    const session = new Session(CONFIG, net.fetch);
    session.adopt(tokens());
    expect(await session.accessToken()).toBe("a1");
    expect(net.calls).toHaveLength(0);
  });

  it("refreshes shortly before expiry, not after", async () => {
    let now = 1_000_000;
    const net = fakeFetch({ ...discovery, "POST https://idp.example.test/token": () => tokenResponse("a2", "r2") });
    const session = new Session(CONFIG, net.fetch, sessionStorage, () => now);
    session.adopt(tokens({ expiresAt: now + 120_000 }));
    expect(await session.accessToken()).toBe("a1");
    now += 100_000;                                           // 20 s left: inside the 30 s margin
    expect(await session.accessToken()).toBe("a2");
    expect(sessionStorage.getItem("sp.refresh")).toBe("r2");
  });

  it("shares one refresh between simultaneous callers (the provider rotates refresh tokens, so two at once would break each other)", async () => {
    const net = fakeFetch({ ...discovery, "POST https://idp.example.test/token": async () => { await new Promise((r) => setTimeout(r, 20)); return tokenResponse("a2", "r2"); } });
    const session = new Session(CONFIG, net.fetch);
    session.adopt(tokens({ expiresAt: Date.now() - 1 }));
    expect(await Promise.all([session.accessToken(), session.accessToken(), session.accessToken()])).toEqual(["a2", "a2", "a2"]);
    expect(net.to("/token")).toHaveLength(1);
  });

  it("forces a refresh when asked, even if the token looks valid", async () => {
    const net = fakeFetch({ ...discovery, "POST https://idp.example.test/token": () => tokenResponse("a2", "r2") });
    const session = new Session(CONFIG, net.fetch);
    session.adopt(tokens());
    expect(await session.accessToken(true)).toBe("a2");
  });

  it("can restore a session after a reload from the refresh token alone", async () => {
    sessionStorage.setItem("sp.refresh", "r-old");
    const net = fakeFetch({ ...discovery, "POST https://idp.example.test/token": () => tokenResponse("a9", "r9") });
    const session = new Session(CONFIG, net.fetch);
    expect(session.hasRefreshToken()).toBe(true);
    expect(await session.accessToken()).toBe("a9");
    expect(new URLSearchParams(net.to("/token")[0]?.body ?? "").get("refresh_token")).toBe("r-old");
  });

  it("forgets everything when the provider says the session is over, and when asked to", async () => {
    const net = fakeFetch({ ...discovery, "POST https://idp.example.test/token": () => json({ error: "invalid_grant" }, 400) });
    const session = new Session(CONFIG, net.fetch);
    session.adopt(tokens({ expiresAt: Date.now() - 1 }));
    await expect(session.accessToken()).rejects.toMatchObject({ code: "session_expired" });
    expect(session.hasRefreshToken()).toBe(false);
    session.adopt(tokens());
    session.clear();
    expect(session.hasRefreshToken()).toBe(false);
    await expect(session.accessToken()).rejects.toMatchObject({ code: "session_expired" });
  });

  it("keeps the refresh token through a provider outage so the person can simply try again", async () => {
    const net = fakeFetch({ ...discovery, "POST https://idp.example.test/token": () => json({}, 503) });
    const session = new Session(CONFIG, net.fetch);
    session.adopt(tokens({ expiresAt: Date.now() - 1 }));
    await expect(session.accessToken()).rejects.toMatchObject({ code: "provider_unreachable" });
    expect(session.hasRefreshToken()).toBe(true);
  });
});
