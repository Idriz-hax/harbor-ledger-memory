# Signal Atlas App Shell Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Redesign shared navigation and app shell for the approved Signal Atlas direction without changing routes, access rules, or data behavior.

**Architecture:** Keep `App` in `main.tsx` as owner of screen selection, mode, counts, and connectivity. Restyle the shell in place, using accessible MUI controls and a compact mobile nav; keep screen-specific data and graph code untouched.

**Tech Stack:** React 19, MUI 7, existing CSS variables, Vitest and Testing Library.

---

## File map

- `web/src/main.tsx` — shared `App` shell, `SCREEN_META`, primary navigation, status and page heading.
- `web/src/styles.css` — shell/nav layout, responsive breakpoints, focus and hover states.
- `web/src/__tests__/token-auth.test.tsx` — navigation, public-graph-only access, and session-safe rendering assertions.

### Task 1: Lock current navigation behavior

**Files:** Test `web/src/__tests__/token-auth.test.tsx`.

- [ ] Extend the existing `Primary navigation` tests to assert the selected destination has `aria-current="page"`, the pending count remains named, and graph-only mode exposes exactly one destination.
- [ ] Add a narrow-layout assertion that all three destination names remain present and not clipped in the DOM. Reuse current test setup; do not mock navigation state.
- [ ] Run `cd web && npm test -- --run src/__tests__/token-auth.test.tsx`; the new assertions should pass before styling (they protect semantics, not appearance).

```tsx
expect(navigation.querySelector('[aria-current="page"]')).toHaveTextContent('Memory Chart')
expect(screen.getByLabelText('2 pending approvals')).toBeInTheDocument()
```

### Task 2: Redesign the shell and responsive navigation

**Files:** Modify `web/src/main.tsx` and `web/src/styles.css`.

- [ ] Add concise class hooks to the existing aside, nav, brand, status and page-header elements; move shell-only visual values from inline `sx` to CSS while retaining dynamic selected/status props and all handlers.
- [ ] Restyle desktop as a compact left rail with clear active state and readable labels; use the existing icons/dependencies only.
- [ ] Add `--signal-mint: #75d5c0` alongside the existing gold accent. At `max-width:700px`, make a touch-friendly three-destination navigation with full labels, no truncation or horizontal page overflow. Keep activity history nested under Settings and preserve the `publicGraphOnly` one-item mode.
- [ ] Keep loading/retry, reconnecting, and pending-count states in the shell; do not duplicate their state or API calls.
- [ ] Test at 390px and desktop widths; verify keyboard tab order, visible focus, selected state, and no horizontal overflow.

```css
.app-shell { min-height: 100vh; }
.app-primary-nav [aria-current="page"] { background: #1d2a30; color: var(--accent); border-left: 2px solid var(--signal-mint); }
@media (max-width: 700px) {
  .app-sidebar { position: sticky; top: 0; z-index: 10; width: 100%; padding: 8px 12px; }
  .app-primary-nav .MuiList-root { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .app-primary-nav .MuiListItem-root { min-width: 0; margin: 0; }
}
```

### Task 3: Verify and hand off

- [ ] Run focused token/auth tests, then `cd web && npm test -- --run` and `npm run build`.
- [ ] Inspect loading/error and authenticated shell at desktop/mobile widths; record any remaining accessibility issue instead of masking it with CSS.
