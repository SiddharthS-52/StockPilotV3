# StockPilot dashboard (`web/`)

React + TypeScript single-page app, built with Vite. It talks only to the StockPilot API (`backend/`) and signs people in through any
OpenID Connect provider (authorization code flow with PKCE). Design decisions: `docs/adr/0008-web-dashboard.md`.

## Run it on your computer

You need Node 22.12 or newer and a PostgreSQL server you may create databases in.

```powershell
# 1. the database, demo data, sign-in server and API (Python 3.12+, from the backend folder)
cd backend
python -m pip install -r requirements-dev.txt
$env:DEV_DB_ADMIN_URL = "postgresql://postgres:postgres@localhost:5432/postgres"
python scripts/dev_stack.py

# 2. the dashboard (another terminal)
cd web
npm ci
npm run dev          # http://localhost:5173
```

Sign in as one of the demo people (the development sign-in server lists them): an owner, a manager and a staff member of *Maple Corner Market*
(one store, with a month of analysed history), Dana (manager there and owner of *Harbour Foods*, two empty stores: shows organisation and store
choice and the empty states), and Nia (belongs to nothing: shows the "no organisation yet" page).

## Commands

| Command | What it does |
|---|---|
| `npm run dev` | development server on port 5173 (fixed: the API's CORS setting names this address) |
| `npm test` | unit and screen tests (Vitest, jsdom) |
| `npm run typecheck` | TypeScript, strict |
| `npm run build` | type-check, then a production build in `dist/` (with the content-security policy written into `index.html`) |

## Settings (all public: they ship inside the page)

See `.env.example`. In development every value has a default that matches `dev_stack.py`; a production build refuses to start without them
and says which are missing. The API must list this app's address in its `CORS_ALLOWED_ORIGINS`.

## Layout

```
src/config.ts        settings
src/auth/            OIDC + PKCE sign-in, token session (access token in memory, refresh token in this tab's sessionStorage)
src/api/             the one API client (token, organisation/store headers, request ids, retry after 401), data hook
src/state/           where the person works (organisation, store), roles
src/i18n/            message catalogue (English) and number/date/money formatters
src/ui/, src/pages/  shell, navigation, screens
src/routes.ts        the navigation list: add a screen here and in App.tsx
```
