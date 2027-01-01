import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { AuthProvider, useAuth } from "./auth/AuthProvider";
import { readConfig, type AppConfig } from "./config";
import { I18nProvider, useI18n } from "./i18n";
import { Callback } from "./pages/Callback";
import { ChooseWorkspace } from "./pages/ChooseWorkspace";
import { NotAllowed, NotFound } from "./pages/Misc";
import { NoOrganisation, NoStores, StartupError } from "./pages/Notices";
import { SignIn } from "./pages/SignIn";
import { Stock } from "./pages/Stock";
import { Today } from "./pages/Today";
import { homeFor, NAV } from "./routes";
import { atLeast } from "./state/roles";
import { useReady, useWorkspace, WorkspaceProvider } from "./state/Workspace";
import { ErrorBoundary } from "./ui/ErrorBoundary";
import { Shell } from "./ui/Shell";
import { Loading } from "./ui/States";
import { useMemo, type ReactElement } from "react";
import type { NavEntry } from "./routes";

function Splash() {
  return <div className="screen-center"><Loading /></div>;
}

/** The screen's own role rule, mirrored from the navigation so a typed address cannot show a page the bar would not offer. */
function Guarded({ entry, children }: { entry: NavEntry; children: ReactElement }) {
  const { role } = useReady();
  return atLeast(role, entry.minimum) ? children : <NotAllowed />;
}

const PAGES: Record<string, ReactElement> = { "/": <Today />, "/stock": <Stock /> };

function Home() {
  const { role } = useReady();
  const target = homeFor(role);
  return target === "/" ? <Guarded entry={NAV[0] as NavEntry}><Today /></Guarded> : <Navigate to={target} replace />;
}

function Workspace() {
  const { state, reload } = useWorkspace();
  switch (state.phase) {
    case "loading": return <Splash />;
    case "error": return <StartupError error={state.error} onRetry={reload} />;
    case "no-organisation": return <NoOrganisation me={state.me} />;
    case "choose-organisation": return <ChooseWorkspace organisations={state.me.organisations} />;
    case "choose-store": return <ChooseWorkspace stores={state.stores} />;
    case "no-stores": return <NoStores organisation={state.organisation} />;
    case "ready":
      return (
        <Routes>
          <Route element={<Shell />}>
            <Route index element={<Home />} />
            {NAV.filter((entry) => entry.path !== "/").map((entry) => (
              <Route key={entry.path} path={entry.path.slice(1)} element={<Guarded entry={entry}>{PAGES[entry.path] as ReactElement}</Guarded>} />
            ))}
            <Route path="*" element={<NotFound />} />
          </Route>
        </Routes>
      );
  }
}

function Screens() {
  const { status } = useAuth();
  return (
    <Routes>
      <Route path="/auth/callback" element={<Callback />} />
      <Route path="*" element={status === "starting" ? <Splash /> : status === "signedOut" ? <SignIn /> : <WorkspaceProvider><Workspace /></WorkspaceProvider>} />
    </Routes>
  );
}

function ConfigProblem({ problems }: { problems: string[] }) {
  const { t } = useI18n();
  return (
    <div className="screen-center">
      <main className="card narrow" role="alert">
        <h1>{t("config.title")}</h1>
        <p>{t("config.body")}</p>
        <ul>{problems.map((p) => <li key={p}><code>{p}</code></li>)}</ul>
      </main>
    </div>
  );
}

/** `fetchImpl` and `navigate` exist so tests can stand in for the network and the browser; production passes neither. */
export function App({ config: given, fetchImpl, navigate }: { config?: AppConfig; fetchImpl?: typeof fetch; navigate?: (url: string) => void }) {
  const result = useMemo(() => (given ? ({ ok: true, config: given } as const) : readConfig()), [given]);
  return (
    <ErrorBoundary>
      <I18nProvider>
        {result.ok ? (
          <AuthProvider config={result.config} fetchImpl={fetchImpl} navigate={navigate}>
            <BrowserRouter>
              <Screens />
            </BrowserRouter>
          </AuthProvider>
        ) : <ConfigProblem problems={result.problems} />}
      </I18nProvider>
    </ErrorBoundary>
  );
}
