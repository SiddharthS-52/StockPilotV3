/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv, type Plugin } from "vite";

/** Production pages carry a content-security policy: scripts and styles only from this site, network calls only to our own API and the
 *  sign-in provider. It is written into index.html at build time from the same settings the app reads, so the two cannot drift apart. */
export function contentSecurityPolicy(apiBaseUrl: string, issuer: string): string {
  const origin = (value: string) => { try { return new URL(value).origin; } catch { return ""; } };
  const connect = ["'self'", origin(apiBaseUrl), origin(issuer)].filter(Boolean);
  return [
    "default-src 'self'", "script-src 'self'", "style-src 'self'", "img-src 'self' data:", `connect-src ${[...new Set(connect)].join(" ")}`,
    "base-uri 'none'", "object-src 'none'", `form-action 'self' ${origin(issuer)}`.trim(),
  ].join("; ");
}

function cspPlugin(env: Record<string, string>): Plugin {
  return {
    name: "stockpilot-csp",
    apply: "build",
    transformIndexHtml(html) {
      const policy = contentSecurityPolicy(env.VITE_API_BASE_URL ?? "", env.VITE_AUTH_ISSUER ?? "");
      return html.replace("<head>", `<head>\n    <meta http-equiv="Content-Security-Policy" content="${policy}" />`);
    },
  };
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "VITE_");
  return {
    plugins: [react(), cspPlugin(env)],
    // The API allows exactly this origin (CORS_ALLOWED_ORIGINS), so the port is fixed rather than "the next free one".
    server: { port: 5173, strictPort: true },
    preview: { port: 5173, strictPort: true },
    build: {
      target: "es2022",
      sourcemap: false,
      rolldownOptions: { onwarn(warning, warn) { if (warning.code !== "MODULE_LEVEL_DIRECTIVE") warn(warning); } },
    },
    test: {
      environment: "jsdom",
      setupFiles: ["./src/test/setup.ts"],
      include: ["src/**/*.test.{ts,tsx}"],
      restoreMocks: true,
    },
  };
});
