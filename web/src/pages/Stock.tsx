import { useEffect, useState } from "react";
import { ApiError } from "../api/client";
import type { StockItem, StockPage } from "../api/types";
import { useI18n, type MessageKey } from "../i18n";
import { useReady } from "../state/Workspace";
import { PageHeader } from "../ui/PageHeader";
import { EmptyState, ErrorPanel, Loading } from "../ui/States";

const PAGE = 50;
const STATUSES = ["Understock", "Healthy", "Overstock"] as const;
const STATUS_LABEL: Record<string, MessageKey> = { Understock: "stock.status.low", Healthy: "stock.status.healthy", Overstock: "stock.status.over" };
const STATUS_MARK: Record<string, string> = { Understock: "▼", Healthy: "✓", Overstock: "▲" };

function StatusBadge({ status }: { status: string }) {
  const { t } = useI18n();
  const label = STATUS_LABEL[status];
  return <span className={`status status-${status.toLowerCase()}`}><span aria-hidden="true">{STATUS_MARK[status] ?? "•"}</span> {label ? t(label) : status}</span>;
}

function useDebounced<T>(value: T, ms: number): T {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const id = setTimeout(() => setSettled(value), ms);
    return () => clearTimeout(id);
  }, [value, ms]);
  return settled;
}

export function Stock() {
  const { t, number, day } = useI18n();
  const { api, scope } = useReady();
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("");
  const [critical, setCritical] = useState(false);
  const q = useDebounced(search.trim(), 300);

  const [items, setItems] = useState<StockItem[]>([]);
  const [total, setTotal] = useState(0);
  const [asOf, setAsOf] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ApiError | null>(null);
  const [missing, setMissing] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [more, setMore] = useState(0);                       // how many extra pages the person asked for with the current filters

  useEffect(() => setMore(0), [q, status, critical, scope.tenantId, scope.storeId]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    const offset = more * PAGE;
    api.get<StockPage>("/inventory/status", { ...scope, query: { q: q || undefined, status: status || undefined, critical: critical ? true : undefined, limit: PAGE, offset }, signal: controller.signal })
      .then((page) => {
        if (controller.signal.aborted) return;
        setItems((current) => (offset === 0 ? page.items : [...current, ...page.items]));
        setTotal(page.total);
        setAsOf(page.run.as_of);
        setMissing(false);
        setLoading(false);
      }, (e: unknown) => {
        if (controller.signal.aborted) return;
        if (e instanceof ApiError && e.status === 404) {
          setMissing(true);
          setItems([]);
          setTotal(0);
        } else setError(e instanceof ApiError ? e : new ApiError(0, "unexpected error"));
        setLoading(false);
      });
    return () => controller.abort();
  }, [api, scope.tenantId, scope.storeId, q, status, critical, more, attempt]);   // eslint-disable-line react-hooks/exhaustive-deps

  const cover = (item: StockItem) => (item.days_cover === null ? t("stock.noCover") : t("stock.days", { count: Math.round(item.days_cover * 10) / 10 }));
  const next = (item: StockItem) => (item.next_delivery_day ? t("stock.delivery", { day: day(item.next_delivery_day, "short") }) : "");
  const filtered = Boolean(q || status || critical);

  return (
    <>
      <PageHeader title={t("stock.title")} subtitle={asOf ? t("stock.asOf", { day: day(asOf) }) : undefined} />
      <form className="filters" role="search" onSubmit={(e) => e.preventDefault()}>
        <label>
          <span>{t("stock.search")}</span>
          <input type="search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder={t("stock.searchHint")} autoComplete="off" />
        </label>
        <label>
          <span>{t("stock.statusFilter")}</span>
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">{t("stock.statusAll")}</option>
            {STATUSES.map((s) => <option key={s} value={s}>{t(STATUS_LABEL[s] as MessageKey)}</option>)}
          </select>
        </label>
        <label className="check">
          <input type="checkbox" checked={critical} onChange={(e) => setCritical(e.target.checked)} />
          <span>{t("stock.criticalOnly")}</span>
        </label>
      </form>

      {error ? <ErrorPanel error={error} onRetry={() => setAttempt((n) => n + 1)} /> : null}
      {missing ? <EmptyState title={t("stock.noAnalysisTitle")}>{t("stock.noAnalysisBody")}</EmptyState> : null}
      {loading && items.length === 0 ? <Loading /> : null}
      {!loading && !error && !missing && items.length === 0 ? <EmptyState title={filtered ? t("stock.noMatches") : t("stock.empty")} /> : null}

      {items.length > 0 ? (
        <>
          <p className="muted small" aria-live="polite">{t("stock.count", { count: total })}</p>
          <table className="table only-wide">
            <caption className="visually-hidden">{t("stock.title")}</caption>
            <thead>
              <tr>
                <th scope="col">{t("stock.col.product")}</th>
                <th scope="col">{t("stock.col.category")}</th>
                <th scope="col" className="num">{t("stock.col.onHand")}</th>
                <th scope="col" className="num">{t("stock.col.cover")}</th>
                <th scope="col">{t("stock.col.status")}</th>
                <th scope="col">{t("stock.col.incoming")}</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.sku}>
                  <th scope="row"><span className="row-title">{item.item_name}</span><span className="muted small sku">{item.sku}</span></th>
                  <td>{item.category}</td>
                  <td className="num">{number(item.current_units)}</td>
                  <td className="num">{cover(item)}</td>
                  <td><StatusBadge status={item.status} />{item.critical ? <span className="badge badge-critical">{t("stock.critical")}</span> : null}</td>
                  <td>{item.pending_units > 0 ? t("stock.incoming", { units: number(item.pending_units), when: next(item) }) : ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <ul className="cards only-narrow">
            {items.map((item) => (
              <li key={item.sku} className="card-row">
                <div className="row-top">
                  <p className="row-title">{item.item_name}</p>
                  <StatusBadge status={item.status} />
                </div>
                <p className="muted small">{item.sku} · {item.category}{item.critical ? ` · ${t("stock.critical")}` : ""}</p>
                <p className="small">{t("stock.onHandLine", { units: number(item.current_units), cover: cover(item) })}</p>
                {item.pending_units > 0 ? <p className="muted small">{t("stock.incoming", { units: number(item.pending_units), when: next(item) })}</p> : null}
              </li>
            ))}
          </ul>
          {items.length < total ? (
            <div className="more"><button type="button" className="button" onClick={() => setMore((n) => n + 1)} disabled={loading}>{loading ? t("common.loading") : t("stock.more", { shown: number(items.length), total: number(total) })}</button></div>
          ) : null}
        </>
      ) : null}
    </>
  );
}
