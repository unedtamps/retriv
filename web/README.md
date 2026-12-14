# Retriv web dashboard

The browser client for Retriv: a Vite + React 19 + TypeScript single-page app,
styled with Tailwind v4 over one token layer. It signs users in, runs the agent
chat, browses workspace documents with inline previews, uploads files, and
exposes the admin panels. It talks to the API in `app/` under `/v1`.

## Routes and surfaces

The app has two browser routes, sharing one login session:

- `/dashboard` (the default) hosts every signed-in view;
- `/upload-context` is the direct upload page with a workspace picker.

Inside `/dashboard` the views are:

- **Chat** - the default view after login for anyone with a workspace
  membership. The agent answers across all your workspaces, streams its reply,
  shows the tool trail, renders KPI/chart/table visuals, and turns citations into
  links that open the cited page or excerpt.
- **Overview / Documents / Members** - per workspace: summary and recent
  activity; the document catalogue with filtering, version tracking and inline
  PDF, DOCX, XLSX and JSON previews; and membership management.
- **Upload** - the contextual upload drawer (from the overview or documents
  view) and the `/upload-context` page.
- **API keys** - create and revoke the `rk_...` keys that MCP clients use.
- **Help** - roles, document states and interface codes.
- **Admin only** - **Users**, **Agent model** (the chat model plus the optional
  retrieval reranker), and, for an admin with no workspace memberships, an
  **All workspaces** admin mode.

## Requirements

- Node.js `^20.19.0` or `>=22.12.0`
- The Retriv API running on `http://127.0.0.1:9000`

## Local development

The Vite dev server proxies `/v1` to the local API, so no frontend environment
variable is needed (`VITE_API_BASE_URL` stays empty):

```bash
npm ci
npm run dev
```

Open `http://127.0.0.1:9500/dashboard`. The API must allow that origin, e.g.:

```dotenv
APP_CORS_ALLOWED_ORIGINS='["http://127.0.0.1:9500","http://localhost:9500"]'
```

`make web` starts only the dev server; `make run` starts the API, worker and web
together.

## Production build

Set `VITE_API_BASE_URL` at build time when the API is not served from the same
origin:

```bash
VITE_API_BASE_URL=https://api.example.com npm run build
```

The URL must not end in `/v1`; requests append `/v1/...` themselves. Add the
dashboard's exact HTTPS origin to the backend CORS allowlist, and rewrite
`/dashboard` and `/upload-context` to `/index.html` on the static host so direct
visits boot the client.

## Commands

```bash
npm run dev        # Vite dev server on :9500
npm run test       # vitest run
npm run test:watch # vitest in watch mode
npm run lint       # oxlint
npm run build      # tsc -b && vite build
npm run check      # lint + test + build
npm run preview    # serve the production build
```

## Structure

| Path | What it holds |
|---|---|
| `src/main.tsx` | Entry point: fonts, `index.css`, mounts `App` |
| `src/App.tsx` | Session/setup bootstrap, route and theme wiring, mounts `Dashboard` |
| `src/api.ts` | Typed API client, token storage, renewal and session-loss handling |
| `src/session.ts` | Session helpers around stored tokens |
| `src/types.ts` | Shared API and UI types |
| `src/components/` | Screens, panels and dialogs (shell, chat, workspaces, admin, document previews, `visuals/` chart/table renderers) |
| `src/components/ui/` | Primitives: `Avatar`, `Brand`, `DataTable`, `Feedback`, `Panel`, `RefreshButton`, `RoleTiles`, `SearchField`, `UserSearchRoster` |
| `src/hooks/` | `useAgentConversation`, `useApiResource`, `useIsDesktop`, `useProcessingRuns`, `useTheme`, `useWorkspaceDocuments` |
| `src/lib/` | `chatHistoryStore`, `dashboardLocation`, `documentCache`, `docxPreview`, `pdf`, `sheetPreview`, `visualExport`, `visuals` |
| `src/styles/` | Surface stylesheets (`tokens.css`, `layout.css`, `documents.css`, `chat.css`, `admin.css`) imported by `src/index.css` |
| `src/test/` | Vitest setup and fixtures |
| `public/pdfjs/` | Bundled PDF.js worker and decoders |

## Design system

The interface is described once in `src/index.css` (split by surface under `src/styles/`) and everything else is
Tailwind utilities over those tokens.

- **Tokens** (`@theme`): surfaces (`paper`, `surface`, `sunken`), lines (`line`,
  `line-strong`, `rail`), inks (`ink`, `ink-muted`, `ink-faint`), a blue accent
  (`accent`, `accent-soft`, `accent-ink`), functional accents (`blue`, `teal`,
  `amber`, `coral`, `violet`) with soft variants, semantic status colours
  (`success`, `danger`, `warn`), and a separate `chat-*` set for the conversation
  surface. The type scale is two steps: `text-eyebrow` for small mono labels and
  `text-meta` for counts and timestamps.
- **Light and dark** are the same system re-grounded: the dark theme overrides
  the token values under `:root[data-theme="dark"]`. `useTheme` persists the
  preference (`light`, `dark`, `system`).
- **Rules**: a colour in a component comes from a token; avatars are initials
  with a deterministic accent, never uploaded images; status is always a label as
  well as a colour.

The navigation is one element: a collapsible rail from `lg` up and an off-canvas
drawer below it, decided by `useIsDesktop` rather than CSS.

## Session and access model

- The API is authoritative for every permission check; hiding a control is not
  an authorization boundary.
- Platform admins manage users and workspaces but get no document access without
  a workspace membership. Owners manage members; editors upload, download and
  delete; viewers read only; unassigned users see catalogue metadata only.
- Access and refresh tokens live in `localStorage` and are sent only in the
  `Authorization` header, so a session survives a tab close. That makes them
  readable by any script on the origin, which is why the production build ships a
  Content-Security-Policy (`script-src 'self' 'wasm-unsafe-eval'`, no eval;
  WebAssembly is permitted for the PDF.js decoders) and every script is an
  external file.
- `api.ts` renews ahead of expiry, retries once through the refresh token, and
  uses a Web Lock so two tabs cannot rotate the same token at once. When renewal
  fails the app returns to sign-in.
- The chat archive is bound to the signed-in user id, so another account on the
  same browser starts with a clean transcript.
