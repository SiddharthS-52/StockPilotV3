/** Deployment settings, read from VITE_* variables at build time. They are public by nature (they ship inside the page). */
export interface AppConfig {
  apiBaseUrl: string;
  issuer: string;
  clientId: string;
  audience: string;
  scope: string;
}

export type ConfigResult = { ok: true; config: AppConfig } | { ok: false; problems: string[] };

type Env = Record<string, string | boolean | undefined>;

const DEV_DEFAULTS = {
  VITE_API_BASE_URL: "http://localhost:8000",
  VITE_AUTH_ISSUER: "http://localhost:8081/",
  VITE_AUTH_CLIENT_ID: "stockpilot-web",
  VITE_AUTH_AUDIENCE: "stockpilot-api",
} as const;

const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** https everywhere except the developer's own computer: tokens must never cross an unencrypted network. */
export function isSecureEnough(url: string): boolean {
  try {
    const u = new URL(url);
    return u.protocol === "https:" || (u.protocol === "http:" && LOCAL_HOSTS.has(u.hostname));
  } catch {
    return false;
  }
}

export function readConfig(env: Env = import.meta.env as Env): ConfigResult {
  const dev = env.DEV === true;
  const get = (name: keyof typeof DEV_DEFAULTS): string => {
    const value = env[name];
    return (typeof value === "string" && value.trim() ? value.trim() : dev ? DEV_DEFAULTS[name] : "");
  };
  const problems: string[] = [];
  for (const name of Object.keys(DEV_DEFAULTS) as (keyof typeof DEV_DEFAULTS)[]) {
    if (!get(name)) problems.push(`${name} is not set`);
  }
  for (const name of ["VITE_API_BASE_URL", "VITE_AUTH_ISSUER"] as const) {
    const value = get(name);
    if (value && !isSecureEnough(value)) problems.push(`${name} must be an https address (http is allowed only for localhost)`);
  }
  if (problems.length) return { ok: false, problems };
  const scope = typeof env.VITE_AUTH_SCOPE === "string" && env.VITE_AUTH_SCOPE.trim() ? env.VITE_AUTH_SCOPE.trim() : "openid email profile offline_access";
  return {
    ok: true,
    config: {
      apiBaseUrl: get("VITE_API_BASE_URL").replace(/\/+$/, ""),
      issuer: get("VITE_AUTH_ISSUER"),                       // exactly as the provider spells it (with or without a trailing slash): it is compared, not built
      clientId: get("VITE_AUTH_CLIENT_ID"),
      audience: get("VITE_AUTH_AUDIENCE"),
      scope,
    },
  };
}
