import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { contentSecurityPolicy } from "../vite.config";

describe("the page's content-security policy", () => {
  const policy = contentSecurityPolicy("https://api.example.com/v1", "https://idp.example.com/realms/x");
  const directive = (name: string) => policy.split("; ").find((d) => d.startsWith(name + " ")) ?? "";

  it("allows network calls only to this site, the API and the sign-in provider", () => {
    expect(directive("connect-src")).toBe("connect-src 'self' https://api.example.com https://idp.example.com");
  });

  it("allows scripts and styles only from this site: no inline code, no eval, no other hosts", () => {
    expect(directive("script-src")).toBe("script-src 'self'");
    expect(directive("style-src")).toBe("style-src 'self'");
    expect(policy).not.toMatch(/unsafe-inline|unsafe-eval|\*/);
    expect(directive("default-src")).toBe("default-src 'self'");
    expect(directive("object-src")).toBe("object-src 'none'");
    expect(directive("base-uri")).toBe("base-uri 'none'");
  });

  it("lets forms post only to this site (and the provider)", () => {
    expect(directive("form-action")).toBe("form-action 'self' https://idp.example.com");
  });

  it("does not list the same origin twice, and copes with settings that are missing", () => {
    expect(contentSecurityPolicy("https://same.example.com", "https://same.example.com/x")).toContain("connect-src 'self' https://same.example.com;");
    expect(contentSecurityPolicy("", "")).toContain("connect-src 'self';");
  });
});

describe("the source keeps to that policy", () => {
  function files(dir: string): string[] {
    return readdirSync(dir).flatMap((name) => {
      const path = join(dir, name);
      return statSync(path).isDirectory() ? files(path) : /\.(tsx?|css|html)$/.test(name) ? [path] : [];
    });
  }

  it("has no inline style attributes, which the policy would block", () => {
    const offenders = files(join(import.meta.dirname)).filter((f) => !f.endsWith(".test.ts") && !f.endsWith(".test.tsx") && /\bstyle=\{\{|\bstyle="/.test(readFileSync(f, "utf8")));
    expect(offenders).toEqual([]);
  });

  it("does not build HTML from strings or run code from strings", () => {
    const offenders = files(join(import.meta.dirname)).filter((f) => !/\.test\.tsx?$/.test(f) && /dangerouslySetInnerHTML|\beval\(|new Function\(|innerHTML\s*=/.test(readFileSync(f, "utf8")));
    expect(offenders).toEqual([]);
  });
});
