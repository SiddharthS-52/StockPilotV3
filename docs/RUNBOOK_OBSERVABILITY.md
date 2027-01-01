# Runbook: logs, errors and tracing a failure

Status: built and tested (plan step 2.10). The log destination and the error tracker are connected when staging exists (2.9).

## What you get

* **Every response carries `X-Request-Id`.** A caller may send its own (8 to 64 letters, digits, `.`, `_`, `-`); anything else is
  replaced. Quote it in a bug report.
* **Every log line is one JSON object** on stdout (Vercel and every log collector read that). It carries the request id, tenant id,
  user id (an id, never an email), store id and role as soon as the request has authenticated, and for background work the job id,
  kind, tenant and the id of the request that queued it (`origin_request_id`).
* **Each request writes one access line:** method, route (the template, `/jobs/{job_id}`, never the raw path), status, duration,
  and for a sign-in failure the reason. Nothing from the query string, body or headers. `/health` and `/ready` only at DEBUG.
* **Unexpected failures** answer `500 {"detail": "internal error", "request_id": "..."}` (no stack, no details to the caller), are
  logged at ERROR with the stack, and are reported to the error tracker with tags `tenant_id`, `request_id`, `store_id`, `job_id`.
* **Background jobs** log queued, done, retry (WARNING), lease lost, and dead-lettered (ERROR, reported to the tracker).
* **Secrets and personal data are removed** from messages, fields and stacks: bearer tokens, JWTs, passwords in connection strings
  or `password=`, AWS-style keys, email addresses, and every configured secret (database URLs, the cron secret, storage keys, the
  tracker address) by value.

## Tracing a failure

1. Start from whatever you have:
   * **a request id** (from the user, or the `X-Request-Id` of a failed response): search the logs for `"request_id": "<id>"`;
     in the application, `GET /audit-events?request_id=<id>` lists what that request changed;
   * **a tenant**: search `"tenant_id": "<uuid>"`; add `"level": "ERROR"`;
   * **a failed job**: `GET /jobs?status=dead`, then `GET /jobs/{id}` (its `request_id` is the request that queued it); the log lines
     carry `job_id` and `origin_request_id`;
   * **an error tracker alert**: the tags give tenant and request directly.
2. The access line says what was asked and how it ended; the ERROR line next to it (same `request_id`) has the type, message and stack.
3. `GET /audit-events?request_id=...` shows the business effect (or that there was none, because the transaction rolled back).

## Configuration (infra/staging/env.manifest.json)

| Variable | Meaning |
|---|---|
| `LOG_LEVEL` | DEBUG, INFO (default), WARNING, ERROR |
| `SENTRY_DSN` | optional. Sentry or a compatible tracker (GlitchTip, self-hosted). No SDK: reports are sent over plain HTTP with a 2 s timeout, at most 30 a minute per process, and can never break the request |
| `VERCEL_GIT_COMMIT_SHA` | set by Vercel; attached to reports as the release |

Without a DSN the structured log is the record; nothing is lost, only not pushed.

## Limits (be honest about them)

* Reports are sent from the failing request; a very slow or unreachable tracker costs up to its 2 s timeout on a 500 (rare by design).
* Not yet: metrics and dashboards, alert rules, log retention settings, sampling. These belong to the provider you choose.
* The envelope format is the documented Sentry one; it is tested against a fake tracker, not yet a real one (check it on staging).
* Libraries that log full URLs (`uvicorn.access`, `httpx`, `httpcore`) are held to WARNING so query strings never reach the log.
