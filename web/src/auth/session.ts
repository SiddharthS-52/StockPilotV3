/** Holds the person's tokens for this tab. The access token lives in memory only (gone on reload, never written anywhere);
 *  the refresh token lives in sessionStorage (this tab only, gone when the tab closes) so a reload does not sign the person out. */
import type { AppConfig } from "../config";
import { AuthFlowError, refreshTokens, type TokenSet } from "./oidc";

const REFRESH_KEY = "sp.refresh";
const EARLY_MS = 30_000;        // refresh a little before expiry so a request never leaves with a token about to die

export class Session {
  private tokens: TokenSet | null = null;
  private inflight: Promise<string> | null = null;

  constructor(private readonly config: AppConfig, private readonly fetchImpl: typeof fetch = fetch, private readonly storage: Storage = sessionStorage,
              private readonly now: () => number = Date.now) {}

  hasRefreshToken(): boolean {
    return this.storage.getItem(REFRESH_KEY) !== null;
  }

  adopt(tokens: TokenSet): void {
    this.tokens = tokens;
    if (tokens.refreshToken) this.storage.setItem(REFRESH_KEY, tokens.refreshToken);
  }

  clear(): void {
    this.tokens = null;
    this.inflight = null;
    this.storage.removeItem(REFRESH_KEY);
  }

  /** A usable access token, refreshing first if needed (`force` refreshes even if this one looks valid, e.g. after the API said 401).
   *  Concurrent callers share one refresh: the provider rotates refresh tokens, so two at once would break each other. */
  async accessToken(force = false): Promise<string> {
    if (!force && this.tokens && this.tokens.expiresAt - this.now() > EARLY_MS) return this.tokens.accessToken;
    if (this.inflight) return this.inflight;
    const refreshToken = this.storage.getItem(REFRESH_KEY);
    if (!refreshToken) {
      this.tokens = null;
      throw new AuthFlowError("session_expired", "no refresh token");
    }
    this.inflight = refreshTokens(this.config, refreshToken, this.fetchImpl)
      .then((fresh) => {
        this.adopt(fresh);
        return fresh.accessToken;
      })
      .catch((error) => {
        if (error instanceof AuthFlowError && error.code === "session_expired") this.clear();
        throw error;
      })
      .finally(() => {
        this.inflight = null;
      });
    return this.inflight;
  }
}
