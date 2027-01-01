import { describe, expect, it } from "vitest";
import { challengeFor, randomToken } from "./pkce";

describe("PKCE", () => {
  it("computes the S256 challenge of the RFC 7636 example", async () => {
    expect(await challengeFor("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")).toBe("E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM");
  });

  it("makes long, URL-safe, never repeated secrets", () => {
    const seen = new Set(Array.from({ length: 50 }, () => randomToken()));
    expect(seen.size).toBe(50);
    for (const value of seen) {
      expect(value).toMatch(/^[A-Za-z0-9_-]{43}$/);          // 32 bytes -> 43 characters, the RFC's minimum
    }
    expect(randomToken(48)).toHaveLength(64);
  });
});
