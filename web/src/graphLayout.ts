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
   of anything else; fcose settles everything at its own ideal distances. */
export const scatterSpread = (nodeCount: number) => Math.sqrt(nodeCount) * 90

/* Deterministic organic scatter: every node receives a pseudo-random
   point inside a spread-by-spread box, but the same (id, seed) always
   lands on the same spot, so the arrangement survives reloads and
   Rearrange produces a genuinely different one by changing the seed. */
export const scatterPosition = (id: string, seed: string, spread: number) => {
  const base = fnv1a(seed)
  const ux = (fnv1a(`${id}\u0000${base}`) >>> 8) / 16777216 - 0.5
  const uy = (fnv1a(`${id}\u0000${base ^ 0x9e3779b9}`) >>> 8) / 16777216 - 0.5
  return { x: ux * spread, y: uy * spread }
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

/* From a scattered start, moderate repulsion plus a real edge spring lets
   connected notes pull into tight clusters while disconnected ones drift
   to the fringe under gravity — the Obsidian shape. The stop callback
   re-applies hand-placed positions and recomputes island outlines. */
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