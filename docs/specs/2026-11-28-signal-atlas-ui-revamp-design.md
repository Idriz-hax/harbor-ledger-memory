# Signal Atlas UI Revamp Design

## Goal

Redesign Harbor Ledger’s full web UI—navigation, graph, approvals, settings, and activity history—so the product feels simple, modern, and elegant. Improve node and link motion so that it is visible, meaningful, reliable, and respectful of reduced-motion preferences.

## Direction

Use **Signal Atlas**: a calm charcoal interface with crisp typography, quiet neutral surfaces, and mint/gold reserved for semantic state and live activity. Give the navigation and utility screens a new visual hierarchy and make the graph a deliberate focal surface rather than extending the old nautical decoration everywhere. Keep visual density controlled; avoid continuous ornamental movement, heavy glass effects, and decorative panels without a clear purpose.

## Scope

- Redesign the shared app shell, navigation, page headers, responsive menu behavior, and live/pending status presentation.
- Redesign the graph canvas, controls, legend, node/link resting styles, and activity context while preserving the graph’s data, selection, pan/zoom, layout, fullscreen, and rescan behavior.
- Redesign the approvals queue and proposal review/diff actions without changing approval semantics or safety checks.
- Redesign settings and activity history, keeping token management, memory-state actions, trust/folder configuration, audit filtering, and confirmation flows intact.
- Bring node breathing and live node/link traversal into a consistent motion language. Node positions remain fixed; ambient movement must not alter graph geometry.

## Motion behavior

- At idle, use only low-amplitude, slow node breathing. Links remain static until associated with real activity.
- For a mapped read/write or traversal event, emphasize the affected node and trace the actual resolved edge/path direction with a short semantic pulse/flow. Return cleanly to the resting style.
- Do not invent a route when no graph mapping exists. Use the event’s node cue only when a path resolves without an edge; preserve existing fallback behavior for unmapped events.
- Keep motion event-driven apart from the subtle node breathing. No extra polling, fabricated events, automatic pan/recenter, or node repositioning.
- With `prefers-reduced-motion`, disable breathing and animated edge/node transitions while retaining static category colors and route emphasis.
- Cancel active animations, timers, and scheduled frames on replacement, graph refresh, and unmount. Never leave temporary Cytoscape styles/classes overriding the resting style.

## Invariants and exclusions

- Preserve all current product features, data meaning, API/backend contracts, authentication, privacy filtering, authorization checks, token masking, approval safeguards, and audit behavior.
- Preserve loading, empty, stale, error, retry, in-flight, confirmation, and success-feedback states. A visual redesign must not remove a recovery path or safety confirmation.
- No new dependencies or backend/API work. No new features or data views are included.
- Keep `prefers-reduced-motion` and keyboard/focus accessibility as first-class requirements.

## Responsive layout

- Desktop: a compact left navigation rail and a clear main work area; graph and utility surfaces use the same shell and page-heading rhythm.
- Mobile: replace the desktop rail with a compact, touch-friendly navigation treatment; avoid truncating the three primary destinations, preserve access to activity history, and keep graph controls reachable.
- Tables, diffs, token forms, dialogs, and activity groups must remain readable and operable at narrow widths without horizontal page overflow.

## Implementation boundaries

- Keep data fetching, state transitions, API calls, and security-sensitive actions in their existing owners.
- Separate view composition for shell, approvals, settings, and activity history where that makes the UI easier to reason about; do not move business logic merely to restyle it.
- Treat `TideAtlas` traversal activity and the graph traversal/playback code in `main.tsx` as distinct current paths. Reuse consistent visual semantics and lifecycle guarantees, but avoid a broad controller rewrite unless inspection demonstrates that it is necessary for correctness.

## State coverage

- Shell: mode-loading, mode-load failure/retry, connected/reconnecting, and pending-count states.
- Approvals: loading, error/retry, empty/caught-up, stale/live-update warning, per-action pending/error, and bulk progress/result.
- Settings/history: independent load/error/empty states, token creation/reveal/revoke states, memory-state confirmation, audit grouping, and return navigation.
- Graph/motion: loading/empty/error/retry, live/reconnecting, mapped and unmapped events, overlapping/replaced events, refresh/unmount cleanup, and reduced motion.

## Verification

- Run focused tests for app shell/navigation, approvals/settings/history, `TideAtlas`, graph traversal, and reduced-motion behavior; then run the full web suite and production build.
- Add deterministic tests for event-to-node/edge mapping, animation calls/classes, cancellation and cleanup, concurrent/replaced events, and reduced-motion static cues. Do not claim that a mock proves the renderer visually animates.
- Use a real browser with representative graph data to inspect node breathing, directional link flow, cleanup to resting styles, reduced-motion behavior, fullscreen/resizing, and desktop/mobile layouts.
- Check keyboard navigation, visible focus, semantic labels/live status, contrast, touch targets, overflow, and all retained error/empty/loading states.
- Compare production build/network evidence before and after; do not silence bundle advisories by merely raising the warning threshold.
