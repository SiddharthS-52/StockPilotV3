import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { forgetDiscovery, buildAuthorizeUrl } from "./auth/oidc";
import { CONFIG, DISCOVERY, fakeFetch, json, me, STORE, tokenResponse } from "./test/fakes";

type Routes = Parameters<typeof fakeFetch>[0];
const API = "https://api.example.test";

const RUN = {
  id: "r1", as_of: "2026-10-25", now_hour: 11, now_minute: 0, sku_count: 50, created_at: "2026-10-25T15:00:00Z",
  summary: { understock: 7, overstock: 10, purchase_budget: 475.86, expiring_cost: 372.34, margin_opportunity: 634.24, data_score: 76 },
  quality: { score: 76, open_issues: 24, missing_cost_items: 2, duplicate_barcodes: 1, impossible_counts: 5 }, tables: {},
};
const ITEMS = [
  { sku: "BAK-003", item_name: "Croissants 4 Pack", category: "Bakery", barcode: null, status: "Understock", critical: true, current_units: 0, days_cover: 0, daily_units: 3.9, pending_units: 30, next_delivery_day: "2026-10-28" },
  { sku: "DAI-001", item_name: "2% Milk 2 L", category: "Dairy", barcode: null, status: "Healthy", critical: false, current_units: 20, days_cover: 3.2, daily_units: 6, pending_units: 0, next_delivery_day: null },
];

function base(orgs: Parameters<typeof me>[0], extra: Routes = {}): Routes {
  return {
    "GET https://idp.example.test/.well-known/openid-configuration": DISCOVERY,
    "POST https://idp.example.test/token": () => tokenResponse("access-2", "refresh-2"),
    [`GET ${API}/me`]: me(orgs),
    [`GET ${API}/stores`]: [STORE],
    [`GET ${API}/analysis/runs/latest`]: RUN,
    [`GET ${API}/planning/recommendations`]: { run: { id: "r1", as_of: "2026-10-25" }, total: 8, items: [{ id: "a", kind: "reorder", title: "Order 18 x Chicken", detail: "20 on hand", priority: 1 }] },
    [`GET ${API}/inventory/status`]: { run: { id: "r1", as_of: "2026-10-25" }, total: 2, limit: 50, offset: 0, items: ITEMS },
    ...extra,
  };
}

function open(path: string, routes: Routes, { signedIn = true }: { signedIn?: boolean } = {}) {
  const navigate = vi.fn<(url: string) => void>();
  if (signedIn) sessionStorage.setItem("sp.refresh", "refresh-1");
  window.history.pushState({}, "", path);
  const net = fakeFetch(routes);
  render(<App config={CONFIG} fetchImpl={net.fetch} navigate={navigate} />);
  return { net, navigate };
}

const navBar = () => screen.getByRole("navigation", { name: "Main" });

beforeEach(() => forgetDiscovery());

