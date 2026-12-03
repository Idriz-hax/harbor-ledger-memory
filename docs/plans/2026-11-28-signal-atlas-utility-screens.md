# Signal Atlas Utility Screens Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Redesign approvals, settings, and activity history while preserving every existing action, privacy boundary, confirmation, and recovery state.

**Architecture:** Keep the existing `Approvals` and `Settings` data/action owners in `main.tsx`; make view composition clearer without moving API or authorization logic. Use shared surface, typography, status, and responsive tokens from the shell plan.

**Tech Stack:** React 19, MUI 7, existing API functions, CSS, Vitest/Testing Library.

---

## File map

- `web/src/main.tsx:1348-1864` — approvals/settings/history JSX and existing state/actions.
- `web/src/styles.css:200-255` — utility screen grid and responsive styles; extend with Signal Atlas surface rules.
- `web/src/__tests__/settings-writes.test.tsx` — proposals, write safety, loading/error/empty and approval actions.
- `web/src/__tests__/token-auth.test.tsx` — tokens, activity privacy, dialogs and navigation.

### Task 1: Protect behavior and state coverage

**Files:** Tests above.

- [ ] Identify existing assertions for load/error/retry/empty, stale warnings, approve/reject/bulk progress, token masking/reveal/revoke, memory clear confirmation, folder proposal and activity history.
- [ ] Add only missing view-state assertions before markup changes. Use roles/names and stable labels; do not assert decorative CSS classes.

```tsx
expect(await screen.findByRole('heading', { name: /approvals/i })).toBeInTheDocument()
expect(screen.getByRole('button', { name: /approve/i })).toBeEnabled()
expect(screen.queryByText(secretValue)).not.toBeInTheDocument()
```

- [ ] Run `cd web && npm test -- --run src/__tests__/settings-writes.test.tsx src/__tests__/token-auth.test.tsx` and confirm baseline behavior passes.

### Task 2: Redesign approvals and proposal review

**Files:** `web/src/main.tsx`, `web/src/styles.css`.

- [ ] Recompose each proposal into a scannable row/card: path and proposal summary first, concise pending/status metadata second, review/approve/reject actions grouped consistently.
- [ ] Keep diff preview, bulk actions, in-flight disablement, per-action errors, stale/live-update warning, and completion announcements exactly wired to existing handlers.
- [ ] At <=560px, stack actions beneath the proposal and allow long paths/diffs to wrap; retain keyboard focus and visible action names.

### Task 3: Redesign settings and activity history

**Files:** Same owners; tests in both files.

- [ ] Group current settings into clear sections (access/tokens, memory state/trust, folder proposals) without adding new controls or changing payloads.
- [ ] Retain token secret masking and reveal/copy behavior, immutable principal bindings, revoke confirmation, memory-clear dialog, folder proposal validation, and independent loading/error/empty states.
- [ ] Present activity history in the existing date groups with its existing event filter and back-to-settings action; do not expose raw payload fields or actor identifiers.
- [ ] Verify at 390px and desktop, including keyboard-only dialog operation and no horizontal page overflow.

### Task 4: Verify

- [ ] Run the two focused suites, then `cd web && npm test -- --run` and `npm run build`.
- [ ] Manually inspect representative empty, error, pending, success, and confirmation states; report any state not reachable in tests rather than deleting the state.
