# Harbor Workspace Navigation and Chart Focus Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make Harbor Ledger navigation direct, reduce redundant status copy, keep rescans in-place, focus the chart on the graph, limit recent activity to five expandable items, and simplify all other pages.

**Architecture:** Keep the existing React `Screen` state and API boundaries. Expose the current history screen in primary navigation; make the chart view reconciler preserve the mounted Cytoscape core and existing positions; cap only the graph's recent-activity presentation while leaving full audit history untouched. Keep presentation in existing CSS and screen components.

**Tech Stack:** React 19, MUI 7, Cytoscape 3.34, Vitest, Testing Library.

---

## File map

- `web/src/main.tsx` — app navigation, shell status, approvals/settings/history composition and current action states.
- `web/src/TideAtlas.tsx` — chart layout/data reconciliation, in-place rescan flow, graph-first canvas composition and recent activity disclosure.
- `web/src/styles.css` — dark workspace spacing/hierarchy, responsive navigation, compact chart chrome, utility-screen rules.
- `web/src/__tests__/TideAtlas.test.tsx` — scan reconciliation, graph focus/activity disclosure, privacy and graph-preservation assertions.
- `web/src/__tests__/settings-writes.test.tsx` — four-destination navigation and utility screen states.
- `web/src/__tests__/token-auth.test.tsx` — shell navigation/connection and session return behavior if affected.

## Task 1: Make all destinations direct and reduce duplicate status chrome

**Files:** `web/src/main.tsx`, `web/src/styles.css`, `web/src/__tests__/settings-writes.test.tsx`, `web/src/__tests__/token-auth.test.tsx`.

- [ ] Add `activity-history` as a visible first-level nav item; make its selected state exact, not aliased to Settings. Keep the existing `Settings` history/back handlers and login return key behavior.
- [ ] Add a failing assertion that the four primary destinations are independently visible and selecting Activity shows the history heading; verify selecting Settings returns to Settings.
- [ ] Replace duplicated header/sidebar connection prose with one concise accessible shell signal. Remove repeated non-actionable labels while retaining visible loading/errors/retries and pending approval count.
- [ ] Simplify Approvals, Settings, and Activity History presentation without removing their current actions, safety checks, loading/empty/error/retry states, or history allowlist.
- [ ] Run `cd web && npm test -- --run src/__tests__/settings-writes.test.tsx src/__tests__/token-auth.test.tsx`.

## Task 2: Make the graph the primary chart content and limit recent activity

**Files:** `web/src/TideAtlas.tsx`, `web/src/styles.css`, `web/src/__tests__/TideAtlas.test.tsx`.

- [ ] Write failing tests with more than five memory-access events. Assert the collapsed disclosure shows the filtered total, expanding shows exactly the five newest in descending order, and no query/content/scope ID leaks.
- [ ] Replace the long masthead paragraph and redundant compass/zoom/bearing text with a short chart heading and minimal action toolbar; ensure the graph occupies the primary viewport area.
- [ ] Put recent activity in a collapsed disclosure titled with the actual filtered item count. Render only the newest five memory-access events and no arbitrary time-window timeline. Preserve the full history page.
- [ ] Keep the feature browser, graph control labels, legend/group context, node inspector, keyboard/pan/zoom, fullscreen and layout controls reachable; keep narrow-screen controls usable.
- [ ] Run `cd web && npm test -- --run src/__tests__/TideAtlas.test.tsx`.

## Task 3: Keep rescans in place and preserve the user's chart context

**Files:** `web/src/TideAtlas.tsx`, `web/src/__tests__/TideAtlas.test.tsx`.

- [ ] Add a failing test proving a completed rescan does not call `window.location` reload/assign and does not destroy/recreate the Cytoscape core.
- [ ] In `applyView`, keep positions for existing node IDs during a snapshot refresh; compute/apply positions only for newly added nodes. Remove nodes absent from the refreshed view and keep existing edge reconciliation.
- [ ] Rescan using the existing `/api/v1/scan` endpoint and wait for a changed `last_scan_completed_at` (bounded polling matching the existing graph handler) before requesting the updated view. Keep the chart rendered, selected node, page scroll, pan, and zoom intact while scanning. Refresh selected-cluster data by ID when it remains available; if removed, clear selection safely.
- [ ] Retain inline busy/error/retry feedback. Report completion through the existing toast and concise inline result; avoid a second full shell refresh or a duplicate graph load.
- [ ] Test that existing nodes retain positions, new nodes receive positions, removed nodes disappear, selection data stays current when valid, scan timeout is surfaced, and a retry can run.
- [ ] Run `cd web && npm test -- --run src/__tests__/TideAtlas.test.tsx`.

## Task 4: Reconcile, verify, and review

- [ ] Inspect the complete diff; confirm no backend/API, auth, CSRF, data privacy, or dependency changes.
- [ ] Run focused navigation/graph tests, then `cd web && npm test -- --run`, `npm run build`, and `git diff --check`.
- [ ] Inspect authenticated desktop/mobile rendering if browser access is available. If authentication blocks it, report that limitation explicitly.
- [ ] Update the relevant spec/plan checkboxes with completed scope and actual verification; commit the finished UI changes after reviews pass.
