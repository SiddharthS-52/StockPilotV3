import type { IconName } from "./ui/Icon";
import type { MessageKey } from "./i18n";
import type { Role } from "./api/types";
import { atLeast } from "./state/roles";

export interface NavEntry {
  path: string;
  label: MessageKey;
  icon: IconName;
  /** The lowest role that is offered this screen (the API enforces the real rule). */
  minimum: Role;
}

/** The navigation, in order. A screen is added here and in App.tsx; the bar, the guard and the tests all read this one list. */
export const NAV: readonly NavEntry[] = [
  { path: "/", label: "nav.today", icon: "today", minimum: "manager" },
  { path: "/stock", label: "nav.stock", icon: "stock", minimum: "staff" },
];

export function homeFor(role: Role): string {
  return NAV.find((entry) => atLeast(role, entry.minimum))?.path ?? "/stock";
}
