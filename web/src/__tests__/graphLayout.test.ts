import { describe, expect, it } from 'vitest'
import { compressRadii, fcoseOptions, resolveOverlaps, scatterPosition, scatterSpread, shouldRefine, REFINE_MAX_NODES, BOUNDARY_WAVE, boundaryWave, tightenClusters, separateGroups } from '../graphLayout'

describe('organic refinement gate', () => {
  it('skips graphs with fewer than two nodes', () => {
    expect(shouldRefine(0)).toBe(false)
    expect(shouldRefine(1)).toBe(false)
  })

  it('refines anything fcose can settle quickly', () => {
    expect(shouldRefine(2)).toBe(true)
    expect(shouldRefine(REFINE_MAX_NODES)).toBe(true)
  })

  it('stops refining beyond the main-thread budget', () => {
    expect(shouldRefine(REFINE_MAX_NODES + 1)).toBe(false)
  })
})

describe('organic scatter', () => {
  it('is deterministic for the same id and seed', () => {
    expect(scatterPosition('AI/Notes/Harbor.md', 'level-2', 900)).toEqual(scatterPosition('AI/Notes/Harbor.md', 'level-2', 900))
  })

  it('moves nodes when the seed changes', () => {
    const seeded = scatterPosition('AI/Notes/Harbor.md', 'level-2', 900)
    const rearranged = scatterPosition('AI/Notes/Harbor.md', 'rearrange-1', 900)
    expect(seeded).not.toEqual(rearranged)
  })

  it('spreads deterministically across the disc', () => {
    const spread = scatterSpread(1600)
    const points = Array.from({ length: 400 }, (_, index) => scatterPosition(`note-${index}.md`, 'level-2', spread))
    points.forEach(point => {
      /* Disc semantics: every point sits within the radius, and the
         sqrt-radius keeps density even rather than piling at the centre. */
      expect(Math.hypot(point.x, point.y)).toBeLessThanOrEqual(spread / 2 + 1e-9)
    })
    expect(new Set(points.map(point => `${point.x},${point.y}`)).size).toBeGreaterThan(380)
    expect(points.some(point => point.x < 0 && point.y < 0)).toBe(true)
    expect(points.some(point => point.x > 0 && point.y > 0)).toBe(true)
    const inner = points.filter(point => Math.hypot(point.x, point.y) < spread / 4).length
    const outer = points.filter(point => Math.hypot(point.x, point.y) >= spread / 4).length
    expect(inner).toBeGreaterThan(0)
    expect(outer).toBeGreaterThan(0)
  })
})

describe('fcose options', () => {
  it('seeds from current positions instead of randomising', () => {
    const options = fcoseOptions()
    expect(options.name).toBe('fcose')
    expect(options.randomize).toBe(false)
    expect(options.animate).toBe(false)
    expect(options.quality).toBe('default')
  })

  it('wires the completion callback', () => {
    let fired = false
    const options = fcoseOptions(() => { fired = true })
    options.stop?.()
    expect(fired).toBe(true)
  })
})

