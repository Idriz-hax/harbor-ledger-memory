/* Organic refinement pass over the coastal placement.
 *
 * The coastal layout is pure geometry: every top-level folder becomes a
 * sunflower island, and links are just long straight lines between islands.
 * That reads as a filing cabinet, not a memory. fcose — the Cytoscape team's
 * fast force-directed layout — runs from those island positions as seeds and
 * lets link density do the rest: densely linked notes collapse into organic
 * clusters (the Obsidian graph feel) without discarding the folder geography
 * or the user's hand-placed positions.
 *
 * The pass is deliberately capped: fcose settles synchronously on the main
 * thread, so graphs beyond REFINE_MAX_NODES keep the coastal placement until
 * a worker-backed refinement lands.
 */

export const REFINE_MAX_NODES = 6000

export const shouldRefine = (nodeCount: number) =>
  nodeCount >= 2 && nodeCount <= REFINE_MAX_NODES

export type AtlasLayoutOptions = {
  name: 'fcose'
  quality: 'default'
  randomize: false
  animate: false
  nodeRepulsion: number
  idealEdgeLength: number
  edgeElasticity: number
  gravity: number
  numIter: number
  nodeOverlap: number
  stop?: () => void
}

/* Tuned for Obsidian-like communities: enough repulsion that clusters keep
   breathing room, short ideal edges and enough gravity that loosely linked
   notes still gather into visible groups instead of drifting to the edges.
   randomize:false seeds from the current (coastal) positions, so the layout
   refines the existing geography rather than exploding into a random start. */
export const fcoseOptions = (stop?: () => void): AtlasLayoutOptions => ({
  name: 'fcose',
  quality: 'default',
  randomize: false,
  animate: false,
  nodeRepulsion: 5200,
  idealEdgeLength: 92,
  edgeElasticity: 0.42,
  gravity: 0.34,
  numIter: 1100,
  nodeOverlap: 24,
  stop,
})
