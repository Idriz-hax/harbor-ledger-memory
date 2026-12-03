# Graph UI Cleanup and Activity Design

## Goal

Make Harbor Ledger’s memory graph screen cleaner and more visually engaging, while making live activity easier to perceive and understand without adding unnecessary rendering or data costs.

## Direction

Use an **editorial nautical atlas** direction: retain the existing deep-sea palette and coastal identity, but simplify the graph screen’s surrounding visual chrome and strengthen information hierarchy. The existing graph already has a distinct node/link treatment and spatial layout; preserve those as the default. Improve activity visibility through concise event cues rather than changing the graph’s visual language wholesale.

## Scope and behavior

- Polish the graph header, controls, legend, and activity context for clearer hierarchy and less visual noise.
- Keep Cytoscape and the existing layout/interaction model; do not add dependencies or a second graph renderer.
- Make live events easier to spot on the affected graph feature and its existing route. Use event-type color consistently and keep the animation brief, then return to the resting graph state.
- Keep the recent activity list useful as context and make the relationship between activity and the graph legible.
- Preserve existing node and link appearance unless implementation evidence shows a small, necessary adjustment for activity clarity; any such adjustment must be subtle and retain the current graph identity.
- Do not add a separate analytics panel, historical trend chart, or backend event aggregation as part of this work.

## State coverage

- Loading and empty graph/activity states stay understandable and visually intentional.
- Existing error, retry, and live-reconnect feedback remains visible.
- Responsive behavior remains usable on narrow screens, without obscuring graph controls or the activity list.
- Activity animation respects `prefers-reduced-motion`; the event remains understandable without motion.
- Graph layout, pan/zoom, selection, fullscreen, and rescan behavior remain intact.

## Lightweight constraints

Reuse the current React, MUI, Cytoscape, event stream, and CSS. Avoid new packages, continuous animation, extra polling, and backend/API changes unless implementation discovers an unavoidable gap. Event highlighting must not trigger graph relayout or viewport movement.

## Verification

Run the focused web tests for TideAtlas/graph behavior and the web build/typecheck. Inspect desktop and mobile rendering and verify reduced-motion and activity-empty/error states where practical. Confirm existing node/link rendering and graph interactions are unchanged apart from activity emphasis.
