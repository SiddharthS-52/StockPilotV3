import { useState } from "react";
import { useLocation } from "react-router-dom";
import { useAuth } from "../auth/AuthProvider";
import { AuthFlowError } from "../auth/oidc";
import { useI18n } from "../i18n";

export function SignIn() {
  const { t } = useI18n();
  const { signIn, notice } = useAuth();
  const location = useLocation();
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  async function start() {
    setBusy(true);
    setProblem(null);
    try {
      await signIn(location.pathname + location.search);
    } catch (error) {
      setBusy(false);
      setProblem(error instanceof AuthFlowError && error.code === "provider_unreachable" ? t("signin.unreachable") : t("signin.failed"));
      console.error("sign-in could not start", error);
    }
  }

  return (
    <div className="screen-center">
      <main className="card narrow">
        <p className="brand-large">StockPilot</p>
        <h1>{t("signin.title")}</h1>
        <p className="muted">{t("signin.intro")}</p>
        {notice === "session_ended" ? <p className="notice" role="status">{t("signin.sessionEnded")}</p> : null}
        {problem ? <p className="notice notice-error" role="alert">{problem}</p> : null}
        <button type="button" className="button primary wide" onClick={start} disabled={busy}>{busy ? t("signin.opening") : t("signin.button")}</button>
      </main>
    </div>
  );
}
