/* The memory chart arranges itself organically: nodes scatter from
   deterministic hash noise, then fcose rebuilds the layout purely from
   link topology, so clusters emerge from who connects to whom rather
   than from folder geometry. The coastal placement is only the first
   paint (and the fallback for graphs too large to refine here); the
   scatter is what makes the settled arrangement organic, and the seed
   keeps it stable across reloads while Rearrange re-seeds a new one. */

const fnv1a = (text: string) => {
  let hash = 2166136261
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index)
    hash = Math.imul(hash, 16777619)
  }
  return hash >>> 0
}

/* Initial spread only needs to be big enough that nothing starts on top
   of anything else; fcose settles everything at its own ideal distances.
   Kept proportionate to the tight layout so the starting disc matches
   the compact circular arrangement the simulation settles into. */
export const scatterSpread = (nodeCount: number) => Math.sqrt(nodeCount) * 60

/* Deterministic organic scatter: every node receives a pseudo-random point
   inside a disc of the given spread, but the same (id, seed) always lands
   on the same spot, so the arrangement survives reloads and Rearrange
   produces a genuinely different one by changing the seed. The sqrt on the
   radius keeps density uniform across the disc instead of piling at the
   centre, and the disc shape gives the graph its circular silhouette. */
export const scatterPosition = (id: string, seed: string, spread: number) => {
  const base = fnv1a(seed)
  const u = (fnv1a(`${id}\u0000${base}`) >>> 8) / 16777216
  const v = (fnv1a(`${id}\u0000${base ^ 0x9e3779b9}`) >>> 8) / 16777216
  const radius = Math.sqrt(u) * spread * 0.5
  const angle = v * Math.PI * 2
  return { x: Math.cos(angle) * radius, y: Math.sin(angle) * radius }
}

/* fcose settles graphs this size on the main thread in a second or two;
   beyond it the coastal placement stands until a worker-backed pass
   lands. */
export const REFINE_MAX_NODES = 6000

export const shouldRefine = (nodeCount: number) => nodeCount >= 2 && nodeCount <= REFINE_MAX_NODES

export type AtlasLayoutOptions = {
  name: 'fcose'
  quality: 'default' | 'proof'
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

/* fcose's own gravity only acts on disconnected graphs, and the vault is
   one component, so the circular outline cannot come from gravity. This
   post-settle pass does it instead: everything beyond the 90th-percentile
   radius is pulled back to `factor` of its excess, so the tail collapses
   toward the boundary and the graph reads as a round mass while keeping
   its organic irregularity. Deterministic, O(n), no topology distortion
   inside the 90% core. */
export const RADIAL_COMPRESSION = 0.08

export function compressRadii(points: { x: number; y: number }[], factor = RADIAL_COMPRESSION) {
  if (points.length < 2) return points
  const cx = points.reduce((sum, p) => sum + p.x, 0) / points.length
  const cy = points.reduce((sum, p) => sum + p.y, 0) / points.length
  const radii = points.map(p => Math.hypot(p.x - cx, p.y - cy)).sort((a, b) => a - b)
  const boundary = radii[Math.floor(0.9 * (radii.length - 1))]
  return points.map(p => {
    const dx = p.x - cx
    const dy = p.y - cy
    const r = Math.hypot(dx, dy)
    if (r <= boundary) return p
    const scale = (boundary + (r - boundary) * factor) / r
    return { x: cx + dx * scale, y: cy + dy * scale }
  })
}

/* Tight springs plus low repulsion pack connected notes into a dense knot;
   compressRadii then rounds the outer tail into a circular silhouette —
   close together, circular, still organic. The stop callback applies the
   compression, re-applies hand-placed positions and recomputes islands. */
export const fcoseOptions = (stop?: () => void): AtlasLayoutOptions => ({
  name: 'fcose',
  quality: 'default',
  randomize: false,
  animate: false,
  nodeRepulsion: 1800,
  idealEdgeLength: 40,
  edgeElasticity: 0.9,
  gravity: 1,
  numIter: 1100,
  nodeOverlap: 12,
  stop,
})