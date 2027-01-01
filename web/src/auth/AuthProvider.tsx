import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createApi, type Api } from "../api/client";
import type { AppConfig } from "../config";
import { AuthFlowError, buildAuthorizeUrl, completeSignIn, safeReturnTo, signOutUrl } from "./oidc";
import { Session } from "./session";

export type AuthStatus = "starting" | "signedOut" | "signedIn";
export type SignedOutNotice = "session_ended" | null;

export interface Auth {
  status: AuthStatus;
  notice: SignedOutNotice;
  api: Api;
  /** Sends the browser to the provider. `returnTo` is where to come back to inside this app. */
  signIn: (returnTo?: string) => Promise<void>;
  /** Finishes sign-in on the callback page; resolves to the path to show next. Throws AuthFlowError. */
  finishSignIn: (search: string) => Promise<string>;
  signOut: () => Promise<void>;
}

const Context = createContext<Auth | null>(null);

const defaultNavigate = (url: string) => window.location.assign(url);

export function AuthProvider({ config, children, fetchImpl, navigate = defaultNavigate }:
  { config: AppConfig; children: ReactNode; fetchImpl?: typeof fetch | undefined; navigate?: ((url: string) => void) | undefined }) {
  const session = useMemo(() => new Session(config, fetchImpl), [config, fetchImpl]);
  const [status, setStatus] = useState<AuthStatus>("starting");
  const [notice, setNotice] = useState<SignedOutNotice>(null);
  const callbackRuns = useRef(new Map<string, Promise<string>>());

  const endSession = useCallback(() => {
    session.clear();
    setNotice("session_ended");
    setStatus("signedOut");
  }, [session]);

  const api = useMemo(() => createApi({ baseUrl: config.apiBaseUrl, token: (force) => session.accessToken(force), onSessionEnded: endSession, fetchImpl }),
    [config.apiBaseUrl, session, endSession, fetchImpl]);

  useEffect(() => {
    if (window.location.pathname === "/auth/callback") return;       // the callback page finishes sign-in itself
    let cancelled = false;
    if (!session.hasRefreshToken()) {
      setStatus("signedOut");
      return;
    }
    session.accessToken(true).then(
      () => !cancelled && setStatus("signedIn"),
      (error: unknown) => {
        if (cancelled) return;
        if (error instanceof AuthFlowError && error.code === "session_expired") session.clear();
        setStatus("signedOut");
      });
    return () => {
      cancelled = true;
    };
  }, [session]);

  const signIn = useCallback(async (returnTo = "/") => {
    navigate(await buildAuthorizeUrl(config, safeReturnTo(returnTo), fetchImpl));
  }, [config, fetchImpl, navigate]);

  const finishSignIn = useCallback((search: string) => {
    const runs = callbackRuns.current;                                // React may run an effect twice in development: a code can be used only once
    const existing = runs.get(search);
    if (existing) return existing;
    const run = completeSignIn(config, search, fetchImpl).then(({ tokens, returnTo }) => {
      session.adopt(tokens);
      setNotice(null);
      setStatus("signedIn");
      return returnTo;
    });
    runs.set(search, run);
    return run;
  }, [config, fetchImpl, session]);

  const signOut = useCallback(async () => {
    session.clear();                                    // first: whatever the provider does next, this tab holds no tokens
    setNotice(null);
    setStatus("signedOut");
    const target = await signOutUrl(config, fetchImpl);
    if (target) navigate(target);
  }, [config, fetchImpl, navigate, session]);

  const value = useMemo<Auth>(() => ({ status, notice, api, signIn, finishSignIn, signOut }), [status, notice, api, signIn, finishSignIn, signOut]);
  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function useAuth(): Auth {
  const auth = useContext(Context);
  if (!auth) throw new Error("useAuth must be used inside <AuthProvider>");
  return auth;
}
