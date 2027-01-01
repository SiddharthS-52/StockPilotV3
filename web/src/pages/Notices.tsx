import type { ApiError } from "../api/client";
import type { Me, Organisation } from "../api/types";
import { useAuth } from "../auth/AuthProvider";
import { useI18n } from "../i18n";
import { ErrorPanel } from "../ui/States";

function Frame({ title, children }: { title: string; children: React.ReactNode }) {
  const { t } = useI18n();
  const { signOut } = useAuth();
  return (
    <div className="screen-center">
      <main className="card narrow">
        <p className="brand-large">StockPilot</p>
        <h1>{title}</h1>
        {children}
        <button type="button" className="button link" onClick={() => void signOut()}>{t("account.signOut")}</button>
      </main>
    </div>
  );
}

export function NoOrganisation({ me }: { me: Me }) {
  const { t } = useI18n();
  return (
    <Frame title={t("none.title")}>
      <p>{t("none.body", { who: me.email ?? me.name ?? "" })}</p>
      <p className="muted">{t("none.help")}</p>
    </Frame>
  );
}

export function NoStores({ organisation }: { organisation: Organisation }) {
  const { t } = useI18n();
  return (
    <Frame title={t("nostores.title")}>
      <p>{t("nostores.body", { organisation: organisation.name })}</p>
    </Frame>
  );
}

export function StartupError({ error, onRetry }: { error: ApiError; onRetry: () => void }) {
  return (
    <div className="screen-center">
      <main className="card narrow"><ErrorPanel error={error} onRetry={onRetry} /></main>
    </div>
  );
}
