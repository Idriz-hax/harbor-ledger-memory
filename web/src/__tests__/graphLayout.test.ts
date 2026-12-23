import { describe, expect, it } from 'vitest'
import { fcoseOptions, shouldRefine, REFINE_MAX_NODES } from '../graphLayout'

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
