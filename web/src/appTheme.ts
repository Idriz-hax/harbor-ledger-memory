import { createTheme } from '@mui/material/styles'

export const DEFAULT_PRESET = 'dusk'
export const activityColors = { read: '#55b9a7', write: '#e18a69', scan: '#80acd2', propose: '#e0b35f', default: '#aab6b3' } as const
export type ActivityKind = keyof typeof activityColors
export const chartPresets = { dusk: { mode: 'dark', background: '#151a1b', water: '#1c2324', grid: '#273031', major: '#35403f', paper: '#202829', ink: '#e8e5dc', text: '#e8e5dc', muted: '#a2aeaa', route: '#657673', accent: '#55b9a7', index: '#e0b35f' } } as const
export type ChartPreset = keyof typeof chartPresets
export function presetFor(_value: string | undefined | null): ChartPreset { return DEFAULT_PRESET }
export function makeAppTheme(_preset: ChartPreset | (string & {})) {
  const c = chartPresets.dusk
  return createTheme({ palette: { mode: 'dark', primary: { main: c.accent }, secondary: { main: '#e0b35f' }, background: { default: c.background, paper: c.paper }, text: { primary: c.text, secondary: c.muted }, error: { main: '#ef897b' }, warning: { main: '#e0b35f' }, success: { main: '#55b9a7' }, divider: '#35403f' }, typography: { fontFamily: '"IBM Plex Sans", sans-serif', h1: { fontFamily: '"Newsreader", Georgia, serif', fontWeight: 500 }, h2: { fontFamily: '"Newsreader", Georgia, serif', fontWeight: 500 }, h3: { fontFamily: '"Newsreader", Georgia, serif', fontWeight: 500 }, overline: { fontFamily: '"IBM Plex Mono", monospace', letterSpacing: '.12em' } }, shape: { borderRadius: 3 }, components: { MuiButton: { defaultProps: { disableElevation: true }, styleOverrides: { root: { textTransform: 'none', borderRadius: 3 } } }, MuiPaper: { styleOverrides: { root: { backgroundImage: 'none' } } } } })
}
