import { useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../auth/AuthProvider";
import { AuthFlowError } from "../auth/oidc";
import { useI18n, type MessageKey } from "../i18n";
import { Loading } from "../ui/States";

const REASON: Record<AuthFlowError["code"], MessageKey> = {
  provider_unreachable: "signin.unreachable",
  provider_refused: "callback.refused",
  bad_state: "callback.expired",
  no_pending_login: "callback.expired",
  bad_response: "signin.failed",
  session_expired: "signin.failed",
};

/** Where the identity provider sends the person back to. Completes sign-in, then continues to where they were headed. */
export function Callback() {
  const { t } = useI18n();
  const { finishSignIn, signIn } = useAuth();
  const navigate = useNavigate();
  const { search } = useLocation();
  const [failure, setFailure] = useState<MessageKey | null>(null);

  useEffect(() => {
    let cancelled = false;
    finishSignIn(search).then(
      (returnTo) => {
        if (!cancelled) navigate(returnTo, { replace: true });
      },
      (error: unknown) => {
        if (cancelled) return;
        console.error("sign-in failed", error);
        setFailure(error instanceof AuthFlowError ? REASON[error.code] : "signin.failed");
      });
    return () => {
      cancelled = true;
    };
  }, [finishSignIn, navigate, search]);

  if (!failure) return <div className="screen-center"><Loading label={t("callback.finishing")} /></div>;
  return (
    <div className="screen-center">
      <main className="card narrow" role="alert">
        <h1>{t("callback.failedTitle")}</h1>
        <p>{t(failure)}</p>
        <button type="button" className="button primary" onClick={() => void signIn("/")}>{t("callback.tryAgain")}</button>
      </main>
    </div>
  );
}
