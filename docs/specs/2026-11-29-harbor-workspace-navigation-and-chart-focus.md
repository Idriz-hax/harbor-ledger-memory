# Harbor Workspace Navigation and Chart Focus

## Goal and approved direction

Refine the existing dark Harbor Ledger workspace per the user's six requested improvements: cleaner page navigation, fewer persistent micro-status labels, a stable in-place rescan, a graph-first chart, compact recent activity limited to five events, and a complete simplification pass across the other pages. Keep the existing Dark Technical Broadsheet visual language: calm charcoal surfaces, readable warm text, restrained teal/amber, editorial headings, and simple rules rather than ornament.

## Navigation

- Make Graph, Approvals, Activity, and Settings four direct, clearly labeled primary destinations. Activity history must not be hidden behind Settings.
- Keep the current in-app screen model and public-graph-only restriction; do not add a router or alter authentication return behavior.
- Show one active destination and keep mouse, keyboard, and narrow-screen navigation usable.

## Status and feedback budget

- Remove duplicate visible connection/status prose from the page header, sidebar, graph masthead, compass, and graph footer. Keep one concise accessible connection signal at the shell level.
- Preserve actionable loading, scan progress, retryable error, stale-data, mutation, and confirmation feedback. Status reduction must not remove recovery information.
- Remove non-actionable microcopy and duplicate descriptive labels where the same information is already clear from the heading or control label.

## Graph-first chart

- Make the graph canvas the dominant area immediately below a concise page heading; remove the long masthead description and redundant chart metadata around the canvas.
- Keep graph controls available, with visible names or accessible names, and keep legend, feature browser, inspector, keyboard controls, pan/zoom, fullscreen, layout save/reset, and live traversal usable.
- A scan must not reload the document or reset the page. The current `TideAtlas` handler posts a scan and fetches a graph view; `applyView` diffs nodes into the existing Cytoscape instance but reapplies computed positions to every existing node, which can appear like a full chart refresh. Wait for scan completion and reconcile the new graph snapshot in place: preserve existing node positions, viewport, page scroll, and still-valid selection; position only new nodes and remove only deleted nodes. Keep the existing canvas visible while work runs and retain inline error/retry details.

## Recent activity and history

- Replace the expanded timeline below the chart with a compact disclosure whose collapsed label gives the number of recent memory-access items.
- On expansion, show at most the five newest memory-access events, newest first. Do not window by an arbitrary 30-minute period; compute the count from the available filtered events and label that scope clearly.
- Retain existing privacy redaction and never expose query text, content, actor scope IDs, or raw payloads.
- Keep the Activity page as the full allowlisted, date-grouped audit history with its existing loading, empty, error, retry, and back/navigation behavior.

## Other pages and preserved behavior

- Rework Approvals, Settings, and Activity History to share the reduced status/copy budget and consistent dark visual hierarchy. Keep pending counts, proposal diffs, action/bulk progress, token secret masking/reveal/copy, principal binding, folder permissions, trust/memory-state controls, confirmations, validation, and existing API/auth/CSRF behavior.
- Keep independent loading/empty/error/retry states for approvals, tokens, settings, trust, memory state, and history. Do not replace actionable inline errors with transient toasts.
- No backend/API changes, new dependencies, fabricated data, new product views, or deletion of useful graph context.

## Verification

- Tests for direct navigation and active state, scan completion/update behavior without document reload, existing-node position and viewport preservation, selected-node fallback, and the recent-activity disclosure/count/maximum-five/newest-first/privacy behavior.
- Run focused graph/navigation/settings suites, then `cd web && npm test -- --run`, `npm run build`, and `git diff --check`.
- Verify at desktop and mobile widths if authenticated browser access is available; otherwise report the limitation rather than claiming visual validation.
