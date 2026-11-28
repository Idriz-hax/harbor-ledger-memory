# Signal Atlas Graph Motion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make ambient node breathing and real-activity node/link motion visible, lightweight, predictable, and safe under reduced motion and lifecycle changes.

**Architecture:** Keep the two real graph event owners distinct: `TideAtlas`/`LiveTraversalController` for chart activity and `main.tsx` playback for the legacy graph view. Align their semantic styling and cleanup without replaying events twice or moving graph nodes. Add idle motion only after the installed Cytoscape collection-animation path is verified and measured.

**Tech Stack:** Cytoscape 3.34.0, React, existing SSE/API events, Vitest and existing Cytoscape mock; Chrome DevTools for real-renderer inspection.

---

## File map

- `web/src/TideAtlas.tsx` — chart node/link styles, event mapping, reduced-motion subscription, idle-motion lifecycle.
- `web/src/liveTraversal.ts` — directed SSE event-to-element mapping, pulse ownership, expiry/disposal.
- `web/src/main.tsx` — legacy graph path sequencing and event-driven styles; remove any geometry-changing pulse.
- `web/src/test/cytoscape-mock.ts` — controllable animation completion/stop observation without changing existing synchronous defaults.
- `web/src/__tests__/TideAtlas.test.tsx`, `liveTraversal.test.ts`, `graph.test.tsx` — mapping, motion, lifecycle and preference behavior.

### Task 1: Establish actual paths and a baseline

- [ ] Trace which screen mounts each Cytoscape instance and which event stream supplies each animation; prove no event is delivered to both owners.
- [ ] Confirm Cytoscape 3.34.0 collection animation supports the selected non-geometric property. Use a representative graph (including the 641-node data shape) to measure idle CPU/frame rate before adding idle motion.
- [ ] Record current node count, resting styles, animation duration, and reduced-motion behavior; do not add a visualizer dependency or custom per-frame React loop.

### Task 2: Make animation tests asynchronous and diagnostic

**Files:** `web/src/test/cytoscape-mock.ts`, controller and graph tests.

- [ ] Add opt-in controllable animation completion and stop records; retain the mock’s current synchronous completion behavior for existing tests.
- [ ] Test the real behavior contract: after an event, the mapped node has the semantic class; only the resolved directed edge receives the flow class/animation; after completion/expiry, classes and style bypasses return to rest.
- [ ] Add tests for overlapping traces, reverse path order, event replacement, reduced-motion toggled during an active animation, refresh, and unmount. Assert active animations stop and no later callback reinstates classes.
- [ ] Run `cd web && npm test -- --run src/__tests__/liveTraversal.test.ts src/__tests__/TideAtlas.test.tsx src/__tests__/graph.test.tsx` and verify each new test fails before its production fix.

```ts
expect(cytoscapeMock.classesFor('resolved-edge')).toContain('traversal-forward')
expect(cytoscapeMock.classesFor('unrelated-edge')).not.toContain('traversal-forward')
expect(cytoscapeMock.stopCalls).toContainEqual(expect.arrayContaining(['resolved-edge']))
```

### Task 3: Implement bounded ambient node breathing

**Files:** `web/src/TideAtlas.tsx`, `web/src/test/cytoscape-mock.ts`, `TideAtlas.test.tsx`.

- [ ] Add one chart-owned Cytoscape collection animation on a subtle non-geometric node style only if Task 1’s measurement shows acceptable idle cost; do not create per-node timers or React state updates.
- [ ] Start only when the chart is ready and reduced motion is off. Stop/reset the animation on preference change, graph replacement, and unmount; active event styling takes precedence.
- [ ] Remove the unused position-float helpers and helper-only tests; node coordinates remain unchanged by idle motion.
- [ ] If collection animation is not cheap or not visually legible, retain static idle nodes and document the evidence rather than adding a custom frame loop.

### Task 4: Align live activity and harden cleanup

**Files:** `TideAtlas.tsx`, `liveTraversal.ts`, `main.tsx` and their focused tests.

- [ ] Keep node pulse and directional edge trace tied to actual path resolution; use category-specific mint/gold styles, then restore original class-derived styles.
- [ ] Preserve legacy route ordering and backward direction. Replace the reachable `position()` shake with a non-geometric node cue.
- [ ] On replacement/refresh/unmount/reduced-motion change, stop only animations owned by that graph event, clear its timers/classes/styles, and ignore stale completion callbacks.
- [ ] Keep reduced-motion cues static but semantically colored; do not schedule zero-duration recursive animations.

### Task 5: Verify in the real renderer

- [ ] Re-run the focused motion suites, full `cd web && npm test -- --run`, `npm run build`, and `npm audit --audit-level=low`.
- [ ] In a real browser, inspect idle breathing and an actual directional traversal on a representative graph; confirm the renderer visibly changes, returns to exact resting styles, and remains responsive at desktop/mobile widths.
- [ ] Repeat with reduced motion enabled and toggled at runtime; confirm static event meaning, zero active animations, and fixed node coordinates. Record measured frame rate/CPU before and after; revert ambient motion if it regresses responsiveness.
