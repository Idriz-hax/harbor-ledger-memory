import { describe, expect, it } from 'vitest'
import { fcoseOptions, scatterPosition, scatterSpread, shouldRefine, REFINE_MAX_NODES } from '../graphLayout'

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
