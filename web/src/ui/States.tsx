import type { ReactNode } from "react";
import { ApiError } from "../api/client";
import { useI18n } from "../i18n";

export function Loading({ label }: { label?: string }) {
  const { t } = useI18n();
  return (
    <div className="state" role="status" aria-live="polite">
      <span className="spinner" aria-hidden="true" />
      <span>{label ?? t("common.loading")}</span>
    </div>
  );
}

export function ErrorPanel({ error, onRetry }: { error: ApiError; onRetry?: () => void }) {
  const { t } = useI18n();
  const message = error.isNetwork ? t("error.network") : error.status === 403 ? t("error.forbidden") : error.status >= 500 ? t("error.server") : error.detail;
  return (
    <div className="state state-error" role="alert">
      <p className="state-title">{error.status >= 400 && error.status < 500 && error.status !== 403 && error.status !== 404 ? t("error.refused") : t("error.title")}</p>
      <p>{message}</p>
      {error.requestId ? <p className="muted small">{t("error.reference", { id: error.requestId })}</p> : null}
      {onRetry ? <button type="button" className="button" onClick={onRetry}>{t("common.retry")}</button> : null}
    </div>
  );
}

export function EmptyState({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="state">
      <p className="state-title">{title}</p>
      {children ? <p className="muted">{children}</p> : null}
      {action}
    </div>
  );
}
