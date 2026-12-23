import { describe, expect, it } from 'vitest'
import { chartPresets, graphPalette, makeAppTheme } from '../appTheme'

describe('Working Chartroom palette', () => {
  it('shares the ink-blue, paper, and copper palette across the app theme', () => {
    const theme = makeAppTheme('dusk')
    expect(theme.palette.background.default).toBe(chartPresets.dusk.background)
    expect(theme.palette.background.paper).toBe(chartPresets.dusk.paper)
    expect(theme.palette.primary.main).toBe(chartPresets.dusk.accent)
    expect(theme.palette.text.primary).toBe('#eee9df')
  })

  it('exposes the Obsidian-style graph palette', () => {
    expect(graphPalette.node).toBe('#a0a0a0')
    expect(graphPalette.background).toBe('#161616')
    expect(graphPalette.edge).toBe('#444444')
    expect(graphPalette.edgeOpacity).toBe(0.4)
  })
})