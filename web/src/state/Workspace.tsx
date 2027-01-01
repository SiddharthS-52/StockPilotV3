/** Which organisation and store the person is working in. The API decides what they may reach; this only remembers their choice. */
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { ApiError } from "../api/client";
import type { Me, Organisation, Role, Store } from "../api/types";
import { useAuth } from "../auth/AuthProvider";
import { loadChoice, pickOrganisation, pickStore, saveChoice } from "./choice";

export type WorkspaceState =
  | { phase: "loading" }
  | { phase: "error"; error: ApiError }
  | { phase: "no-organisation"; me: Me }
  | { phase: "choose-organisation"; me: Me }
  | { phase: "choose-store"; me: Me; organisation: Organisation; stores: Store[] }
  | { phase: "no-stores"; me: Me; organisation: Organisation }
  | { phase: "ready"; me: Me; organisation: Organisation; store: Store; stores: Store[]; role: Role };

export interface Workspace {
  state: WorkspaceState;
  selectOrganisation: (tenantId: string) => void;
  selectStore: (storeId: string) => void;
  /** Show the chooser again (keeps the current organisation when it is the only one). */
  change: () => void;
  reload: () => void;
}

const Context = createContext<Workspace | null>(null);

export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const { api } = useAuth();
  const [me, setMe] = useState<Me | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [tenantId, setTenantId] = useState<string | null>(null);
  const [stores, setStores] = useState<Store[] | null>(null);
  const [storeId, setStoreId] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    api.get<Me>("/me", { signal: controller.signal }).then((loaded) => {
      setMe(loaded);
      const remembered = loadChoice(loaded.user_id);
      setTenantId(pickOrganisation(loaded, remembered)?.tenant_id ?? null);
      setStoreId(remembered?.storeId ?? null);
    }, (e: unknown) => {
      if (!controller.signal.aborted) setError(e instanceof ApiError ? e : new ApiError(0, "unexpected error"));
    });
    return () => controller.abort();
  }, [api, attempt]);

  useEffect(() => {
    setStores(null);
    if (!me || !tenantId) return;
    const controller = new AbortController();
    api.get<Store[]>("/stores", { tenantId, signal: controller.signal }).then((loaded) => {
      setStores(loaded);
      const picked = pickStore(loaded, loadChoice(me.user_id), tenantId);
      setStoreId(picked?.id ?? null);
    }, (e: unknown) => {
      if (!controller.signal.aborted) setError(e instanceof ApiError ? e : new ApiError(0, "unexpected error"));
    });
    return () => controller.abort();
  }, [api, me, tenantId]);

  const remember = useCallback((tenant: string | null, store: string | null) => {
    if (me) saveChoice(me.user_id, tenant ? { tenantId: tenant, storeId: store } : null);
  }, [me]);

  const selectOrganisation = useCallback((id: string) => {
    setStoreId(null);
    setTenantId(id);
    remember(id, null);
  }, [remember]);

  const selectStore = useCallback((id: string) => {
    setStoreId(id);
    if (tenantId) remember(tenantId, id);
  }, [remember, tenantId]);

  const change = useCallback(() => {
    setStoreId(null);
    if (me && me.organisations.length > 1) setTenantId(null);
    remember(me && me.organisations.length === 1 ? (me.organisations[0]?.tenant_id ?? null) : null, null);
  }, [me, remember]);

  const state = useMemo<WorkspaceState>(() => {
    if (error) return { phase: "error", error };
    if (!me) return { phase: "loading" };
    if (me.organisations.length === 0) return { phase: "no-organisation", me };
    const organisation = me.organisations.find((o) => o.tenant_id === tenantId);
    if (!organisation) return { phase: "choose-organisation", me };
    if (!stores) return { phase: "loading" };
    if (stores.length === 0) return { phase: "no-stores", me, organisation };
    const store = stores.find((s) => s.id === storeId);
    if (!store) return { phase: "choose-store", me, organisation, stores };
    return { phase: "ready", me, organisation, store, stores, role: organisation.role };
  }, [error, me, tenantId, stores, storeId]);

  const reload = useCallback(() => setAttempt((n) => n + 1), []);
  const value = useMemo<Workspace>(() => ({ state, selectOrganisation, selectStore, change, reload }), [state, selectOrganisation, selectStore, change, reload]);
  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function useWorkspace(): Workspace {
  const workspace = useContext(Context);
  if (!workspace) throw new Error("useWorkspace must be used inside <WorkspaceProvider>");
  return workspace;
}

/** For screens inside the shell: the workspace is known to be ready. */
export function useReady() {
  const { state } = useWorkspace();
  const { api } = useAuth();
  if (state.phase !== "ready") throw new Error("this screen needs a chosen organisation and store");
  return { ...state, scope: { tenantId: state.organisation.tenant_id, storeId: state.store.id }, api };
}
