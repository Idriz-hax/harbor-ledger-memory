import { createTheme } from '@mui/material/styles'

export const DEFAULT_PRESET = 'dusk'
export const activityColors = { read: '#167b6d', write: '#b65b37', scan: '#356f9b', propose: '#a56a16', default: '#687b78' } as const
export type ActivityKind = keyof typeof activityColors
export const chartPresets = { dusk: { mode: 'light', background: '#f4f1e9', water: '#fbfaf6', grid: '#e2ddd2', major: '#d0c9bc', paper: '#fffefa', ink: '#202c2b', text: '#202c2b', muted: '#65716d', route: '#9ca9a2', accent: '#167b6d', index: '#b77a22' } } as const
export type ChartPreset = keyof typeof chartPresets
export function presetFor(_value: string | undefined | null): ChartPreset { return DEFAULT_PRESET }
export function makeAppTheme(_preset: ChartPreset | (string & {})) {
  const c = chartPresets.dusk
  return createTheme({ palette: { mode: 'light', primary: { main: c.accent }, secondary: { main: '#b77a22' }, background: { default: c.background, paper: c.paper }, text: { primary: c.text, secondary: c.muted }, error: { main: '#a54132' }, warning: { main: '#a66b13' }, success: { main: '#167b6d' }, divider: '#d9d3c7' }, typography: { fontFamily: '"IBM Plex Sans", sans-serif', h1: { fontFamily: '"Newsreader", Georgia, serif', fontWeight: 500 }, h2: { fontFamily: '"Newsreader", Georgia, serif', fontWeight: 500 }, h3: { fontFamily: '"Newsreader", Georgia, serif', fontWeight: 500 }, overline: { fontFamily: '"IBM Plex Mono", monospace', letterSpacing: '.12em' } }, shape: { borderRadius: 3 }, components: { MuiButton: { defaultProps: { disableElevation: true }, styleOverrides: { root: { textTransform: 'none', borderRadius: 3 } } }, MuiPaper: { styleOverrides: { root: { backgroundImage: 'none' } } } } })
}