describe('radial compression', () => {
  const radius = (p: { x: number; y: number }) => Math.hypot(p.x, p.y)

  it('leaves tiny graphs untouched', () => {
    expect(compressRadii([])).toEqual([])
    const single = [{ x: 10, y: 20 }]
    expect(compressRadii(single)).toEqual(single)
  })

  it('keeps every point inside the wavy boundary exactly where it is', () => {
    /* Contract: the 90th-percentile radius modulated by boundaryWave is the
       freeze line — points inside it never move, points outside are pulled
       toward it but never below it. */
    const pts = Array.from({ length: 200 }, (_, i) => scatterPosition(`note-${i}.md`, 'level-2', 900))
    const cx = pts.reduce((s, p) => s + p.x, 0) / pts.length
    const cy = pts.reduce((s, p) => s + p.y, 0) / pts.length
    const radii = pts.map(p => Math.hypot(p.x - cx, p.y - cy)).sort((a, b) => a - b)
    const base = radii[Math.floor(0.9 * (radii.length - 1))]
    const compressed = compressRadii(pts)
    let moved = 0
    pts.forEach((p, i) => {
      const dx = p.x - cx
      const dy = p.y - cy
      const r = Math.hypot(dx, dy)
      const boundary = base * (1 + BOUNDARY_WAVE * boundaryWave(Math.atan2(dy, dx)))
      if (r <= boundary) {
        expect(compressed[i]).toEqual(p)
      } else {
        moved += 1
        const nr = Math.hypot(compressed[i].x - cx, compressed[i].y - cy)
        expect(nr).toBeLessThan(r)
        expect(nr).toBeGreaterThanOrEqual(boundary - 1e-9)
      }
    })
    expect(moved).toBeGreaterThan(0)
  })

  it('the wavy boundary is not a perfect circle', () => {
    const angles = Array.from({ length: 72 }, (_, i) => (i / 72) * Math.PI * 2)
    const waves = angles.map(boundaryWave)
    expect(Math.max(...waves)).toBeGreaterThan(0.5)
    expect(Math.min(...waves)).toBeLessThan(-0.5)
    /* Smooth: neighbouring angles differ by little, no sawtooth. A sawtooth
       of this amplitude would jump ~1.0+ per step; the wave tops out near
       0.35. */
    for (let i = 0; i < angles.length - 1; i += 1) {
      expect(Math.abs(waves[i + 1] - waves[i])).toBeLessThan(0.35)
    }
  })

  it('pulls a far outlier back without flipping its direction', () => {
    const ring = Array.from({ length: 19 }, (_, i) => {
      const angle = (i / 19) * Math.PI * 2
      return { x: Math.cos(angle) * 50, y: Math.sin(angle) * 50 }
    })
    const compressed = compressRadii([...ring, { x: 900, y: 0 }])
    const cx = compressed.reduce((s, p) => s + p.x, 0) / compressed.length
    const cy = compressed.reduce((s, p) => s + p.y, 0) / compressed.length
    const r = Math.hypot(compressed[19].x - cx, compressed[19].y - cy)
    expect(r).toBeLessThan(855)
    expect(r).toBeGreaterThan(50)
    /* Direction is preserved — the outlier stays on the far side. */
    const angle = Math.atan2(compressed[19].y - cy, compressed[19].x - cx)
    expect(Math.abs(angle)).toBeLessThan(0.3)
  })

  it('rounds a cloud with a long tail (R90/Rmax improves)', () => {
    const pts = Array.from({ length: 200 }, (_, i) => {
      const angle = (i / 200) * Math.PI * 2
      const r = 100 + (i % 7) * 10 + (i > 180 ? (i - 180) * 60 : 0)
      return { x: Math.cos(angle) * r, y: Math.sin(angle) * r }
    })
    const round = (points: { x: number; y: number }[]) => {
      const dists = points.map(radius).sort((a, b) => a - b)
      return dists[Math.floor(0.9 * (dists.length - 1))] / dists[dists.length - 1]
    }
    expect(round(compressRadii(pts))).toBeGreaterThan(round(pts))
  })

  it('is deterministic', () => {
    const pts = Array.from({ length: 50 }, (_, i) => ({ x: i * 13, y: i * -7 }))
    expect(compressRadii(pts)).toEqual(compressRadii(pts))
  })
})

