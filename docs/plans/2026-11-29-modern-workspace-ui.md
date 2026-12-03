# Modern Workspace UI Remake Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remake Harbor Ledger’s frontend as a light Technical Broadsheet workspace, add accessible action toasts, and make dev/preview URLs deterministic without changing backend/API behavior.

**Architecture:** Keep the existing `App`, `Settings`/`Approvals`, and `TideAtlas` owners of their API and product behavior. Add one small app-level toast context/surface and feed it action outcomes; restyle existing surfaces in their current files. Configure Vite dev/preview ports strictly while retaining the current API proxy.

**Tech Stack:** React 19, MUI 7 (already installed), Cytoscape 3.34, Vite 8, Vitest/Testing Library.

---

## File map

- `web/src/ToastProvider.tsx` — shared toast type/context, single notification surface, timed dismissal and close action.
- `web/src/main.tsx` — root provider wiring, app shell/navigation, approval/settings/history compositions and their existing action owners.
- `web/src/TideAtlas.tsx` — graph canvas chrome, controls, inspector/activity presentation, graph-owned action feedback.
- `web/src/appTheme.ts` and `web/src/styles.css` — light Technical Broadsheet tokens, MUI theme, shared responsive components and state styling.
- `web/vite.config.ts` — explicit loopback dev/preview hosts/ports with `strictPort`, retaining `/api` and `/health` proxies.
- `README.md` — document local dev/preview ports and the existing API/auth requirement.
- `web/src/__tests__/ToastProvider.test.tsx`, `settings-writes.test.tsx`, `token-auth.test.tsx`, `TideAtlas.test.tsx`, `graph.test.tsx` — toast semantics, existing action safety, graph behavior, and screen content.

### Task 1: Make local frontend serving predictable

**Files:** `web/vite.config.ts`, `README.md`.

- [ ] Configure dev server at `127.0.0.1:5173` and Vite preview at `127.0.0.1:4173`, both with `strictPort: true`; retain the existing `NEURAL_MEMORY_API_URL` default and `/api`/`/health` proxy entries unchanged.

```ts
server: {
  host: '127.0.0.1', port: 5173, strictPort: true,
  proxy: { '/api': { target: apiTarget, changeOrigin: true }, '/health': { target: apiTarget, changeOrigin: true } },
},
preview: {
  host: '127.0.0.1', port: 4173, strictPort: true,
  proxy: { '/api': { target: apiTarget, changeOrigin: true }, '/health': { target: apiTarget, changeOrigin: true } },
},
```

- [ ] Document the exact `cd web && npm run dev` and `cd web && npm run build && npm run preview` commands, the two URLs, and that real app data/auth require the existing backend. Do not create a fixture/mock or auth bypass.
- [ ] Run the dev server and preview in separate bounded checks; confirm each serves the app at the configured URL. Occupy the configured port once and confirm Vite exits with a port-in-use error instead of selecting a new URL.
- [ ] Confirm `/api` proxy behavior still reaches `NEURAL_MEMORY_API_URL` (a 401 from an unauthenticated endpoint is acceptable evidence that proxying reaches the API; do not change auth).

### Task 2: Add the shared toast surface

**Files:** Create `web/src/ToastProvider.tsx` and `web/src/__tests__/ToastProvider.test.tsx`.

- [ ] Write failing tests for success/error announcements, close/dismiss, replacement/queue behavior, and absence of secret-bearing message values.
- [ ] Implement `ToastProvider` with a small context API (`notify({ message, severity })`), one MUI `Snackbar`/`Alert`, explicit close button, polite status/assertive error semantics, and reduced-motion-safe appearance. Use existing MUI only.

```ts
export type ToastNotice = { message: string; severity: 'success' | 'error' }
export type ToastContextValue = { notify: (notice: ToastNotice) => void }
export const useToast = (): ToastContextValue => useContext(ToastContext)
```

- [ ] Use bounded display (one toast visible at a time; enqueue subsequent messages) and clear timers on replacement/unmount. Keep copy short and never accept API payloads/secrets as toast bodies.
- [ ] Run `cd web && npm test -- --run src/__tests__/ToastProvider.test.tsx` and `git diff --check`.

### Task 3: Rebuild theme and app shell

**Files:** `web/src/main.tsx`, `web/src/appTheme.ts`, `web/src/styles.css`, `web/src/__tests__/token-auth.test.tsx`.

