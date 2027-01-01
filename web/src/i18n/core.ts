/** Message lookup. English only for now (decision D12), but no screen contains a literal sentence: every text comes from a catalogue keyed by
 *  a stable name, and every number, date and amount goes through the formatters, so adding a language later is adding a catalogue. */
import { en } from "./en";

export type MessageKey = keyof typeof en;
export type Vars = Record<string, string | number>;
export const LOCALE = "en-CA";

/** A message is a sentence, or `{ one, other }` when it depends on a count (other languages may add more forms: zero, few, many...). */
export type Message = string | { one: string; other: string };

function fill(template: string, vars: Vars | undefined): string {
  return template.replace(/\{(\w+)\}/g, (whole, name: string) => (vars && name in vars ? String(vars[name]) : whole));
}

export function translate(key: MessageKey, vars?: Vars, catalogue: Record<string, Message> = en, locale = LOCALE): string {
  const message = catalogue[key];
  if (message === undefined) return key;                 // a missing text shows its name: ugly, visible, and a test fails before release
  if (typeof message === "string") return fill(message, vars);
  const count = vars && typeof vars.count === "number" ? vars.count : 0;
  const form = new Intl.PluralRules(locale).select(count) === "one" ? message.one : message.other;
  return fill(form, { ...vars, count: formatNumber(count) });
}

export function formatNumber(value: number, options?: Intl.NumberFormatOptions): string {
  return new Intl.NumberFormat(LOCALE, options).format(value);
}

export function formatMoney(value: number, currency: string): string {
  return new Intl.NumberFormat(LOCALE, { style: "currency", currency }).format(value);
}

/** A calendar day such as `2026-10-25` (a store's business date, not an instant) shown as a day, never shifted by the viewer's time zone. */
export function formatDay(isoDay: string, style: "long" | "short" = "long"): string {
  const [y, m, d] = isoDay.split("-").map(Number);
  if (!y || !m || !d) return isoDay;
  return new Intl.DateTimeFormat(LOCALE, { dateStyle: style === "long" ? "long" : "medium", timeZone: "UTC" }).format(new Date(Date.UTC(y, m - 1, d)));
}

export function formatDateTime(iso: string, timeZone?: string): string {
  return new Intl.DateTimeFormat(LOCALE, { dateStyle: "medium", timeStyle: "short", timeZone }).format(new Date(iso));
}