describe('overlap resolution', () => {
  it('separates touching nodes to their radii plus a gap', () => {
    const points = [{ x: 0, y: 0 }, { x: 10, y: 0 }, { x: 300, y: 0 }]
    const radii = [8, 8, 8]
    const out = resolveOverlaps(points, radii)
    expect(Math.hypot(out[0].x - out[1].x, out[0].y - out[1].y)).toBeGreaterThanOrEqual(19 - 1e-6)
    /* Clear nodes are left exactly where they were. */
    expect(out[2]).toEqual({ x: 300, y: 0 })
    expect(resolveOverlaps(points, radii)).toEqual(out)
  })

  it('resolves coincident points deterministically', () => {
    const points = [{ x: 5, y: 5 }, { x: 5, y: 5 }]
    const out = resolveOverlaps(points, [8, 8])
    expect(Math.hypot(out[0].x - out[1].x, out[0].y - out[1].y)).toBeGreaterThan(0)
    expect(resolveOverlaps(points, [8, 8])).toEqual(out)
  })

  it('separates a dense clump so no pair overlaps', () => {
    const points = Array.from({ length: 60 }, (_, i) => ({
      x: (i % 8) * 4,
      y: Math.floor(i / 8) * 4,
    }))
    const radii = Array.from({ length: 60 }, () => 9)
    const out = resolveOverlaps(points, radii, 120)
    let worst = Infinity
    for (let i = 0; i < out.length; i += 1) {
      for (let j = i + 1; j < out.length; j += 1) {
        worst = Math.min(worst, Math.hypot(out[i].x - out[j].x, out[i].y - out[j].y))
      }
    }
    expect(worst).toBeGreaterThanOrEqual(21 - 1e-3)
  })
})

describe('tightenClusters', () => {
  it('pulls each group toward its own centroid, leaving singletons alone', () => {
    const nodes = [
      { x: 0, y: 0, group: 'a' },
      { x: 100, y: 0, group: 'a' },
      { x: 0, y: 100, group: 'b' },
      { x: 100, y: 100, group: 'b' },
      { x: 500, y: 500, group: 'lonely' },
    ]
    const out = tightenClusters(nodes, 0.5)
    /* Group a: centroid (50,0) — both nodes move halfway toward it. */
    expect(out[0].x).toBeCloseTo(25)
    expect(out[0].y).toBeCloseTo(0)
    expect(out[1].x).toBeCloseTo(75)
    /* Group b mirrors on x; its centroid y is 100, so y never moves. */
    expect(out[2].x).toBeCloseTo(25)
    expect(out[3].x).toBeCloseTo(75)
    expect(out[2].y).toBeCloseTo(100)
    /* Singleton group never drifts. */
    expect(out[4]).toEqual(nodes[4])
  })

  it('shrinks inter-group spread: gaps open between knots', () => {
    const nodes = [
      { x: -20, y: 0, group: 'a' },
      { x: 20, y: 0, group: 'a' },
      { x: 200, y: 0, group: 'b' },
      { x: 240, y: 0, group: 'b' },
    ]
    const before = 200 - 20
    const out = tightenClusters(nodes, 0.5)
    const after = out[2].x - out[1].x
    expect(after).toBeGreaterThan(before)
  })
})

describe('separateGroups', () => {
  it('shifts whole groups apart until centroids clear minDist', () => {
    const nodes = [
      { x: 0, y: 0, group: 'a' },
      { x: 10, y: 0, group: 'a' },
      { x: 5, y: 0, group: 'b' },
      { x: 15, y: 0, group: 'b' },
    ]
    const out = separateGroups(nodes, 200)
    /* Centroids were 5px apart; after separation they must be >= 200. */
    const ca = (out[0].x + out[1].x) / 2
    const cb = (out[2].x + out[3].x) / 2
    expect(Math.abs(cb - ca)).toBeGreaterThanOrEqual(200 - 1e-6)
    /* Knot shapes survive: within-group offsets unchanged. */
    expect(out[1].x - out[0].x).toBeCloseTo(10)
    expect(out[3].x - out[2].x).toBeCloseTo(10)
  })

  it('leaves already-separated groups untouched', () => {
    const nodes = [
      { x: 0, y: 0, group: 'a' },
      { x: 10, y: 0, group: 'a' },
      { x: 500, y: 0, group: 'b' },
      { x: 510, y: 0, group: 'b' },
    ]
    expect(separateGroups(nodes, 200)).toEqual(nodes)
  })
})