- [ ] Rework the theme and shell into the approved light Technical Broadsheet direction: warm canvas, ink hierarchy, disciplined grid/rules, restrained teal/amber semantic accents, compact workspace navigation, clear page headers, and no card-on-card decoration.
- [ ] Keep the palette/type decisions in `appTheme.ts` and shared layout/state rules in `styles.css`; use existing IBM Plex Sans/Mono and Newsreader font assets, not a new dependency.
- [ ] Change only shell presentation: preserve the four screen routes, public-graph-only single-screen mode, page heading semantics, connection/pending states, keyboard focus, and every existing request/handler.
- [ ] Run `cd web && npm test -- --run src/__tests__/token-auth.test.tsx` and check `git diff --check`.

### Task 4: Recompose utility screens and preserve action states

**Files:** `web/src/main.tsx`, `web/src/styles.css`, `web/src/__tests__/settings-writes.test.tsx`, `web/src/__tests__/token-auth.test.tsx`.

- [ ] Recompose Approvals around a readable queue and proposal detail/diff hierarchy; keep pending status, per-row actions, bulk progress/result, confirmation/safety checks, and stale/error/loading/empty states.
- [ ] Recompose Settings into scannable token, memory/trust, and folder sections; keep masking/reveal/copy, immutable principal, revoke and clear confirmations, validation, authorization, and independent errors/retries.
- [ ] Recompose Activity History as a semantic, date-grouped allowlisted timeline; preserve its current back path and do not add new filters/data.
- [ ] Run `cd web && npm test -- --run src/__tests__/settings-writes.test.tsx src/__tests__/token-auth.test.tsx`.

### Task 5: Integrate action toasts

**Files:** `web/src/main.tsx`, `web/src/TideAtlas.tsx`, `web/src/__tests__/settings-writes.test.tsx`, `web/src/__tests__/token-auth.test.tsx`, `web/src/__tests__/TideAtlas.test.tsx`.

- [ ] Wrap App content in the toast provider so normal `<App />` tests and browser usage share one notification surface; use the `useToast()` hook in existing action owners.
- [ ] Emit success/error toasts for token create/update/revoke, proposal approve/reject/bulk, folder proposals, memory clear, chart save/reset/rescan, and pin changes. Example: `notify({ message: 'Proposal approved', severity: 'success' })`; never interpolate token values or raw API payloads.
- [ ] Keep validation, loading, connection, and retryable fetch errors inline. For a mutation failure use one toast instead of duplicating the same error inline and in the toast; retain busy state and any confirmation until the existing operation resolves.
- [ ] Test success and failure announcements and verify token secrets, dialog confirmations, pending flags, and retry controls remain correct. Run the toast and utility focused test commands.

### Task 6: Rebuild the graph workspace surface

**Files:** `web/src/TideAtlas.tsx`, `web/src/styles.css`, `web/src/__tests__/TideAtlas.test.tsx`, `web/src/__tests__/graph.test.tsx`.

- [ ] Restyle/recompose graph page header, canvas frame, toolbar, legend, activity context, empty/loading/error states, and selected-node inspector to match the new light workspace without changing Cytoscape data, layout, selection, pan/zoom, drag/save/reset, fullscreen, rescan, or route/event ownership.
- [ ] Keep chart controls reachable and labels legible on mobile; wrap paths and retain visible focus.
- [ ] Connect rescan/save/reset/pin action outcomes to the shared toast surface; keep failures that need retry or explanation inline as specified.
- [ ] Preserve reduced-motion/static route cues and existing graph cleanup. Do not add ambient idle motion or fabricated demo events in this visual task.
- [ ] Add focused toast and screen-state assertions; run `cd web && npm test -- --run src/__tests__/TideAtlas.test.tsx src/__tests__/graph.test.tsx`.

### Task 7: Full verification and review preview

- [ ] Run `cd web && npm test -- --run`, `npm run build`, and `npm audit --audit-level=low`.
- [ ] Verify dev and preview URLs, strict-port failure, and retained API proxy with the actual merged backend configuration; report any unavailable service honestly.
- [ ] Inspect the finished app at desktop and mobile widths if browser tooling is available; check overflow, focus, toast announcement/dismissal, graph controls, dialogs, and action outcomes. Never claim browser verification from unit tests.
- [ ] Finish with a clean `git diff --check`, inspect the final diff for unintended API/backend changes, and present the preview URL plus remaining limitations for the user’s review.
