import { createTheme } from '@mui/material/styles'

export const DEFAULT_PRESET = 'dusk'
export const activityColors = { read: '#8cb6c8', write: '#d17a5c', scan: '#a4b7c8', propose: '#e2a17d', default: '#c0c8cb' } as const
export type ActivityKind = keyof typeof activityColors
export const chartPresets = { dusk: { mode: 'dark', background: '#121a24', water: '#182331', grid: '#28384a', major: '#435265', paper: '#1c2835', ink: '#eee9df', text: '#eee9df', muted: '#b0bac5', route: '#71879a', accent: '#d17a5c', index: '#e2a17d' } } as const
export type ChartPreset = keyof typeof chartPresets

/* Obsidian-style chart: monochrome grey nodes on near-black with faint edges.
   Folder colouring stays available as an opt-in variant in TideAtlas. */
export const graphPalette = {
  background: '#161616',
  node: '#a0a0a0',
  nodeLabel: '#ababab',
  edge: '#444444',
  edgeOpacity: 0.4,
} as const
export function presetFor(_value: string | undefined | null): ChartPreset { return DEFAULT_PRESET }
export function makeAppTheme(_preset: ChartPreset | (string & {})) {
  const c = chartPresets.dusk
  return createTheme({ palette: { mode: 'dark', primary: { main: c.accent }, secondary: { main: c.index }, background: { default: c.background, paper: c.paper }, text: { primary: c.text, secondary: c.muted }, error: { main: '#e18b75' }, warning: { main: c.index }, success: { main: '#8cb6c8' }, divider: '#435265' }, typography: { fontFamily: '"IBM Plex Sans", sans-serif', h1: { fontFamily: '"Newsreader", Georgia, serif', fontWeight: 500 }, h2: { fontFamily: '"Newsreader", Georgia, serif', fontWeight: 500 }, h3: { fontFamily: '"Newsreader", Georgia, serif', fontWeight: 500 }, overline: { fontFamily: '"IBM Plex Mono", monospace', letterSpacing: '.12em' } }, shape: { borderRadius: 5 }, components: {
    MuiButton: { defaultProps: { disableElevation: true }, styleOverrides: { root: { textTransform: 'none', borderRadius: 5, minHeight: 44, transition: 'background-color .18s, border-color .18s, color .18s' }, outlined: { borderColor: '#566578', '&:hover': { borderColor: c.accent, backgroundColor: 'rgba(209,122,92,.1)' } } } },
    MuiIconButton: { styleOverrides: { root: { borderRadius: 5, '&:hover': { backgroundColor: 'rgba(209,122,92,.12)' }, '&.Mui-focusVisible': { outline: `2px solid ${c.accent}`, outlineOffset: 2 } } } },
    MuiOutlinedInput: { styleOverrides: { root: { borderRadius: 5, '&:hover .MuiOutlinedInput-notchedOutline': { borderColor: c.accent }, '&.Mui-focused .MuiOutlinedInput-notchedOutline': { borderWidth: 1, borderColor: c.accent } }, notchedOutline: { borderColor: '#566578' } } },
    MuiChip: { styleOverrides: { root: { borderRadius: 5, border: '1px solid rgba(209,122,92,.3)' }, label: { fontWeight: 500 } } },
    MuiMenu: { styleOverrides: { paper: { border: '1px solid #435265', backgroundImage: 'none', boxShadow: '0 14px 36px #0008' } } },
    MuiDialog: { styleOverrides: { paper: { border: '1px solid #435265', backgroundImage: 'none', boxShadow: '0 24px 70px #0009' } } },
    MuiDialogTitle: { styleOverrides: { root: { fontFamily: '"Newsreader", Georgia, serif', color: c.text } } },
    MuiAlert: { styleOverrides: { root: { borderRadius: 5, border: '1px solid currentColor' }, standardSuccess: { backgroundColor: 'rgba(140,182,200,.1)' }, standardError: { backgroundColor: 'rgba(225,139,117,.1)' }, standardWarning: { backgroundColor: 'rgba(226,161,125,.1)' } } },
    MuiPaper: { styleOverrides: { root: { backgroundImage: 'none' } } },
  } })
}