describe("signing in", () => {
  it("shows the sign-in page to someone who is signed out, and sends them to the provider", async () => {
    const { navigate } = open("/stock?x=1", base([]), { signedIn: false });
    fireEvent.click(await screen.findByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(1));
    const url = new URL(navigate.mock.calls[0]?.[0] as string);
    expect(url.origin).toBe("https://idp.example.test");
    expect(url.searchParams.get("code_challenge_method")).toBe("S256");
    expect(JSON.parse(sessionStorage.getItem("sp.login") ?? "{}").returnTo).toBe("/stock?x=1");       // comes back to where they were going
  });

  it("says so when the sign-in service cannot be reached", async () => {
    const { navigate } = open("/", { "GET https://idp.example.test/.well-known/openid-configuration": json({}, 503) }, { signedIn: false });
    fireEvent.click(await screen.findByRole("button", { name: "Sign in" }));
    expect((await screen.findByRole("alert")).textContent).toContain("could not be reached");
    expect(navigate).not.toHaveBeenCalled();
    vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  it("finishes sign-in on the callback page and lands where the person was going", async () => {
    const net0 = fakeFetch(base([{ id: "o1", name: "Maple", role: "owner" }]));
    const authorize = new URL(await buildAuthorizeUrl(CONFIG, "/stock", net0.fetch));
    window.history.pushState({}, "", `/auth/callback?code=abc&state=${authorize.searchParams.get("state")}`);
    render(<App config={CONFIG} fetchImpl={net0.fetch} navigate={vi.fn()} />);
    expect(await screen.findByRole("heading", { name: "Stock" })).toBeTruthy();
    expect(window.location.pathname).toBe("/stock");
    expect(sessionStorage.getItem("sp.refresh")).toBe("refresh-2");
    expect(sessionStorage.getItem("sp.login")).toBeNull();
  });

  it("explains a callback it cannot trust and offers to start again", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    const { navigate } = open("/auth/callback?code=abc&state=forged", base([]), { signedIn: false });
    expect((await screen.findByRole("alert")).textContent).toContain("expired or was already used");
    fireEvent.click(screen.getByRole("button", { name: "Start again" }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
  });

  it("returns to the sign-in page, with an explanation, when the session ends", async () => {
    open("/", base([{ id: "o1", name: "Maple", role: "owner" }], { [`GET ${API}/me`]: json({ detail: "invalid or expired token" }, 401) }));
    expect(await screen.findByText("Your session ended, so please sign in again.")).toBeTruthy();
    expect(sessionStorage.getItem("sp.refresh")).toBeNull();
  });

  it("signs out: forgets the tokens and visits the provider's sign-out page", async () => {
    const { navigate } = open("/", base([{ id: "o1", name: "Maple", role: "owner" }]));
    await screen.findByRole("heading", { name: "Today" });
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(String(navigate.mock.calls[0]?.[0])).toContain("https://idp.example.test/logout");
    expect(sessionStorage.getItem("sp.refresh")).toBeNull();
    expect(await screen.findByRole("button", { name: "Sign in" })).toBeTruthy();
  });
});

describe("the account menu", () => {
  const menu = () => document.querySelector("details.account") as HTMLDetailsElement;

  it("closes on Escape (returning focus to its button) and on a click elsewhere, but not on a click inside", async () => {
    open("/", base([{ id: "o1", name: "Maple", role: "manager" }]));
    await screen.findByRole("heading", { name: "Today" });
    menu().open = true;
    fireEvent.click(screen.getByText(/olivia@example.test/));
    expect(menu().open).toBe(true);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(menu().open).toBe(false);
    expect(document.activeElement).toBe(menu().querySelector("summary"));
    menu().open = true;
    fireEvent.click(document.body);
    expect(menu().open).toBe(false);
  });

  it("stays open for other keys", async () => {
    open("/", base([{ id: "o1", name: "Maple", role: "manager" }]));
    await screen.findByRole("heading", { name: "Today" });
    menu().open = true;
    fireEvent.keyDown(document, { key: "a" });
    expect(menu().open).toBe(true);
  });

  it("forgets the tokens even when the provider is unreachable during sign-out", async () => {
    let down = false;
    const { navigate } = open("/", base([{ id: "o1", name: "Maple", role: "owner" }], {
      "GET https://idp.example.test/.well-known/openid-configuration": () => (down ? json({}, 503) : DISCOVERY),
    }));
    await screen.findByRole("heading", { name: "Today" });
    forgetDiscovery();
    down = true;
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("button", { name: "Sign in" })).toBeTruthy();
    expect(sessionStorage.getItem("sp.refresh")).toBeNull();
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe("choosing where to work", () => {
  it("goes straight in when there is one organisation and one store, and shows where you are", async () => {
    open("/", base([{ id: "o1", name: "Maple Corner", role: "owner" }]));
    expect(await screen.findByRole("heading", { name: "Today" })).toBeTruthy();
    const bar = within(document.querySelector("header.topbar") as HTMLElement);
    expect(bar.getByText("Maple Corner")).toBeTruthy();
    expect(bar.getByText("Main St")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Change organisation or store" })).toBeNull();        // nothing to switch to
  });

  it("asks which organisation, then carries on, and remembers the answer", async () => {
    const orgs = [{ id: "o1", name: "Maple Corner", role: "manager" as const }, { id: "o2", name: "Harbour Foods", role: "owner" as const }];
    const first = open("/", base(orgs));
    expect(await screen.findByRole("heading", { name: "Choose an organisation" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Harbour Foods/ }));
    expect(await screen.findByRole("heading", { name: "Today" })).toBeTruthy();
    expect(first.net.to("/stores")[0]?.headers["X-Tenant-Id"]).toBe("o2");
    expect(first.net.to("/analysis/runs/latest")[0]?.headers).toMatchObject({ "X-Tenant-Id": "o2", "X-Store-Id": "s1" });
    document.body.innerHTML = "";
    open("/", base(orgs));                                                                              // next visit: no question
    expect(await screen.findByRole("heading", { name: "Today" })).toBeTruthy();
  });

  it("lets the person change organisation later from the account menu", async () => {
    const orgs = [{ id: "o1", name: "Maple Corner", role: "manager" as const }, { id: "o2", name: "Harbour Foods", role: "owner" as const }];
    open("/", base(orgs));
    fireEvent.click(await screen.findByRole("button", { name: /Maple Corner/ }));
    await screen.findByRole("heading", { name: "Today" });
    fireEvent.click(screen.getByRole("button", { name: "Change organisation or store" }));
    expect(await screen.findByRole("heading", { name: "Choose an organisation" })).toBeTruthy();
  });

  it("asks which store when there are several", async () => {
    const two = [STORE, { ...STORE, id: "s2", name: "Dockside" }];
    const { net } = open("/", base([{ id: "o1", name: "Harbour", role: "owner" }], { [`GET ${API}/stores`]: two }));
    expect(await screen.findByRole("heading", { name: "Choose a store" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Dockside/ }));
    expect(await screen.findByRole("heading", { name: "Today" })).toBeTruthy();
    await waitFor(() => expect(net.to("/analysis/runs/latest")[0]?.headers["X-Store-Id"]).toBe("s2"));
  });

  it("tells someone who belongs to nothing what to do", async () => {
    open("/", base([]));
    expect(await screen.findByRole("heading", { name: "No organisation yet" })).toBeTruthy();
    expect(screen.getByText(/olivia@example.test/)).toBeTruthy();
  });

  it("tells someone with an organisation but no store", async () => {
    open("/", base([{ id: "o1", name: "Maple", role: "staff" }], { [`GET ${API}/stores`]: [] }));
    expect(await screen.findByRole("heading", { name: "No store available" })).toBeTruthy();
  });

  it("shows a start-up failure with a way to retry and a reference to quote", async () => {
    open("/", base([], { [`GET ${API}/me`]: json({ detail: "internal error", request_id: "req-123" }, 500, { "X-Request-Id": "req12345" }) }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The server had a problem");
    expect(alert.textContent).toContain("req12345");
    expect(within(alert).getByRole("button", { name: "Try again" })).toBeTruthy();
  });
});

describe("navigation and roles", () => {
  it("offers a manager both screens", async () => {
    open("/", base([{ id: "o1", name: "Maple", role: "manager" }]));
    await screen.findByRole("heading", { name: "Today" });
    expect(within(navBar()).getAllByRole("link").map((a) => a.textContent)).toEqual(["Today", "Stock"]);
    expect(within(navBar()).getByRole("link", { name: "Today" }).getAttribute("aria-current")).toBe("page");
  });

  it("offers staff only the stock screen and starts them there", async () => {
    open("/", base([{ id: "o1", name: "Maple", role: "staff" }]));
    expect(await screen.findByRole("heading", { name: "Stock" })).toBeTruthy();
    expect(within(navBar()).getAllByRole("link").map((a) => a.textContent)).toEqual(["Stock"]);
    expect(window.location.pathname).toBe("/stock");
  });

  it("does not ask the API for planning data on behalf of staff", async () => {
    const { net } = open("/", base([{ id: "o1", name: "Maple", role: "staff" }]));
    await screen.findByRole("heading", { name: "Stock" });
    expect(net.calls.filter((c) => c.url.pathname.startsWith("/analysis") || c.url.pathname.startsWith("/planning"))).toEqual([]);
  });

  it("shows a page that does not exist as not found, with a way home", async () => {
    open("/nowhere", base([{ id: "o1", name: "Maple", role: "manager" }]));
    expect(await screen.findByRole("heading", { name: "Page not found" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "Go to the start page" }).getAttribute("href")).toBe("/");
  });

  it("moves focus to the screen's title when a screen opens (for keyboard and screen-reader users)", async () => {
    open("/", base([{ id: "o1", name: "Maple", role: "manager" }]));
    const title = await screen.findByRole("heading", { name: "Today" });
    await waitFor(() => expect(document.activeElement).toBe(title));
    fireEvent.click(within(navBar()).getByRole("link", { name: "Stock" }));
    const stock = await screen.findByRole("heading", { name: "Stock" });
    await waitFor(() => expect(document.activeElement).toBe(stock));
    expect(document.title).toBe("Stock · StockPilot");
  });

  it("has a skip link and labelled landmarks", async () => {
    open("/", base([{ id: "o1", name: "Maple", role: "manager" }]));
    await screen.findByRole("heading", { name: "Today" });
    expect(screen.getByRole("link", { name: "Skip to content" }).getAttribute("href")).toBe("#main");
    expect(screen.getByRole("main")).toBeTruthy();
    expect(document.querySelector("header.topbar")).toBeTruthy();
  });
});

describe("Today", () => {
  it("shows the numbers in the store's currency and what needs attention", async () => {
    open("/", base([{ id: "o1", name: "Maple", role: "manager" }]));
    await screen.findByRole("heading", { name: "Today" });
    expect(await screen.findByText("$475.86")).toBeTruthy();
    expect(screen.getByText("$372.34")).toBeTruthy();
    expect(screen.getByText("76 / 100")).toBeTruthy();
    expect(screen.getByText("24 open issues to review")).toBeTruthy();
    expect(screen.getByText("Based on stock as of October 25, 2026, 11:00")).toBeTruthy();
    expect(await screen.findByText("Order 18 x Chicken")).toBeTruthy();
    expect(screen.getByText("7 more suggestions not shown")).toBeTruthy();
  });

  it("explains an unanalysed store and lets a manager run the first analysis", async () => {
    const { net } = open("/", base([{ id: "o1", name: "Maple", role: "manager" }], {
      [`GET ${API}/analysis/runs/latest`]: json({ detail: "no analysis has been run for this store yet" }, 404),
      [`GET ${API}/planning/recommendations`]: json({ detail: "none" }, 404),
      [`POST ${API}/analysis/runs`]: () => json({ detail: "this store has no opening balance yet, so there is nothing to analyse" }, 422, { "X-Request-Id": "ref-777" }),
    }));
    expect(await screen.findByText("Nothing has been analysed yet")).toBeTruthy();
    expect(screen.getAllByRole("button", { name: /analysis/i })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Run the first analysis" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("no opening balance");
    expect(alert.textContent).toContain("We could not do that");
    expect(alert.textContent).toContain("ref-777");
    expect(net.to("/analysis/runs")[0]?.method).toBe("POST");
  });

  it("refreshes the numbers after a successful analysis", async () => {
    let runs = 0;
    const { net } = open("/", base([{ id: "o1", name: "Maple", role: "owner" }], {
      [`GET ${API}/analysis/runs/latest`]: () => { runs += 1; return { ...RUN, summary: { ...RUN.summary, understock: runs === 1 ? 7 : 3 } }; },
      [`POST ${API}/analysis/runs`]: () => json({ reused: false }, 201),
    }));
    await screen.findByText("7");
    fireEvent.click(screen.getByRole("button", { name: "Refresh analysis" }));
    await screen.findByText("3");
    expect(net.to("/analysis/runs/latest")).toHaveLength(2);
  });
});

describe("Stock", () => {
  async function stock(role: "manager" | "staff" = "manager", extra: Routes = {}, shown = "2 products") {
    const opened = open("/stock", base([{ id: "o1", name: "Maple", role }], extra));
    await screen.findByText(shown);
    return opened;
  }

  it("lists products, most urgent first as the API orders them, with words as well as colours for status", async () => {
    await stock();
    expect(screen.getAllByText("Croissants 4 Pack").length).toBeGreaterThan(0);        // the table and the phone cards both carry the row
    expect(screen.getAllByText(/Running low/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Healthy/).length).toBeGreaterThan(0);
    expect(screen.getByText("2 products")).toBeTruthy();
    expect(screen.queryAllByText("no recent sales")).toHaveLength(0);           // only products without a cover figure say this
    expect(screen.getAllByText(/30 on the way \(by Oct 28, 2026\)/).length).toBeGreaterThan(0);
    expect(screen.getByRole("table")).toBeTruthy();
    expect(within(screen.getByRole("table")).getByRole("columnheader", { name: "Product" })).toBeTruthy();
  });

  it("asks the API to search, filter by status, and show critical products only", async () => {
    const { net } = await stock();
    fireEvent.change(screen.getByRole("searchbox", { name: "Search" }), { target: { value: " milk " } });
    await waitFor(() => expect(net.to("/inventory/status").at(-1)?.url.searchParams.get("q")).toBe("milk"));
    fireEvent.change(screen.getByRole("combobox", { name: "Status" }), { target: { value: "Understock" } });
    await waitFor(() => expect(net.to("/inventory/status").at(-1)?.url.searchParams.get("status")).toBe("Understock"));
    fireEvent.click(screen.getByRole("checkbox", { name: "Critical products only" }));
    await waitFor(() => expect(net.to("/inventory/status").at(-1)?.url.searchParams.get("critical")).toBe("true"));
    const last = net.to("/inventory/status").at(-1);
    expect(last?.headers).toMatchObject({ "X-Tenant-Id": "o1", "X-Store-Id": "s1" });
  });

  it("says so when nothing matches", async () => {
    let calls = 0;
    await stock("manager", { [`GET ${API}/inventory/status`]: () => { calls += 1; return { run: { id: "r1", as_of: "2026-10-25" }, total: calls === 1 ? 2 : 0, limit: 50, offset: 0, items: calls === 1 ? ITEMS : [] }; } });
    fireEvent.change(screen.getByRole("searchbox", { name: "Search" }), { target: { value: "zzz" } });
    expect(await screen.findByText("No products match your search.")).toBeTruthy();
  });

  it("loads more on request and appends to what is shown", async () => {
    const page = (offset: number) => ({ run: { id: "r1", as_of: "2026-10-25" }, total: 3, limit: 2, offset, items: offset === 0 ? ITEMS : [{ ...ITEMS[1], sku: "Z-9", item_name: "Zucchini" }] });
    const { net } = await stock("manager", { [`GET ${API}/inventory/status`]: (call: { url: URL }) => page(Number(call.url.searchParams.get("offset"))) }, "3 products");
    fireEvent.click(screen.getByRole("button", { name: "Show more (2 of 3)" }));
    expect((await screen.findAllByText("Zucchini")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("Croissants 4 Pack").length).toBeGreaterThan(0);
    expect(net.to("/inventory/status").at(-1)?.url.searchParams.get("offset")).toBe("50");
    expect(screen.queryByRole("button", { name: /Show more/ })).toBeNull();
  });

  it("explains that stock levels appear after the first analysis", async () => {
    open("/stock", base([{ id: "o1", name: "Maple", role: "staff" }], { [`GET ${API}/inventory/status`]: json({ detail: "no analysis" }, 404) }));
    expect(await screen.findByText("Stock levels are not available yet")).toBeTruthy();
  });

  it("shows a failed load with a retry that works", async () => {
    let fail = true;
    open("/stock", base([{ id: "o1", name: "Maple", role: "staff" }], { [`GET ${API}/inventory/status`]: () => (fail ? json({ detail: "boom" }, 503) : { run: { id: "r1", as_of: "2026-10-25" }, total: 2, limit: 50, offset: 0, items: ITEMS }) }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Something went wrong");
    fail = false;
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    expect((await screen.findAllByText("Croissants 4 Pack")).length).toBeGreaterThan(0);
  });
});

describe("set-up problems", () => {
  it("names what is missing instead of showing a blank page", () => {
    vi.stubEnv("DEV", false);
    window.history.pushState({}, "", "/");
    render(<App />);
    expect(screen.getByRole("alert").textContent).toContain("VITE_API_BASE_URL is not set");
    vi.unstubAllEnvs();
  });
});
