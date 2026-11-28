# Harbor Modern Workspace UI Remake

## Goal

Remake the Harbor Ledger web interface so it feels like a cohesive, modern product rather than a lightly restyled legacy app. Redesign the shell, Memory Chart, Approvals, Settings, and Activity History, add real transient toast feedback for actions, and make the frontend preview URL predictable.

## Visual direction: Technical Broadsheet

Use a light, precise workspace inspired by the Technical Broadsheet direction: warm off-white canvas, dark ink typography, disciplined columns, crisp rules, and a restrained teal/amber signal palette. Use the existing IBM Plex Sans/Mono and Newsreader font assets; avoid generic Inter-style SaaS defaults, heavy card stacks, glowing gradients, or ornamental animation. The graph remains the principal visual surface, not a decorative background.

This is a full visual/compositional remake, not a change to product semantics. Keep established user tasks recognizable while rebuilding hierarchy, spacing, navigation, screen composition, and interactive states.

## Scope and screen design

- **App shell:** Replace the current sidebar/page framing with a coherent workspace shell, strong page titles, compact global status, useful active navigation, and responsive navigation that remains fully labeled and keyboard operable.
- **Memory Chart:** Recompose the graph surface as a focused canvas with a clear toolbar and legible selection/activity context. Keep Cytoscape data, authorization, layout, node positions, selection, pan/zoom, saved positions, fullscreen, rescan, and event routing unchanged. Keep inspector and graph controls reachable at small widths.
- **Approvals:** Make the pending queue scannable by path, operation, status, and age; preserve diff review, approve/reject, bulk progress, safeguards, and stale/live-update feedback.
- **Settings:** Recompose token management, trust/memory state, and folder proposals into clear sections. Preserve secret masking/reveal/copy, principal binding, confirmations, validation, and independent loading/error/retry states.
- **Activity History:** Recompose the existing allowlisted, date-grouped audit feed with a meaningful heading and return path. Do not add data fields or a new filter.

## Action feedback

Add one app-owned MUI `Snackbar`/`Alert` notification surface using the already-installed MUI dependency. Action owners report concise success or failure outcomes through a callback; the shell owns dismissal/timing and avoids duplicate toasts.

Use transient toasts for completed user actions (including token create/update/revoke, proposal approve/reject/bulk result, folder proposal, memory-state clear, chart save/reset/rescan, and pin changes where those actions expose a result). Do not put token secrets, raw API payloads, or private actor details in toast text. Preserve confirmation dialogs and busy/disabled action states. Keep form validation, loading, connection state, and retryable fetch errors inline; they must not disappear before a user can recover.

Toast notifications must be keyboard/screen-reader announced, dismissible, non-blocking, and readable with reduced motion. They supplement rather than replace durable action-specific progress.

## Frontend serving and preview

- Keep the Vite `/api` and `/health` proxies pointed at the existing API target (`NEURAL_MEMORY_API_URL`, default `http://127.0.0.1:8765`). No backend, API, or auth changes.
- Give Vite development and preview servers documented fixed ports with strict-port behavior so a launch never silently moves the review URL to another port. If a port is occupied, fail with a clear message rather than printing a different URL.
- Keep preview tied to real API/auth behavior. Do not add fabricated demo data or bypass auth/privacy boundaries for a screenshot mode.

## Preserved behavior and exclusions

- Preserve all existing features, API/data meaning, auth/session expiry, CSRF behavior, privacy filtering, authorization, confirmation flows, graph event mapping, reduced-motion semantics, and recovery paths.
- Preserve shell loading/retry/status; chart loading/empty/error/stale/rescan; approvals loading/empty/error/retry/bulk/in-flight; settings/history independent loading/empty/error/retry; and token, folder, and memory-state safeguards.
- No new dependencies, backend/API work, new data views, or fabricated events.

## Accessibility and responsive behavior

- Use semantic landmarks and heading order, visible focus, keyboard-operable navigation/actions/dialogs, adequate contrast and touch targets.
- At narrow/mobile widths, avoid horizontal page overflow; wrap long paths/diffs, keep controls reachable, and preserve clear status/selection labels.
- Respect `prefers-reduced-motion`; do not add ambient or decorative motion as part of this visual pass.

## Verification

- Focused tests for toast success/error/dismissal/accessibility and retained action/confirmation behavior.
- Existing frontend auth, graph, approvals/settings/history suites; full `cd web && npm test -- --run` and `npm run build`.
- Verify Vite dev and preview use the stable documented ports, API proxy still targets the configured backend, and occupied-port behavior is explicit.
- Inspect desktop and mobile browser rendering where browser tooling is available; do not claim visual validation from DOM tests alone.
