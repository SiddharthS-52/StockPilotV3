import type { Me, Organisation, Store } from "../api/types";

export interface Choice {
  tenantId: string;
  storeId: string | null;
}

const KEY = (userId: string) => `sp.workspace.${userId}`;

export function loadChoice(userId: string, storage: Storage = localStorage): Choice | null {
  try {
    const value = JSON.parse(storage.getItem(KEY(userId)) ?? "null") as Partial<Choice> | null;
    return value && typeof value.tenantId === "string" ? { tenantId: value.tenantId, storeId: typeof value.storeId === "string" ? value.storeId : null } : null;
  } catch {
    return null;
  }
}

export function saveChoice(userId: string, choice: Choice | null, storage: Storage = localStorage): void {
  if (choice) storage.setItem(KEY(userId), JSON.stringify(choice));
  else storage.removeItem(KEY(userId));
}

/** The organisation to start in: the remembered one if it is still valid, the only one if there is just one, otherwise none (ask). */
export function pickOrganisation(me: Me, remembered: Choice | null): Organisation | null {
  const found = remembered && me.organisations.find((o) => o.tenant_id === remembered.tenantId);
  if (found) return found;
  return me.organisations.length === 1 ? (me.organisations[0] ?? null) : null;
}

/** The store to start in: the remembered one if still available, the only one if there is just one, otherwise none (ask). */
export function pickStore(stores: Store[], remembered: Choice | null, tenantId: string): Store | null {
  const found = remembered && remembered.tenantId === tenantId && stores.find((s) => s.id === remembered.storeId);
  if (found) return found;
  return stores.length === 1 ? (stores[0] ?? null) : null;
}
