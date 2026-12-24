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
   inside the 90% core.

   The freeze line is not a perfect circle: it is a smooth wave around the
   mean radius (BOUNDARY_WAVE), so the silhouette settles as an organic
   hand-drawn mass — the way Obsidian's graph does — instead of a machined
   disc. The wave depends only on the angle, so the same graph always draws
   the same outline. */
export const RADIAL_COMPRESSION = 0.08
export const BOUNDARY_WAVE = 0.10

export const boundaryWave = (angle: number) =>
  Math.sin(2 * angle + 0.6) * 0.5 + Math.sin(4 * angle + 2.1) * 0.3 + Math.sin(7 * angle + 1.1) * 0.2

/* Obsidian's composition is distinct knots separated by empty space; fcose
   alone leaves the vault as one web because cross-folder links bridge every
   gap. This post-settle pass pulls each node `factor` of the way toward the
   centroid of its own colour group, so every folder settles as a tight knot
   with open space between knots. Deterministic, O(n); singleton groups are
   left alone so isolated notes never drift. */
export function tightenClusters<T extends { x: number; y: number; group: string }>(
  nodes: T[],
  factor = 0.3,
): T[] {
  const sums = new Map<string, { sx: number; sy: number; n: number }>()
  for (const node of nodes) {
    const entry = sums.get(node.group) ?? { sx: 0, sy: 0, n: 0 }
    entry.sx += node.x
    entry.sy += node.y
    entry.n += 1
    sums.set(node.group, entry)
  }
  return nodes.map(node => {
    const entry = sums.get(node.group)
    if (!entry || entry.n < 2) return node
    return { ...node, x: node.x + (entry.sx / entry.n - node.x) * factor, y: node.y + (entry.sy / entry.n - node.y) * factor }
  })
}

/* Tightening alone leaves big folder groups' centroids stacked in the core,
   which reads as one hairball. This pass shifts whole groups apart — every
   node of a group moves by the same vector, so knot shapes survive — until
   no two centroids are closer than `minDist`. O(groups^2 + nodes). */
export function separateGroups<T extends { x: number; y: number; group: string }>(
  nodes: T[],
  minDist = 220,
): T[] {
  const centroids = new Map<string, { sx: number; sy: number; n: number }>()
  for (const node of nodes) {
    const entry = centroids.get(node.group) ?? { sx: 0, sy: 0, n: 0 }
    entry.sx += node.x
    entry.sy += node.y
    entry.n += 1
    centroids.set(node.group, entry)
  }
  const keys = [...centroids.keys()].filter(key => (centroids.get(key)?.n ?? 0) > 1)
  const offsets = new Map<string, { dx: number; dy: number }>(keys.map(key => [key, { dx: 0, dy: 0 }]))
  for (let i = 0; i < keys.length; i += 1) {
    for (let j = i + 1; j < keys.length; j += 1) {
      const a = centroids.get(keys[i])!
      const b = centroids.get(keys[j])!
      const ax = a.sx / a.n + offsets.get(keys[i])!.dx
      const ay = a.sy / a.n + offsets.get(keys[i])!.dy
      const bx = b.sx / b.n + offsets.get(keys[j])!.dx
      const by = b.sy / b.n + offsets.get(keys[j])!.dy
      const dx = bx - ax
      const dy = by - ay
      const dist = Math.hypot(dx, dy)
      if (dist >= minDist || dist === 0) continue
      const push = (minDist - dist) / 2 / dist
      offsets.get(keys[i])!.dx -= dx * push
      offsets.get(keys[i])!.dy -= dy * push
      offsets.get(keys[j])!.dx += dx * push
      offsets.get(keys[j])!.dy += dy * push
    }
  }
  return nodes.map(node => {
    const offset = offsets.get(node.group)
    return offset ? { ...node, x: node.x + offset.dx, y: node.y + offset.dy } : node
  })
}

export function compressRadii(points: { x: number; y: number }[], factor = RADIAL_COMPRESSION) {
  if (points.length < 2) return points
  const cx = points.reduce((sum, p) => sum + p.x, 0) / points.length
  const cy = points.reduce((sum, p) => sum + p.y, 0) / points.length
  const radii = points.map(p => Math.hypot(p.x - cx, p.y - cy)).sort((a, b) => a - b)
  const base = radii[Math.floor(0.9 * (radii.length - 1))]
  return points.map(p => {
    const dx = p.x - cx
    const dy = p.y - cy
    const r = Math.hypot(dx, dy)
    const boundary = base * (1 + BOUNDARY_WAVE * boundaryWave(Math.atan2(dy, dx)))
    if (r <= boundary) return p
    const scale = (boundary + (r - boundary) * factor) / r
    return { x: cx + dx * scale, y: cy + dy * scale }
  })
}

/* fcose's nodeOverlap keeps clusters apart but at vault scale discs still
   touch and read as overlapping mush. This post-settle pass separates any
   pair closer than their radii plus a gap. A uniform grid keeps it linear
   in the node count, it is deterministic (array order, golden-angle nudge
   for coincident points), and it only nudges nodes a few pixels, so the
   circular silhouette from compressRadii survives. */
export const OVERLAP_GAP = 6

export function resolveOverlaps(
  points: { x: number; y: number }[],
  radii: number[],
  iterations = 512,
  gap = OVERLAP_GAP,
) {
  if (points.length < 2) return points
  const out = points.map(point => ({ ...point }))
  const cell = 64
  for (let iteration = 0; iteration < iterations; iteration += 1) {
    const grid = new Map<string, number[]>()
    out.forEach((point, index) => {
      const key = `${Math.floor(point.x / cell)},${Math.floor(point.y / cell)}`
      const bucket = grid.get(key)
      if (bucket) bucket.push(index)
      else grid.set(key, [index])
    })
    let touched = false
    out.forEach((point, index) => {
      const cx = Math.floor(point.x / cell)
      const cy = Math.floor(point.y / cell)
      for (let gx = cx - 1; gx <= cx + 1; gx += 1) {
        for (let gy = cy - 1; gy <= cy + 1; gy += 1) {
          for (const other of grid.get(`${gx},${gy}`) ?? []) {
            if (other <= index) continue
            const neighbour = out[other]
            const dx = neighbour.x - point.x
            const dy = neighbour.y - point.y
            const distance = Math.hypot(dx, dy)
            const minimum = radii[index] + radii[other] + gap
            if (distance === 0) {
              const angle = (index * 2.399963229728653) % (Math.PI * 2)
              point.x -= (Math.cos(angle) * minimum) / 2
              point.y -= (Math.sin(angle) * minimum) / 2
              neighbour.x += (Math.cos(angle) * minimum) / 2
              neighbour.y += (Math.sin(angle) * minimum) / 2
              touched = true
              continue
            }
            if (distance >= minimum) continue
            const push = (minimum - distance) / distance / 2
            point.x -= dx * push
            point.y -= dy * push
            neighbour.x += dx * push
            neighbour.y += dy * push
            touched = true
          }
        }
      }
    })
    /* A pass that moves nothing means the clump is resolved. */
    if (!touched) break
  }
  return out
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
  /* Strong repulsion between clusters, tight springs inside them: the vault
     settles as distinct knots separated by empty space — the Obsidian
     composition — instead of one continuous sheet. */
  nodeRepulsion: 6000,
  idealEdgeLength: 34,
  edgeElasticity: 0.9,
  gravity: 1,
  numIter: 1100,
  nodeOverlap: 12,
  stop,
})