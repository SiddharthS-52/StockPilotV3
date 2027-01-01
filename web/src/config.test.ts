import { describe, expect, it } from "vitest";
import { isSecureEnough, readConfig } from "./config";

const FULL = { VITE_API_BASE_URL: "https://api.example.com/", VITE_AUTH_ISSUER: "https://idp.example.com/realms/x", VITE_AUTH_CLIENT_ID: "web", VITE_AUTH_AUDIENCE: "api" };

describe("configuration", () => {
  it("reads a complete production setup, keeping the issuer exactly as written", () => {
    const result = readConfig({ ...FULL, DEV: false });
    expect(result).toMatchObject({ ok: true, config: { apiBaseUrl: "https://api.example.com", issuer: "https://idp.example.com/realms/x", clientId: "web", audience: "api" } });
  });

  it("refuses to start half-configured in production, naming what is missing", () => {
    const result = readConfig({ DEV: false });
    expect(result.ok).toBe(false);
    expect(!result.ok && result.problems.join(" ")).toMatch(/VITE_API_BASE_URL.*VITE_AUTH_ISSUER.*VITE_AUTH_CLIENT_ID.*VITE_AUTH_AUDIENCE/);
  });

  it("has working defaults for local development only", () => {
    expect(readConfig({ DEV: true })).toMatchObject({ ok: true, config: { apiBaseUrl: "http://localhost:8000", issuer: "http://localhost:8081/" } });
  });

  it("never sends tokens over plain http except on the developer's own computer", () => {
    expect(isSecureEnough("https://api.example.com")).toBe(true);
    expect(isSecureEnough("http://localhost:8000")).toBe(true);
    expect(isSecureEnough("http://127.0.0.1:8000")).toBe(true);
    expect(isSecureEnough("http://api.example.com")).toBe(false);
    expect(isSecureEnough("http://localhost.evil.example")).toBe(false);
    expect(isSecureEnough("javascript:alert(1)")).toBe(false);
    expect(isSecureEnough("not a url")).toBe(false);
    const result = readConfig({ ...FULL, VITE_API_BASE_URL: "http://api.example.com", DEV: false });
    expect(!result.ok && result.problems.join(" ")).toMatch(/VITE_API_BASE_URL must be an https address/);
  });

  it("takes a custom scope when given", () => {
    expect(readConfig({ ...FULL, VITE_AUTH_SCOPE: "openid", DEV: false })).toMatchObject({ config: { scope: "openid" } });
  });
});
