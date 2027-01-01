import { describe, expect, it, vi } from "vitest";
import { ApiError, createApi } from "./client";
import { fakeFetch, json } from "../test/fakes";

function setup(routes: Parameters<typeof fakeFetch>[0], tokens: string[] = ["t1", "t2"]) {
  const net = fakeFetch(routes);
  const onSessionEnded = vi.fn();
  const token = vi.fn(async (force?: boolean) => (force ? (tokens[1] ?? "t2") : (tokens[0] ?? "t1")));
  return { net, onSessionEnded, token, api: createApi({ baseUrl: "https://api.example.test", token, onSessionEnded, fetchImpl: net.fetch }) };
}

describe("the API client", () => {
  it("sends the token, the organisation and store choice, and a request id", async () => {
    const { api, net } = setup({ "GET https://api.example.test/inventory/status": { items: [] } });
    await api.get("/inventory/status", { tenantId: "t-1", storeId: "s-1", query: { q: "milk", status: "", critical: true, limit: 50, skip: undefined, none: null } });
    const call = net.calls[0];
    expect(call?.headers).toMatchObject({ Authorization: "Bearer t1", "X-Tenant-Id": "t-1", "X-Store-Id": "s-1", Accept: "application/json" });
    expect(call?.headers["X-Request-Id"]).toMatch(/^[a-f0-9]{32}$/);
    expect(call?.url.search).toBe("?q=milk&critical=true&limit=50");              // empty, null and undefined values are left out
  });

  it("leaves the choice headers off when none is given, and sends a JSON body with the right type", async () => {
    const { api, net } = setup({ "POST https://api.example.test/analysis/runs": { ok: true } });
    await api.request("/analysis/runs", { method: "POST", body: { as_of: null } });
    expect(net.calls[0]?.headers).not.toHaveProperty("X-Tenant-Id");
    expect(net.calls[0]?.headers["Content-Type"]).toBe("application/json");
    expect(net.calls[0]?.body).toBe('{"as_of":null}');
  });

  it("gives every request its own id", async () => {
    const { api, net } = setup({ "GET https://api.example.test/me": {} });
    await api.get("/me");
    await api.get("/me");
    expect(net.calls[0]?.headers["X-Request-Id"]).not.toBe(net.calls[1]?.headers["X-Request-Id"]);
  });

  it("retries once with a freshly refreshed token after a 401, then carries on", async () => {
    let n = 0;
    const { api, net, token, onSessionEnded } = setup({ "GET https://api.example.test/me": () => (++n === 1 ? json({ detail: "invalid or expired token" }, 401) : { ok: 1 }) });
    expect(await api.get("/me")).toEqual({ ok: 1 });
    expect(net.calls.map((c) => c.headers.Authorization)).toEqual(["Bearer t1", "Bearer t2"]);
    expect(token).toHaveBeenLastCalledWith(true);
    expect(onSessionEnded).not.toHaveBeenCalled();
  });

  it("ends the session when even a fresh token is refused, and does not loop", async () => {
    const { api, net, onSessionEnded } = setup({ "GET https://api.example.test/me": json({ detail: "invalid or expired token" }, 401) });
    await expect(api.get("/me")).rejects.toMatchObject({ status: 401 });
    expect(net.calls).toHaveLength(2);
    expect(onSessionEnded).toHaveBeenCalledTimes(1);
  });

  it("ends the session when the refresh itself fails", async () => {
    const net = fakeFetch({ "GET https://api.example.test/me": json({}, 401) });
    const onSessionEnded = vi.fn();
    const api = createApi({ baseUrl: "https://api.example.test", token: async (force) => { if (force) throw new Error("refresh refused"); return "t1"; }, onSessionEnded, fetchImpl: net.fetch });
    await expect(api.get("/me")).rejects.toMatchObject({ status: 401 });
    expect(onSessionEnded).toHaveBeenCalledTimes(1);
  });

  it("turns API errors into ApiError with the server's words, the request id and any findings", async () => {
    const { api } = setup({ "POST https://api.example.test/workflow/items/1/approve": json({ detail: "blocked by policy", findings: [{ code: "over_budget" }] }, 409, { "X-Request-Id": "abc12345" }) });
    const error = await api.request("/workflow/items/1/approve", { method: "POST" }).catch((e: unknown) => e as ApiError);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 409, detail: "blocked by policy", requestId: "abc12345", findings: [{ code: "over_budget" }] });
  });

  it("makes sense of validation errors (a list) and of answers that are not JSON", async () => {
    const { api } = setup({
      "GET https://api.example.test/a": json({ detail: [{ msg: "value is not a valid uuid" }, { msg: "field required" }] }, 422),
      "GET https://api.example.test/b": new Response("<html>bad gateway</html>", { status: 502 }),
    });
    await expect(api.get("/a")).rejects.toMatchObject({ status: 422, detail: "value is not a valid uuid; field required" });
    await expect(api.get("/b")).rejects.toMatchObject({ status: 502, detail: "the server answered 502" });
  });

  it("reports an unreachable server as a network failure, with the id it tried", async () => {
    const onSessionEnded = vi.fn();
    const api = createApi({ baseUrl: "https://api.example.test", token: async () => "t1", onSessionEnded, fetchImpl: (async () => { throw new TypeError("Failed to fetch"); }) as typeof fetch });
    const error = (await api.get("/me").catch((e: unknown) => e)) as ApiError;
    expect(error).toMatchObject({ status: 0, isNetwork: true });
    expect(error.requestId).toMatch(/^[a-f0-9]{32}$/);
  });

  it("lets a cancelled request stay cancelled instead of pretending the network failed", async () => {
    const controller = new AbortController();
    const fetchImpl = (async () => { throw new DOMException("aborted", "AbortError"); }) as typeof fetch;
    const api = createApi({ baseUrl: "https://api.example.test", token: async () => "t1", onSessionEnded: () => undefined, fetchImpl });
    controller.abort();
    await expect(api.get("/me", { signal: controller.signal })).rejects.toMatchObject({ name: "AbortError" });
  });

  it("handles 204 No Content", async () => {
    const { api } = setup({ "DELETE https://api.example.test/team/members/1": json(null, 204) });
    expect(await api.request("/team/members/1", { method: "DELETE" })).toBeNull();
  });
});
