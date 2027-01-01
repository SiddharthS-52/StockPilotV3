import type { Role } from "../api/types";

const RANK: Record<Role, number> = { staff: 0, manager: 1, owner: 2 };

/** What the SCREEN offers. The API enforces every rule itself; this only avoids showing people buttons and pages that would be refused. */
export function atLeast(role: Role, minimum: Role): boolean {
  return RANK[role] >= RANK[minimum];
}
