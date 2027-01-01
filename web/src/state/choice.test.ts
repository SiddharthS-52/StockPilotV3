import { describe, expect, it } from "vitest";
import { loadChoice, pickOrganisation, pickStore, saveChoice } from "./choice";
import { atLeast } from "./roles";
import { me, STORE } from "../test/fakes";

const two = me([{ id: "o1", name: "Maple", role: "manager" }, { id: "o2", name: "Harbour", role: "owner" }]);
const one = me([{ id: "o1", name: "Maple", role: "manager" }]);
const stores = [STORE, { ...STORE, id: "s2", name: "Second" }];

describe("remembering where the person works", () => {
  it("starts in the only organisation, and asks when there are several", () => {
    expect(pickOrganisation(one, null)?.tenant_id).toBe("o1");
    expect(pickOrganisation(two, null)).toBeNull();
  });

  it("goes back to the remembered organisation if the person still belongs to it", () => {
    expect(pickOrganisation(two, { tenantId: "o2", storeId: null })?.tenant_id).toBe("o2");
    expect(pickOrganisation(two, { tenantId: "gone", storeId: null })).toBeNull();
    expect(pickOrganisation(one, { tenantId: "gone", storeId: null })?.tenant_id).toBe("o1");
  });

  it("picks the only store, the remembered one if still open to them, and otherwise asks", () => {
    expect(pickStore([STORE], null, "o1")?.id).toBe("s1");
    expect(pickStore(stores, null, "o1")).toBeNull();
    expect(pickStore(stores, { tenantId: "o1", storeId: "s2" }, "o1")?.id).toBe("s2");
    expect(pickStore(stores, { tenantId: "o1", storeId: "removed" }, "o1")).toBeNull();
    expect(pickStore(stores, { tenantId: "other-org", storeId: "s2" }, "o1")).toBeNull();     // a store remembered for a different organisation is not trusted
    expect(pickStore([], null, "o1")).toBeNull();
  });

  it("keeps the choice per person, so a shared computer does not carry one person's choice to the next", () => {
    saveChoice("alice", { tenantId: "o1", storeId: "s2" });
    expect(loadChoice("alice")).toEqual({ tenantId: "o1", storeId: "s2" });
    expect(loadChoice("bob")).toBeNull();
    saveChoice("alice", null);
    expect(loadChoice("alice")).toBeNull();
  });

  it("ignores a damaged remembered choice", () => {
    localStorage.setItem("sp.workspace.alice", "{nope");
    expect(loadChoice("alice")).toBeNull();
    localStorage.setItem("sp.workspace.alice", JSON.stringify({ tenantId: 5 }));
    expect(loadChoice("alice")).toBeNull();
  });
});

describe("roles", () => {
  it("orders staff < manager < owner", () => {
    expect(atLeast("owner", "manager")).toBe(true);
    expect(atLeast("manager", "manager")).toBe(true);
    expect(atLeast("staff", "manager")).toBe(false);
    expect(atLeast("staff", "staff")).toBe(true);
  });
});
