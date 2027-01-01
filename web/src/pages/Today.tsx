import { useState } from "react";
import { ApiError } from "../api/client";
import type { AnalysisRun, RecommendationPage } from "../api/types";
import { useQuery } from "../api/useQuery";
import { useI18n, type MessageKey } from "../i18n";
import { atLeast } from "../state/roles";
import { useReady } from "../state/Workspace";
import { PageHeader } from "../ui/PageHeader";
import { EmptyState, ErrorPanel, Loading } from "../ui/States";

const KIND_LABEL: Record<string, MessageKey> = {
  reorder: "kind.reorder", markdown: "kind.markdown", price: "kind.price", count: "kind.count", silent_check: "kind.silent_check", data_issue: "kind.data_issue",
};

function Tile({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="tile">
      <dt>{label}</dt>
      <dd>{value}</dd>
      {hint ? <small className="muted">{hint}</small> : null}
    </div>
  );
}

export function Today() {
  const { t, number, money, day } = useI18n();
  const { api, scope, store, role } = useReady();
  const [running, setRunning] = useState(false);
  const [runError, setRunError] = useState<ApiError | null>(null);

  const run = useQuery<AnalysisRun | null>(async (signal) => {
    try {
      return await api.get<AnalysisRun>("/analysis/runs/latest", { ...scope, signal });
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return null;        // nothing analysed yet is a state, not a failure
      throw e;
    }
  }, [scope.tenantId, scope.storeId]);

  const actions = useQuery<RecommendationPage | null>(async (signal) => {
    try {
      return await api.get<RecommendationPage>("/planning/recommendations", { ...scope, query: { limit: 6 }, signal });
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return null;
      throw e;
    }
  }, [scope.tenantId, scope.storeId]);

  async function analyse() {
    setRunning(true);
    setRunError(null);
    try {
      await api.request("/analysis/runs", { method: "POST", body: {}, ...scope });
      run.reload();
      actions.reload();
    } catch (e) {
      setRunError(e instanceof ApiError ? e : new ApiError(0, "unexpected error"));
    } finally {
      setRunning(false);
    }
  }

  const canRun = atLeast(role, "manager");
  const button = (label: MessageKey) => canRun ? <button type="button" className="button" onClick={() => void analyse()} disabled={running}>{running ? t("today.analysing") : t(label)}</button> : null;
  const current = run.data;
  const subtitle = current ? t("today.asOf", { day: day(current.as_of), time: `${String(current.now_hour).padStart(2, "0")}:${String(current.now_minute).padStart(2, "0")}` }) : store.name;

  return (
    <>
      <PageHeader title={t("today.title")} subtitle={subtitle} actions={current ? button("today.analyse") : null} />
      {runError ? <ErrorPanel error={runError} /> : null}
      {run.loading && !current ? <Loading /> : null}
      {run.error ? <ErrorPanel error={run.error} onRetry={run.reload} /> : null}
      {!run.loading && !run.error && !current ? (
        <EmptyState title={t("today.emptyTitle")} action={button("today.analyseFirst")}>{t("today.emptyBody")}</EmptyState>
      ) : null}
      {current ? (
        <>
          <section aria-labelledby="numbers">
            <h2 id="numbers">{t("today.numbers")}</h2>
            <dl className="tiles">
              <Tile label={t("today.low")} value={number(current.summary.understock ?? 0)} hint={t("today.lowHint")} />
              <Tile label={t("today.over")} value={number(current.summary.overstock ?? 0)} hint={t("today.overHint")} />
              <Tile label={t("today.purchases")} value={money(current.summary.purchase_budget ?? 0, store.currency)} hint={t("today.purchasesHint")} />
              <Tile label={t("today.expiring")} value={money(current.summary.expiring_cost ?? 0, store.currency)} hint={t("today.expiringHint")} />
              <Tile label={t("today.margin")} value={money(current.summary.margin_opportunity ?? 0, store.currency)} hint={t("today.marginHint")} />
              <Tile label={t("today.quality")} value={t("today.qualityValue", { score: number(current.quality.score) })} hint={t("today.qualityHint", { count: current.quality.open_issues })} />
            </dl>
          </section>
          <section aria-labelledby="attention">
            <h2 id="attention">{t("today.attention")}</h2>
            {actions.error ? <ErrorPanel error={actions.error} onRetry={actions.reload} /> : null}
            {actions.data && actions.data.items.length === 0 ? <p className="muted">{t("today.nothing")}</p> : null}
            <ul className="cards">
              {actions.data?.items.map((item) => (
                <li key={item.id} className="card-row">
                  <span className="badge">{KIND_LABEL[item.kind] ? t(KIND_LABEL[item.kind] as MessageKey) : item.kind}</span>
                  <p className="row-title">{item.title}</p>
                  <p className="muted small">{item.detail}</p>
                </li>
              ))}
            </ul>
            {actions.data && actions.data.total > actions.data.items.length ? <p className="muted small">{t("today.more", { count: actions.data.total - actions.data.items.length })}</p> : null}
          </section>
        </>
      ) : null}
    </>
  );
}
