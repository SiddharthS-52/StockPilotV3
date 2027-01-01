import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { en } from "./en";
import { formatDay, formatMoney, formatNumber, translate, type Message } from "./core";

const SRC = join(import.meta.dirname, "..");

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return name === "test" ? [] : sources(path);
    return /\.(ts|tsx)$/.test(name) && !/\.test\.tsx?$/.test(name) && name !== "en.ts" ? [path] : [];
  });
}

describe("the message catalogue", () => {
  const code = sources(SRC).map((file) => readFileSync(file, "utf8")).join("\n");
  const keys = Object.keys(en);
  const literal = [...code.matchAll(/["'`]([a-z]+(?:\.[A-Za-z_]+)+)["'`]/g)].map((m) => m[1] as string).filter((k) => /^(common|error|crash|config|signin|callback|choose|none|nostores|shell|nav|account|role|today|kind|stock|notfound|forbidden)\./.test(k));
  const prefixes = [...code.matchAll(/`([a-z]+\.)\$\{/g)].map((m) => m[1] as string);

  it("contains every text the screens ask for", () => {
    const missing = [...new Set(literal)].filter((key) => !(key in en));
    expect(missing).toEqual([]);
  });

  it("has no text that nothing uses (dead sentences rot and get translated for nothing)", () => {
    const used = new Set(literal);
    const unused = keys.filter((key) => !used.has(key) && !prefixes.some((p) => key.startsWith(p)));
    expect(unused).toEqual([]);
  });

  it("writes plural forms with a count, and every value is a non-empty sentence", () => {
    for (const [key, value] of Object.entries(en) as [string, Message][]) {
      const forms = typeof value === "string" ? [value] : [value.one, value.other];
      for (const form of forms) expect(form.trim(), key).not.toBe("");
      if (typeof value !== "string") expect([value.one, value.other].every((f) => f.includes("{count}")), key).toBe(true);
    }
  });

  it("shows no product name or figure in a fixed sentence (values are passed in, never glued on)", () => {
    for (const [key, value] of Object.entries(en) as [string, Message][]) {
      if (typeof value === "string") expect(value, key).not.toMatch(/\$\d|\d{4}-\d{2}-\d{2}/);
    }
  });
});

describe("translate", () => {
  it("fills in values and leaves unknown placeholders visible", () => {
    expect(translate("none.title")).toBe("No organisation yet");
    expect(translate("stock.onHandLine", { units: "20", cover: "3 days" })).toBe("20 on hand · lasts about 3 days");
    expect(translate("stock.onHandLine", { units: "20" })).toContain("{cover}");
  });

  it("chooses the singular or plural form by count and formats the number", () => {
    expect(translate("stock.count", { count: 1 })).toBe("1 product");
    expect(translate("stock.count", { count: 0 })).toBe("0 products");
    expect(translate("stock.count", { count: 1234 })).toBe("1,234 products");
    expect(translate("stock.days", { count: 1.5 })).toBe("1.5 days");
  });

  it("shows the key itself when a text is missing, rather than nothing", () => {
    expect(translate("not.a.key" as never)).toBe("not.a.key");
  });

  it("uses another catalogue when given one (this is how a second language will work)", () => {
    expect(translate("none.title", undefined, { "none.title": "Aucune organisation" })).toBe("Aucune organisation");
  });
});

describe("formatting", () => {
  it("formats amounts in the store's currency", () => {
    expect(formatMoney(475.86, "CAD")).toMatch(/\$475\.86/);
    expect(formatMoney(1234.5, "CAD")).toMatch(/1,234\.50/);
  });

  it("formats numbers with thousands separators", () => {
    expect(formatNumber(1234567)).toBe("1,234,567");
  });

  it("shows a store's calendar day as that day, whatever time zone the viewer is in", () => {
    expect(formatDay("2026-10-25")).toBe("October 25, 2026");
    expect(formatDay("2026-01-01", "short")).toBe("Jan 1, 2026");
    expect(formatDay("not-a-day")).toBe("not-a-day");
  });
});
