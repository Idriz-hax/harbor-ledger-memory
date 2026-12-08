import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import cytoscape, { Core, ElementDefinition } from 'cytoscape'
import {
  Alert,
  Box,
  Card,
  CardContent,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  CssBaseline,
  Divider,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  Grid,
  IconButton,
  InputLabel,
  ListItem,
  List,
  ListItemButton,
  ListItemText,
  MenuItem,
  Paper,
  Stack,
  Select,
  TextField,
  ThemeProvider,
  Typography,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
} from '@mui/material'
import useMediaQuery from '@mui/material/useMediaQuery'
import './styles.css'
import { ApprovalOutlined, HistoryOutlined, SettingsOutlined, Check, Close, Add, ExpandLess, ExpandMore, DeleteOutline, History, Refresh, CreateNewFolder, Edit, Save, Done, ClearAll, Cancel, ContentCopy, Visibility, VisibilityOff } from '@mui/icons-material'
import { DEFAULT_PRESET, makeAppTheme, presetFor, type ChartPreset } from './appTheme'
import { TideAtlas } from './TideAtlas'
import { ToastProvider } from './ToastProvider'
import { useToast } from './ToastProvider'
import { AppButton, AppCheckboxField, AppIconButton, AppSelect, AppTextField } from './components/ui/ModalControls'
import { UtilityDialog } from './components/ui/UtilityDialog'
import '@fontsource/newsreader/400.css'
import '@fontsource/newsreader/600.css'
import '@fontsource/ibm-plex-sans/400.css'
import '@fontsource/ibm-plex-sans/600.css'
import '@fontsource/ibm-plex-mono/400.css'

type Screen = 'graph' | 'approvals' | 'settings' | 'activity-history'
const RETURN_SCREEN_KEY = 'hlm_ui_return_screen'
const KEEPALIVE_MS = 25 * 60 * 1000
const SCREEN_META: Record<Screen, { label: string; icon: string; description: string }> = {
  graph: { label: 'Memory Chart', icon: '⌁', description: 'Explore linked notes and live memory routes' },
  approvals: { label: 'Approvals', icon: '✓', description: 'Review pending vault writes' },
  settings: { label: 'Settings', icon: '⌑', description: 'Configure access, tokens, and audit' },
  'activity-history': { label: 'Activity history', icon: '⌑', description: 'Review activity history' },
}
const UTILITY_SCREENS: Exclude<Screen, 'graph'>[] = ['approvals', 'activity-history', 'settings']
const SCREEN_ICONS: Record<Exclude<Screen, 'graph'>, typeof ApprovalOutlined> = { approvals: ApprovalOutlined, settings: SettingsOutlined, 'activity-history': HistoryOutlined }
export type Activity = { id: number; event_type: string; created_at: string; payload: Record<string, unknown> }
export const mergeActivityEvents = (history: Activity[], current: Activity[]) => {
  const currentIds = new Set(current.map(event => event.id))
  return [...history.filter(event => !currentIds.has(event.id)), ...current].slice(-80)
}
type Status = {
  indexed_notes: number; scan_runs: number; diagnostics: number; broken_links: number; ambiguous_links: number
  last_scan_status: string | null; last_scan_completed_at: string | null; effective_read_scope: string
}

export class APIError extends Error {
  readonly status: number
  constructor(status: number, message: string) { super(message); this.status = status }
}
/* Prefer the backend's `detail` field when the error body is JSON, so the UI
   never shows a raw payload string to the user. */
const errorDetail = (text: string) => {
  try { const parsed = JSON.parse(text) as { detail?: unknown }; if (parsed && typeof parsed.detail === 'string') return parsed.detail } catch { /* plain-text body */ }
  return text
}
export const readCookie = (name: string): string | null => {
  if (typeof document === 'undefined') return null
  const prefix = `${encodeURIComponent(name)}=`
  const entry = document.cookie.split(';').map(cookie => cookie.trim()).find(cookie => cookie.startsWith(prefix))
  if (!entry) return null
  const value = entry.slice(prefix.length)
  try { return decodeURIComponent(value) } catch { return value }
}
export const api = async <T,>(url: string, init?: RequestInit) => {
  const method = (init?.method ?? 'GET').toUpperCase()
  const sameOrigin = typeof window !== 'undefined' && new URL(url, window.location.href).origin === window.location.origin
  const csrf = ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method) && sameOrigin ? readCookie('hlm_ui_csrf') : null
  const requestInit = csrf ? {
    ...init,
    headers: init?.headers instanceof Headers
      ? new Headers([...init.headers, ['X-HLM-CSRF', csrf]])
      : Array.isArray(init?.headers)
        ? [...init.headers, ['X-HLM-CSRF', csrf] as [string, string]]
        : { ...(init?.headers as Record<string, string> | undefined), 'X-HLM-CSRF': csrf },
  } : init
  const response = await fetch(url, requestInit)
  if (!response.ok) {
    const text = await response.text().catch(() => '')
    if (response.status === 401 && typeof window !== 'undefined') window.dispatchEvent(new Event('hlm-ui-session-expired'))
    throw new APIError(response.status, errorDetail(text) || response.statusText)
  }
  return response.json() as Promise<T>
}
export type TokenRule = { path: string; access: string }
export type TokenSummary = { name: string; rules: TokenRule[]; admin: boolean; approve_own_proposals: boolean; created_at: string; revoked_at?: string | null; agent_principal?: string | null }
/* Short, scannable rule summary for a token list row: only the rules that
   deviate from the default read are named. */
const RULE_SUMMARY_LABEL: Record<string, string> = { none: 'none', 'propose-write': 'propose', 'auto-write': 'write' }
export const ruleSummary = (rules: TokenRule[] | null | undefined): string => {
  const special = (rules ?? []).filter(rule => rule && rule.access && rule.access !== 'read')
  if (special.length === 0) return 'read-only'
  return special.map(rule => `${rule.path === '.' ? 'vault' : rule.path}: ${RULE_SUMMARY_LABEL[rule.access] ?? rule.access}`).join(' · ')
}
const tokenNameSuggestion = () => `agent-${new Date().toISOString().slice(0, 10)}`
const formatCreated = (stamp: string) => {
  const date = new Date(stamp)
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' })
}
const timeAgo = (stamp: string) => { const seconds = Math.max(0, (Date.now() - new Date(stamp).getTime()) / 1000); if (seconds < 60) return `${Math.round(seconds)}s ago`; if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`; return `${Math.round(seconds / 3600)}h ago` }
const label = (value: string) => value.replaceAll('_', ' ')
const prefersReducedMotion = () => typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

type TokenEditorProps = {
  open: boolean
  mode: 'create' | 'edit'
  tokenName: string
  principal: string
  principalBound: boolean
  onPrincipalChange: (value: string) => void
  rules: TokenRule[]
  folders: string[]
  admin: boolean
  approveOwn: boolean
  busy: boolean
  error: string
  created: { name: string; token: string } | null
  revealed: boolean
  copied: boolean
  onClose: () => void
  onNameChange: (name: string) => void
  onRulesChange: (rules: TokenRule[]) => void
  onAdminChange: (value: boolean) => void
  onApproveOwnChange: (value: boolean) => void
  onSubmit: () => void
  onReveal: () => void
  onCopy: () => void
}

type FolderNode = { path: string; name: string; children: FolderNode[] }

const buildFolderTree = (paths: string[]): FolderNode => {
  const root: FolderNode = { path: '.', name: 'vault root', children: [] }
  for (const path of [...new Set(paths.filter(path => path && path !== '.'))]) {
    const parts = path.split('/').filter(Boolean)
    let children = root.children
    parts.forEach((part, index) => {
      const key = parts.slice(0, index + 1).join('/')
      const existing = children.find(node => node.path === key)
      if (existing) children = existing.children
      else {
        const node = { path: key, name: part, children: [] }
        children.push(node)
        children = node.children
      }
    })
  }
  const sort = (node: FolderNode) => { node.children.sort((a, b) => a.name.localeCompare(b.name)); node.children.forEach(sort) }
  sort(root)
  return root
}

function FolderPermissionTree({ folders, rules, onChange }: { folders: string[]; rules: TokenRule[]; onChange: (rules: TokenRule[]) => void }) {
  const [expanded, setExpanded] = useState(new Set(['.']))
  const [filter, setFilter] = useState('')
  const tree = useMemo(() => buildFolderTree(folders), [folders])
  const allPaths = (nodes: FolderNode[]): string[] => nodes.flatMap(node => [node.path, ...allPaths(node.children)])
  const ruleFor = (path: string) => rules.filter(rule => rule.path === '.' || path === rule.path || path.startsWith(`${rule.path}/`)).sort((a, b) => b.path.length - a.path.length)[0]
  const explicit = (path: string) => rules.find(rule => rule.path === path)
  const setAccess = (path: string, access: string) => onChange([...rules.filter(rule => rule.path !== path), { path, access }])
  const removeAccess = (path: string) => onChange(rules.filter(rule => rule.path !== path))
  const query = filter.trim().toLowerCase()

  const item = (node: FolderNode, depth: number): React.ReactNode => {
    const matches = !query || node.path.toLowerCase().includes(query) || allPaths(node.children).some(path => path.toLowerCase().includes(query))
    if (!matches && node.path !== '.') return null
    const isExpanded = expanded.has(node.path) || Boolean(query)
    const inherited = ruleFor(node.path)
    const own = explicit(node.path)
    const displayPath = node.path === '.' ? 'vault root' : node.path
    return <Box key={node.path} sx={{ pl: { xs: depth * 1, sm: depth * 1.5 } }}>
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, py: 0.75, flexWrap: 'wrap' }}>
        {node.children.length > 0 ? <AppIconButton label={`${isExpanded ? 'Collapse' : 'Expand'} ${displayPath}`} icon={isExpanded ? <ExpandLess /> : <ExpandMore />} onClick={() => setExpanded(previous => { const next = new Set(previous); next.has(node.path) ? next.delete(node.path) : next.add(node.path); return next })} /> : <Box sx={{ width: 44 }} />}
        <Box sx={{ flex: '1 1 150px', minWidth: 0 }}>
          <Typography variant="body2" sx={{ fontFamily: '"IBM Plex Mono", monospace', overflowWrap: 'anywhere' }}>{displayPath}</Typography>
          <Typography variant="caption" color="text.secondary">{own ? `explicit ${own.access}` : inherited ? `inherited from ${inherited.path === '.' ? 'vault root' : inherited.path}` : 'default read'}</Typography>
        </Box>
        <Chip size="small" variant={own ? 'filled' : 'outlined'} label={`${own ? 'override' : 'effective'} · ${inherited?.access ?? 'read'}`} />
        <AppSelect native size="small" value={inherited?.access ?? 'read'} onChange={event => setAccess(node.path, String(event.target.value))} inputProps={{ 'aria-label': `Permission for ${displayPath}` }} sx={{ minWidth: { xs: 125, sm: 150 } }}>
          <option value="read">read only</option><option value="propose-write">ask to write</option><option value="auto-write">allow writes</option><option value="none">no access</option>
        </AppSelect>
        {own && <AppButton size="small" color="error" onClick={() => removeAccess(node.path)}>Remove override</AppButton>}
      </Box>
      {isExpanded && node.children.map(child => item(child, depth + 1))}
    </Box>
  }

  return <Box sx={{ display: 'grid', gap: 1.5 }}>
    <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap' }}>
      <AppTextField label="Filter folders" value={filter} onChange={event => setFilter(event.target.value)} inputProps={{ 'aria-label': 'Filter vault folders' }} sx={{ flex: '1 1 220px' }} />
      <Box className="utility-action-bar" role="toolbar" aria-label="Folder tree actions"><AppIconButton label="Expand all folders" icon={<ExpandMore />} onClick={() => setExpanded(new Set(allPaths(tree.children).concat('.')))} /><AppIconButton label="Collapse all folders" icon={<ExpandLess />} onClick={() => setExpanded(new Set(['.']))} /></Box>
    </Box>
    <Typography variant="body2" color="text.secondary">Set an explicit override on any folder. Unlisted folders use the nearest inherited access.</Typography>
    <Box sx={{ maxHeight: { xs: 360, sm: 440 }, overflow: 'auto' }}>{item(tree, 0)}</Box>
  </Box>
}

function TokenEditor({ open, mode, tokenName, principal, principalBound, onPrincipalChange, rules, folders, admin, approveOwn, busy, error, created, revealed, copied, onClose, onNameChange, onRulesChange, onAdminChange, onApproveOwnChange, onSubmit, onReveal, onCopy }: TokenEditorProps) {
  return <UtilityDialog open={open} onClose={busy ? undefined : onClose} fullWidth maxWidth="sm" titleId="token-editor-title" title={mode === 'create' ? 'Generate token' : `Edit token ${tokenName}`} actions={!created ? <Box className="utility-action-bar" role="toolbar" aria-label="Token editor actions"><AppButton onClick={onClose} disabled={busy}>{mode === 'edit' ? `Close editor for ${tokenName}` : 'Cancel'}</AppButton><AppButton variant="contained" onClick={onSubmit} disabled={busy} aria-busy={busy}>{busy ? (mode === 'create' ? 'Generating…' : 'Saving…') : mode === 'create' ? 'Generate token' : `Save token ${tokenName}`}</AppButton></Box> : <Box className="utility-action-bar" role="toolbar" aria-label="Token editor actions"><AppButton onClick={onClose}>Done</AppButton></Box>}>
      {created ? <Box sx={{ display: 'grid', gap: 2 }}>
        <Alert severity="success">Token created. The secret is shown only once.</Alert>
        <Box component="code" role="status" translate="no" sx={{ p: 1.5, border: 1, borderColor: 'divider', fontFamily: '"IBM Plex Mono", monospace', overflowWrap: 'anywhere' }}>{revealed ? created.token : '•'.repeat(Math.min(32, Math.max(16, created.token.length)))}</Box>
        <Box className="utility-action-bar" role="toolbar" aria-label="Token secret actions"><AppButton variant="contained" onClick={onCopy}>{copied ? 'Copied ✓' : 'Copy token'}</AppButton><AppButton variant="outlined" onClick={onReveal}>{revealed ? 'Hide token' : 'Reveal token'}</AppButton></Box>
      </Box> : <Box sx={{ display: 'grid', gap: 2 }}>
        <AppTextField autoFocus={mode === 'create'} id="token-name" label="Token name" name="token-name" autoComplete="off" value={tokenName} disabled={mode === 'edit'} onChange={e => onNameChange(e.target.value)} placeholder={`${tokenNameSuggestion()}…`} inputProps={{ spellCheck: false }} />
        <AppTextField label="Agent principal" value={principal} onChange={e => onPrincipalChange(e.target.value)} inputProps={{ readOnly: principalBound, spellCheck: false }} helperText={principalBound ? 'This binding cannot be changed or cleared. Revoke and create a new token instead.' : 'Optional; once assigned, this binding cannot be changed or cleared.'} />
        <Typography variant="caption" color="text.secondary">Private-memory access also depends on server configuration and folder ACLs.</Typography>
        <Box>
          <Typography component="div" variant="subtitle2" sx={{ mb: 1 }}>Folder permissions</Typography>
          <FolderPermissionTree folders={folders} rules={rules} onChange={onRulesChange} />
        </Box>
        <AppCheckboxField checked={admin} onChange={e => onAdminChange(e.target.checked)} label="Admin — can manage tokens" />
        <AppCheckboxField checked={approveOwn} onChange={e => onApproveOwnChange(e.target.checked)} label="Approve own proposals" />
        {error && <Alert severity="error" role="alert">{error}</Alert>}
      </Box>}
  </UtilityDialog>
}

/* --- App shell --- */
export function App() {
  const isMobileViewport = useMediaQuery('(max-width:700px)', { noSsr: true })
  const [publicGraphOnly, setPublicGraphOnly] = useState(false)
  const [uiModeLoaded, setUiModeLoaded] = useState(false)
  const [uiModeError, setUiModeError] = useState('')
  const [screen, setScreen] = useState<Screen>(() => {
    const saved = sessionStorage.getItem(RETURN_SCREEN_KEY)
    sessionStorage.removeItem(RETURN_SCREEN_KEY)
    return saved === 'approvals' || saved === 'settings' || saved === 'activity-history' ? saved : 'graph'
  })
  const [events, setEvents] = useState<Activity[]>([])
  const [connected, setConnected] = useState(false)
  const [error, setError] = useState('')
  /* The calm-neutral chart preset follows the vault's saved theme so the whole
     shell (not just the canvas) reflects the operator's choice. */
  const [preset, setPreset] = useState<ChartPreset>(DEFAULT_PRESET)
  const [pendingApprovals, setPendingApprovals] = useState(0)

  const loadUiMode = useCallback(() => {
    setUiModeLoaded(false)
    setUiModeError('')
    api<{ public_graph_only?: boolean }>('/api/v1/ui-mode').then(mode => {
      setPublicGraphOnly(mode.public_graph_only === true)
      if (mode.public_graph_only) setScreen('graph')
      setUiModeLoaded(true)
    }).catch(error => setUiModeError(error instanceof Error ? error.message : 'Unable to determine UI mode'))
  }, [])

  const refresh = useCallback(() => {
    if (publicGraphOnly) return
    api<Status>('/api/v1/status')
      .then(() => setError(''))
      .catch(e => setError(e.message))
    api<{ events?: Activity[] }>('/api/v1/activity?limit=40').then(r => setEvents(current => mergeActivityEvents(r.events ?? [], current))).catch(() => undefined)
  }, [publicGraphOnly])

  useEffect(() => { loadUiMode() }, [loadUiMode])

  useEffect(() => { if (uiModeLoaded && !publicGraphOnly) refresh() }, [refresh, uiModeLoaded, publicGraphOnly])

  useEffect(() => {
    if (!uiModeLoaded || publicGraphOnly) return
    const renew = () => { api<Status>('/api/v1/status').catch(e => setError(e instanceof Error ? e.message : 'status check failed')) }
    let timer: number | undefined
    const schedule = () => { if (document.visibilityState === 'visible') timer = window.setInterval(renew, KEEPALIVE_MS) }
    const visibility = () => {
      if (timer !== undefined) window.clearInterval(timer)
      timer = undefined
      if (document.visibilityState === 'visible') { renew(); schedule() }
    }
    schedule()
    document.addEventListener('visibilitychange', visibility)
    return () => { if (timer !== undefined) window.clearInterval(timer); document.removeEventListener('visibilitychange', visibility) }
  }, [uiModeLoaded, publicGraphOnly])

  useEffect(() => {
    if (!uiModeLoaded || publicGraphOnly) return
    const expired = () => { sessionStorage.setItem(RETURN_SCREEN_KEY, screen); window.location.assign('/login') }
    window.addEventListener('hlm-ui-session-expired', expired)
    return () => window.removeEventListener('hlm-ui-session-expired', expired)
  }, [screen, uiModeLoaded, publicGraphOnly])

  useEffect(() => {
    if (!uiModeLoaded || publicGraphOnly) return
    api<{ theme?: { preset?: string } }>('/api/v1/settings')
      .then(r => setPreset(presetFor(r?.theme?.preset)))
      .catch(() => undefined)
  }, [uiModeLoaded, publicGraphOnly])

  const refreshPendingApprovals = useCallback(() => {
    if (publicGraphOnly) return
    api<{ proposals: WriteProposal[] }>('/api/v1/writes')
      .then(r => setPendingApprovals((r.proposals ?? []).filter(proposal => proposal.status === 'pending').length))
      .catch(() => undefined)
  }, [publicGraphOnly])

  useEffect(() => { if (uiModeLoaded && !publicGraphOnly) refreshPendingApprovals() }, [refreshPendingApprovals, uiModeLoaded, publicGraphOnly])

  useEffect(() => {
    if (!uiModeLoaded || publicGraphOnly) return
    const stream = new EventSource('/api/v1/activity/stream')
    stream.onopen = () => setConnected(true)
    stream.onerror = () => setConnected(false)
    stream.addEventListener('activity', e => {
      const next = JSON.parse((e as MessageEvent).data) as Activity
      setEvents(old => [...old.filter(item => item.id !== next.id), next].slice(-80))
    })
    return () => stream.close()
  }, [uiModeLoaded, publicGraphOnly])

  return (
    <ThemeProvider theme={makeAppTheme(preset)}>
      <ToastProvider><CssBaseline />
      {!uiModeLoaded ? <Box component="main" role={uiModeError ? undefined : 'status'} aria-live="polite" sx={{ minHeight: '100vh', display: 'grid', placeItems: 'center', p: 3 }}>
        {uiModeError
          ? <Alert severity="error" role="alert" action={<Button color="inherit" onClick={loadUiMode}>Retry</Button>}>Unable to load the application mode. {uiModeError}</Alert>
          : <Typography color="text.secondary">Loading application…</Typography>}
      </Box> :
      <Box className="workspace-frame">
         <Box component="aside" className="app-sidebar">
          <Box className="app-brand">
            <Box component="span" aria-hidden className="app-brand-mark"><svg viewBox="0 0 32 32"><path d="M7 23h18M10 19V9h12v10M16 9V5m-5 4h10M8 26h16" /></svg></Box>
            <Box>
              <Typography className="app-brand-name">HARBOR LEDGER</Typography>
              <Typography variant="caption" color="text.secondary" className="app-brand-caption">MEMORY SERVICE</Typography>
            </Box>
          </Box>
          {!publicGraphOnly && <nav className="app-primary-nav" aria-label="Utility pages">
            <List disablePadding>
              {UTILITY_SCREENS.map(item => (
                <ListItem key={item} disablePadding className="app-nav-item">
                  <ListItemButton
                    selected={screen === item}
                    onClick={() => setScreen(item)}
                    aria-label={`${SCREEN_META[item].label} — ${SCREEN_META[item].description}`}
                    aria-current={screen === item ? 'page' : undefined}
                    title={SCREEN_META[item].label}
                    className="app-nav-link"
                  >
                    <ListItemText primary={<Box component="span" className="app-nav-icon" sx={{ position: 'relative', display: 'inline-flex' }} aria-hidden="true">{React.createElement(SCREEN_ICONS[item])}{item === 'approvals' && pendingApprovals > 0 && <Chip size="small" color="secondary" label={pendingApprovals} aria-label={`${pendingApprovals} pending approvals`} sx={{ height: 18, minWidth: 18, position: 'absolute', top: -10, right: -12, fontSize: 10 }} />}</Box>} primaryTypographyProps={{ component: 'div', variant: 'subtitle2', fontWeight: 600 }} />
                  </ListItemButton>
                </ListItem>
              ))}
            </List>
           </nav>}
          {!publicGraphOnly && <Box className="app-connection" role="status" aria-label={connected ? 'Activity stream connected' : 'Reconnecting to activity stream'}>
            <Box component="span" aria-hidden sx={{ width: 8, height: 8, borderRadius: '50%', bgcolor: connected ? 'success.main' : 'error.main', display: 'inline-block', flexShrink: 0 }} />
          </Box>}
        </Box>
        <Box component="main" className="app-main">
          {error && screen === 'graph' && <Alert severity="error">{error}</Alert>}
          {uiModeLoaded && <TideAtlas events={events} onRefresh={refresh} publicGraphOnly={publicGraphOnly} />}
          {!publicGraphOnly && <UtilityDialog open={screen !== 'graph'} onClose={() => setScreen('graph')} fullWidth maxWidth="lg" fullScreen={isMobileViewport} titleId="workspace-dialog-title" titleComponent="h1" titleClassName="workspace-dialog-title utility-modal-title" title={SCREEN_META[screen === 'graph' ? 'settings' : screen].label} titleActions={<AppIconButton label="Close" onClick={() => setScreen('graph')} icon={<span aria-hidden>×</span>} />} PaperProps={{ className: `utility-modal utility-modal-${screen}` }}>
                {error && <Alert severity="error">{error}</Alert>}
               {screen === 'approvals' && <Approvals onPendingCountChange={setPendingApprovals} />}
                {(screen === 'settings' || screen === 'activity-history') && <Settings history={screen === 'activity-history'} />}
          </UtilityDialog>}
        </Box>
      </Box>
      }
      </ToastProvider>
    </ThemeProvider>
  )
}

/* --- Graph screen --- */

type GraphNodeData = { path: string; title: string; isolated: boolean }
type GraphEdgeData = { id: string; source: string; target: string; edge_type: string; explicit: boolean }
type GraphSnapshot = { nodes: GraphNodeData[]; edges: GraphEdgeData[]; generation: string | number }
type PathSegment = { source: string; target: string; edge_type?: string; traversal_direction?: 'forward' | 'backward' }
type GraphPhase = 'loading' | 'ready' | 'error'
type AnyCollection = ReturnType<Core['elements']>
type PulseRouteSegment = { edge: AnyCollection; className: string; reverse: boolean; departure: AnyCollection; arrival: AnyCollection; transitClass: string }
type GraphPulse = { cancelled: boolean; motionDisabled: boolean; route: PulseRouteSegment[]; terminal: AnyCollection | null; nodeClass?: string; nodeEles: AnyCollection | null; edgeEles: AnyCollection | null; cleanupTimer: number | null }

/* Live trails advance one real graph edge at a time, then briefly mark the
   destination before returning every element to its ordinary category colour. */
export const PULSE_MS = 260
export const TRAIL_HOLD_MS = 2500

/* Activity event type → cytoscape node class (approved dark palette). */
const ACTIVITY_NODE_CLASS: Record<string, string> = {
  query: 'query-active',
  scan: 'scan-active',
  'vault.mutation.requested': 'proposal-active',
  config: 'proposal-active',
  'vault.mutation.applied': 'write-active',
  'vault.mutation.reconciled': 'write-active',
}
/* Events that change the vault topology — refetch the graph snapshot. */
const REFRESH_EVENT_TYPES = new Set(['scan', 'vault.mutation.applied', 'vault.mutation.reconciled'])
const NODE_ACTIVITY_CLASSES = [...new Set(Object.values(ACTIVITY_NODE_CLASS))].join(' ')
/* A compact, colour-blind-friendly family: folders differ clearly, while live
   activity keeps the brighter semantic colours (read/index/propose/write). */
const FOLDER_PALETTE = ['#38d6c0', '#2fa99f', '#75cfc1', '#f2b84b', '#d99a36', '#9ce8dc']
const FLOW_FOLDER_CLASSES = FOLDER_PALETTE.map((_, index) => `flow-folder-${index}`).join(' ')
const TRANSIT_NODE_CLASSES = FOLDER_PALETTE.map((_, index) => `transit-folder-${index}`).join(' ')
const FLOW_EDGE_CLASSES = `path-active flow-query flow-scan flow-proposal flow-write flow-reverse ${FLOW_FOLDER_CLASSES}`
const EDGE_VISUAL_PRIORITY: Record<string, number> = { links_to: 3, parent_of: 2, contains: 1 }
/* New placement engine: do not reuse coordinates saved by earlier layouts. */
const GRAPH_LAYOUT_KEY = 'neural-memory.graph-layout.v12'
type GraphLayoutState = { positions: Record<string, { x: number; y: number }>; pinned: string[] }

const readGraphLayout = (): GraphLayoutState => {
  try {
    const parsed = JSON.parse(localStorage.getItem(GRAPH_LAYOUT_KEY) || '{}') as Partial<GraphLayoutState>
    return { positions: parsed.positions ?? {}, pinned: parsed.pinned ?? [] }
  } catch { return { positions: {}, pinned: [] } }
}
const writeGraphLayout = (layout: GraphLayoutState) => {
  try { localStorage.setItem(GRAPH_LAYOUT_KEY, JSON.stringify(layout)); return true } catch { /* Storage is optional. */ return false }
}

const stringList = (value: unknown): string[] => (Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : [])
const pathSegments = (value: unknown): PathSegment[] =>
  Array.isArray(value) ? value.filter((s): s is PathSegment => !!s && typeof s === 'object' && typeof (s as PathSegment).source === 'string' && typeof (s as PathSegment).target === 'string') : []
type Position = { x: number; y: number }
type GroupGas = { id: string; color: string; path: string }
const side = (a: Position, b: Position, c: Position) => (b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x)
const segmentsIntersect = (a: Position, b: Position, c: Position, d: Position) =>
  Math.sign(side(a, b, c)) !== Math.sign(side(a, b, d)) && Math.sign(side(c, d, a)) !== Math.sign(side(c, d, b))
const pointSegmentDistance = (point: Position, start: Position, end: Position) => {
  const dx = end.x - start.x, dy = end.y - start.y
  const lengthSquared = dx * dx + dy * dy || 1
  const ratio = Math.max(0, Math.min(1, ((point.x - start.x) * dx + (point.y - start.y) * dy) / lengthSquared))
  return Math.hypot(point.x - (start.x + dx * ratio), point.y - (start.y + dy * ratio))
}
const convexHull = (points: Position[]) => {
  if (points.length < 3) return points
  const sorted = [...points].sort((a, b) => a.x - b.x || a.y - b.y)
  const build = (items: Position[]) => items.reduce<Position[]>((hull, point) => {
    while (hull.length > 1 && side(hull[hull.length - 2], hull[hull.length - 1], point) <= 0) hull.pop()
    hull.push(point)
    return hull
  }, [])

  const lower = build(sorted)
  const upper = build([...sorted].reverse())
  return [...lower.slice(0, -1), ...upper.slice(0, -1)]
}
const gasPath = (points: Position[]) => {
  if (!points.length) return ''
  const center = points.reduce((sum, point) => ({ x: sum.x + point.x / points.length, y: sum.y + point.y / points.length }), { x: 0, y: 0 })
  const hull = convexHull(points)
  const padded = (hull.length === 1 ? [0, 1, 2, 3].map(index => ({ x: center.x + Math.cos(index * Math.PI / 2) * 74, y: center.y + Math.sin(index * Math.PI / 2) * 74 })) : hull)
    .map(point => {
      const dx = point.x - center.x, dy = point.y - center.y
      const distance = Math.hypot(dx, dy) || 1
      const padding = 38
      return { x: point.x + dx / distance * padding, y: point.y + dy / distance * padding }
    })
  if (padded.length === 2) {
    const [a, b] = padded
    const dx = b.x - a.x, dy = b.y - a.y, length = Math.hypot(dx, dy) || 1
    const px = -dy / length * 62, py = dx / length * 62
    return `M ${a.x + px} ${a.y + py} Q ${center.x + px * 1.7} ${center.y + py * 1.7} ${b.x + px} ${b.y + py} Q ${center.x - px * 1.7} ${center.y - py * 1.7} ${a.x - px} ${a.y - py} Z`
  }
  const start = padded[0]
  let path = `M ${start.x} ${start.y}`
  padded.forEach((point, index) => {
    const next = padded[(index + 1) % padded.length]
    path += ` Q ${point.x} ${point.y} ${(point.x + next.x) / 2} ${(point.y + next.y) / 2}`
  })
  return `${path} Z`
}

export function Graph({ events, onRefresh }: { events: Activity[]; onRefresh?: () => void }) {
  const { notify } = useToast()
  const ref = useRef<HTMLDivElement>(null)
  const graphCardRef = useRef<HTMLDivElement>(null)
  const cy = useRef<Core | null>(null)
  const [scanning, setScanning] = useState(false)
  const [rescanError, setRescanError] = useState('')
  const [rescanSuccess, setRescanSuccess] = useState<{ notes: number; diagnostics: number } | null>(null)
  const [snapshot, setSnapshot] = useState<GraphSnapshot | null>(null)
  const [phase, setPhase] = useState<GraphPhase>('loading')
  const [graphError, setGraphError] = useState('')
  const [staleError, setStaleError] = useState('')
  const [selectedPath, setSelectedPath] = useState<string | null>(null)
  const [folderScope, setFolderScope] = useState('all')
  const [showDisconnected, setShowDisconnected] = useState(true)
  const [pinnedPaths, setPinnedPaths] = useState<Set<string>>(() => new Set(readGraphLayout().pinned))
  const [layoutNotice, setLayoutNotice] = useState('')
  const [layoutEpoch, setLayoutEpoch] = useState(0)
  const [groupGas, setGroupGas] = useState<GroupGas[]>([])
  const [auraViewport, setAuraViewport] = useState({ width: 1, height: 1 })
  const [isGraphFullscreen, setIsGraphFullscreen] = useState(false)
  const lastEventId = useRef<number | null>(null)
  /* Flow events that arrived before the cytoscape core existed. */
  const pendingEvents = useRef<Activity[]>([])
  /* Most recent flow event — replayed after rebuilds so refreshed nodes stay highlighted. */
  const lastFlowEvent = useRef<Activity | null>(null)
  const pulse = useRef<GraphPulse | null>(null)
  const alive = useRef(true)
  const unmounting = useRef(false)
  /* Monotonic fetch sequence: only the latest graph fetch may commit state,
     so out-of-order responses can never clobber a newer snapshot. */
  const loadSeq = useRef(0)
  /* Whether a snapshot has been committed during this mount. A refresh that fails
     before the first commit must surface as the visible initial-error state — a
     stale flag alone would hide behind phase='loading' with no snapshot to show. */
  const committed = useRef(false)

  useEffect(() => {
    alive.current = true
    unmounting.current = false
    return () => {
      unmounting.current = true
      alive.current = false
      const current = pulse.current
      if (current) {
        current.cancelled = true
        current.nodeEles?.stop().removeClass(NODE_ACTIVITY_CLASSES)
        current.edgeEles?.stop().removeClass(FLOW_EDGE_CLASSES)
        cy.current?.nodes().removeClass(TRANSIT_NODE_CLASSES)
        if (current.cleanupTimer !== null) window.clearTimeout(current.cleanupTimer)
      }
    }
  }, [])

  useEffect(() => {
    const media = window.matchMedia?.('(prefers-reduced-motion: reduce)')
    if (!media) return
    const stopPulse = () => {
      if (!media.matches) return
      const current = pulse.current
      if (!current) return
      current.motionDisabled = true
      current.nodeEles?.stop()
      current.edgeEles?.stop()
      const core = cy.current
      if (!core) return
      core.batch(() => current.route.forEach(segment => {
        if (segment.departure.length) segment.departure.addClass(segment.transitClass)
        segment.edge.addClass(segment.className)
        segment.arrival.addClass(segment.transitClass)
      }))
      if (current.terminal?.length && current.nodeClass) current.terminal.addClass(current.nodeClass)
      current.nodeEles = current.terminal
      current.edgeEles = core.edges().filter(edge => edge.hasClass('path-active'))
      if (current.cleanupTimer === null) current.cleanupTimer = window.setTimeout(() => {
        core.batch(() => {
          current.nodeEles?.removeClass(NODE_ACTIVITY_CLASSES)
          current.edgeEles?.removeClass(FLOW_EDGE_CLASSES)
          core.nodes().removeClass(TRANSIT_NODE_CLASSES)
        })
        if (pulse.current === current) pulse.current = null
      }, TRAIL_HOLD_MS)
    }
    if (media.addEventListener) media.addEventListener('change', stopPulse)
    else media.addListener?.(stopPulse)
    stopPulse()
    return () => {
      if (media.removeEventListener) media.removeEventListener('change', stopPulse)
      else media.removeListener?.(stopPulse)
    }
  }, [])

  /* --- Snapshot loading (GET /api/v1/graph): initial loads model loading/error,
      background refresh failures leave the last snapshot visible as stale — unless
      no snapshot was ever committed, in which case a failed refresh is an initial
      error (visible + retryable) and not a hidden stale flag. --- */
  const loadGraph = useCallback((kind: 'initial' | 'refresh') => {
    const seq = ++loadSeq.current
    if (kind === 'initial') setPhase('loading')
    api<GraphSnapshot>('/api/v1/graph')
      .then(s => {
        if (!alive.current || seq !== loadSeq.current) return
        setSnapshot(s)
        committed.current = true
        setGraphError('')
        setStaleError('')
        setPhase('ready')
      })
      .catch(e => {
        if (!alive.current || seq !== loadSeq.current) return
        /* A refresh failure is only "stale data" when a snapshot is on screen;
           otherwise it is an initial failure and must be visible + retryable. */
        if (kind === 'refresh' && committed.current) setStaleError(e.message)
        else { setPhase('error'); setGraphError(e.message); setStaleError('') }
      })
  }, [])

  useEffect(() => { loadGraph('initial') }, [loadGraph])

  /* --- Live activity playback: traverse the real route in order, leave a
      brief trail, then illuminate only the terminal note. --- */
  const startPulse = useCallback((core: Core, route: PulseRouteSegment[], terminal: AnyCollection | null, nodeClass?: string) => {
    const prev = pulse.current
    if (prev) {
      prev.cancelled = true
      prev.nodeEles?.stop()
      prev.edgeEles?.stop()
      if (prev.cleanupTimer !== null) window.clearTimeout(prev.cleanupTimer)
    }
    const motionDuration = prefersReducedMotion() ? 0 : PULSE_MS
    const handle: GraphPulse = { cancelled: false, motionDisabled: motionDuration === 0, route, terminal, nodeClass, nodeEles: null, edgeEles: null, cleanupTimer: null }
    pulse.current = handle
    const finish = () => {
      if (handle.cancelled) return
      if (terminal?.length && nodeClass) {
        terminal.addClass(nodeClass)
        handle.nodeEles = terminal
      }
      handle.edgeEles = core.edges().filter(edge => edge.hasClass('path-active'))
      if (handle.cleanupTimer !== null) return
      handle.cleanupTimer = window.setTimeout(() => {
        if (handle.cancelled) return
        core.batch(() => {
          handle.nodeEles?.removeClass(NODE_ACTIVITY_CLASSES)
          handle.edgeEles?.removeClass(FLOW_EDGE_CLASSES)
          core.nodes().removeClass(TRANSIT_NODE_CLASSES)
        })
        if (pulse.current === handle) pulse.current = null
      }, TRAIL_HOLD_MS)
    }
    if (motionDuration === 0) {
      core.batch(() => route.forEach(segment => {
        if (!segment.edge.length) return
        if (segment.departure.length) segment.departure.addClass(segment.transitClass)
        segment.edge.addClass(segment.className)
        segment.arrival.addClass(segment.transitClass)
      }))
      finish()
      return
    }
    const step = (index: number) => {
      if (handle.cancelled) return
      if (handle.motionDisabled || prefersReducedMotion()) {
        core.batch(() => route.slice(index).forEach(segment => {
          if (segment.departure.length) segment.departure.addClass(segment.transitClass)
          segment.edge.addClass(segment.className)
          segment.arrival.addClass(segment.transitClass)
        }))
        finish()
        return
      }
      const segment = route[index]
      if (!segment) { finish(); return }
      if (index === 0) segment.departure.addClass(segment.transitClass)
      segment.edge.addClass(segment.className)
      handle.edgeEles = core.edges().filter(edge => edge.hasClass('path-active'))
      segment.edge.animate({
        style: { opacity: 1, 'line-dash-offset': segment.reverse ? -18 : 18 },
         duration: motionDuration,
        easing: 'ease-in-out',
        complete: () => { segment.arrival.addClass(segment.transitClass); step(index + 1) },
      })
    }
    step(0)
  }, [])

  /* --- Activity flows: apply graph_refs / graph_path classes on the live core --- */
  const applyActivity = useCallback((item: Activity) => {
    const core = cy.current
    if (!core) {
      /* Core not initialized yet — queue the event for replay at core init. */
      pendingEvents.current = [...pendingEvents.current.filter(e => e.id !== item.id), item].slice(-10)
      return
    }
    const nodeClass = ACTIVITY_NODE_CLASS[item.event_type]
    const nodePaths = stringList(item.payload.graph_refs)
    const segments = pathSegments(item.payload.graph_path)
    const route: Array<{ edge: AnyCollection; className: string; reverse: boolean; departure: AnyCollection; arrival: AnyCollection; transitClass: string }> = []
    core.batch(() => {
      core.nodes().removeClass(NODE_ACTIVITY_CLASSES)
      core.edges().removeClass(FLOW_EDGE_CLASSES)
      if (segments.length) {
        segments.forEach(seg => {
          const path = core.edges().filter(e => e.data('source') === seg.source && e.data('target') === seg.target && (!seg.edge_type || e.data('edge_type') === seg.edge_type))
          const source = core.getElementById(seg.source)
          const folderClass = FOLDER_PALETTE.findIndex((_, index) => source.hasClass(`folder-${index}`))
          const target = core.getElementById(seg.target)
          const reverse = seg.traversal_direction === 'backward'
          route.push({ edge: path, reverse, departure: source, arrival: target, transitClass: `transit-folder-${Math.max(0, folderClass)}`, className: `path-active flow-folder-${Math.max(0, folderClass)} flow-${item.event_type === 'vault.mutation.applied' || item.event_type === 'vault.mutation.reconciled' ? 'write' : item.event_type === 'vault.mutation.requested' || item.event_type === 'config' ? 'proposal' : item.event_type}${reverse ? ' flow-reverse' : ''}` })
        })
      }
    })
    const terminalPath = (segments.length ? segments[segments.length - 1].target : undefined) ?? (nodePaths.length ? nodePaths[nodePaths.length - 1] : undefined)
    startPulse(core, route.filter(segment => segment.edge.length > 0), terminalPath ? core.getElementById(terminalPath) : null, nodeClass)
  }, [startPulse])

  /* React to new activity events: highlight, and refresh after scans/applied writes. */
  useEffect(() => {
    const seen = lastEventId.current
    if (seen === null) {
      /* Baseline: do not reprocess the activity history fetched on mount. */
      lastEventId.current = events.reduce((max, e) => Math.max(max, e.id), 0)
      return
    }
    const fresh = events.filter(e => e.id > seen)
    if (fresh.length === 0) return
    lastEventId.current = Math.max(seen, ...fresh.map(e => e.id))
    fresh.forEach(e => {
      if (!ACTIVITY_NODE_CLASS[e.event_type] && pathSegments(e.payload.graph_path).length === 0) return
      lastFlowEvent.current = e
      applyActivity(e)
    })
    if (fresh.some(e => REFRESH_EVENT_TYPES.has(e.event_type))) loadGraph('refresh')
  }, [events, applyActivity, loadGraph])

  /* --- Build the cytoscape core from the API snapshot (rebuild only per generation) --- */
  const allNodes = snapshot?.nodes ?? []
  const folderOptions = useMemo(() => [...new Set(allNodes.map(node => node.path.split('/')[0]).filter(Boolean))].sort(), [allNodes])
  const scopedNodes = useMemo(() => folderScope === 'all' ? allNodes : allNodes.filter(node => node.path === folderScope || node.path.startsWith(`${folderScope}/`)), [allNodes, folderScope])
  const disconnectedCount = useMemo(() => scopedNodes.filter(node => node.isolated).length, [scopedNodes])
  /* A handful of standalone notes are useful context; a large disconnected
     set becomes visual noise, so only collapse it once it is substantial. */
  const hideDisconnected = !showDisconnected && disconnectedCount >= 8
  const visibleNodes = useMemo(() => hideDisconnected ? scopedNodes.filter(node => !node.isolated) : scopedNodes, [hideDisconnected, scopedNodes])
  const visibleNodePaths = useMemo(() => new Set(visibleNodes.map(node => node.path)), [visibleNodes])
  const visibleEdges = useMemo(() => {
    /* The API retains parallel structural semantics for memory traversal. The
       canvas renders one strongest relationship per pair so it never draws a
       shadow duplicate over the same string. */
    const strongest = new Map<string, GraphEdgeData>()
    ;(snapshot?.edges ?? []).forEach(edge => {
      if (!visibleNodePaths.has(edge.source) || !visibleNodePaths.has(edge.target)) return
      const pair = [edge.source, edge.target].sort().join('\u0000')
      const current = strongest.get(pair)
      if (!current || (EDGE_VISUAL_PRIORITY[edge.edge_type] ?? 0) > (EDGE_VISUAL_PRIORITY[current.edge_type] ?? 0)) strongest.set(pair, edge)
    })
    return [...strongest.values()]
  }, [snapshot, visibleNodePaths])
  const nodeDegree = useMemo(() => {
    const degrees = new Map<string, number>()
    visibleEdges.forEach(edge => {
      degrees.set(edge.source, (degrees.get(edge.source) ?? 0) + 1)
      degrees.set(edge.target, (degrees.get(edge.target) ?? 0) + 1)
    })
    return degrees
  }, [visibleEdges])
  const folderIndex = useMemo(() => new Map(folderOptions.map((folder, index) => [folder, index])), [folderOptions])
  const generation = `${snapshot?.generation ?? ''}:${folderScope}:${showDisconnected}:${layoutEpoch}`
  useEffect(() => {
    const container = ref.current
    if (!container || !snapshot || !snapshot.generation) return
    if (visibleNodes.length === 0) return
    const savedLayout = readGraphLayout()
    /* A partial preset creates the artificial baseline visible in the old map:
       only reuse a saved layout when every visible note has a coordinate. */
    const hasCompleteSavedLayout = visibleNodes.every(node => savedLayout.positions[node.path])
    const shouldReuseSavedLayout = folderScope === 'all' && hasCompleteSavedLayout
    /* Every note lands near an already placed note. This gives the map an
       organic, mixed field without folder grids, gravity wells, or far islands. */
    const seedPositions = new Map<string, { x: number; y: number }>()
    const folderPositions = new Map<string, Array<{ x: number; y: number }>>()
    const neighbours = new Map<string, string[]>()
    visibleEdges.forEach(edge => {
      neighbours.set(edge.source, [...(neighbours.get(edge.source) ?? []), edge.target])
      neighbours.set(edge.target, [...(neighbours.get(edge.target) ?? []), edge.source])
    })
    const placementOrder = [...visibleNodes].sort((a, b) => (nodeDegree.get(b.path) ?? 0) - (nodeDegree.get(a.path) ?? 0))
    placementOrder.forEach((node, index) => {
      const folder = node.path.split('/')[0]
      if (index === 0) {
        const origin = { x: 0, y: 0 }
        seedPositions.set(node.path, origin)
        folderPositions.set(folder, [origin])
        return
      }
      const linkedPaths = (neighbours.get(node.path) ?? []).filter(path => seedPositions.has(path))
      const linked = linkedPaths.map(path => seedPositions.get(path)).filter((point): point is Position => !!point)
      const placed = [...seedPositions.values()]
      const sameFolder = folderPositions.get(folder) ?? []
      const anchors = sameFolder.length ? sameFolder : linked.length ? linked : placed
      const anchor = anchors[Math.floor(Math.random() * anchors.length)]
      const existingEdges = visibleEdges.filter(edge => seedPositions.has(edge.source) && seedPositions.has(edge.target))
      let position = anchor, lowestPenalty = Number.POSITIVE_INFINITY
      for (let attempt = 0; attempt < 24; attempt++) {
        const angle = Math.random() * Math.PI * 2
        const distance = 135 + Math.random() * 165
        const candidate = { x: anchor.x + Math.cos(angle) * distance, y: anchor.y + Math.sin(angle) * distance }
        if (!placed.every(point => Math.hypot(point.x - candidate.x, point.y - candidate.y) > 72)) continue
        const crossings = linkedPaths.reduce((total, targetPath) => {
          const target = seedPositions.get(targetPath)!
          return total + existingEdges.filter(edge => edge.source !== targetPath && edge.target !== targetPath && segmentsIntersect(candidate, target, seedPositions.get(edge.source)!, seedPositions.get(edge.target)!)).length
        }, 0)
        const foreignLinkClearance = existingEdges.filter(edge => {
          const sourceFolder = edge.source.split('/')[0], targetFolder = edge.target.split('/')[0]
          return sourceFolder !== folder && targetFolder !== folder && pointSegmentDistance(candidate, seedPositions.get(edge.source)!, seedPositions.get(edge.target)!) < 56
        }).length
        const penalty = crossings * 10 + foreignLinkClearance
        if (penalty < lowestPenalty) { position = candidate; lowestPenalty = penalty }
        if (penalty === 0) break
      }
      seedPositions.set(node.path, position)
      folderPositions.set(folder, [...sameFolder, position])
    })

    /* Settle the initial scatter as a small force field. Links retain an
       easy-to-read length, every star gets personal space, and folder affinity
       only stops a folder from drifting apart — it never packs it into a ball. */
    const edgePairs = visibleEdges.map(edge => ({ source: edge.source, target: edge.target, rest: edge.edge_type === 'links_to' ? 190 : 164 }))
    for (let iteration = 0; iteration < 96; iteration++) {
      const forces = new Map<string, Position>(placementOrder.map(node => [node.path, { x: 0, y: 0 }]))
      for (let left = 0; left < placementOrder.length; left++) {
        const a = placementOrder[left], aPosition = seedPositions.get(a.path)!
        for (let right = left + 1; right < placementOrder.length; right++) {
          const b = placementOrder[right], bPosition = seedPositions.get(b.path)!
          let dx = bPosition.x - aPosition.x, dy = bPosition.y - aPosition.y
          let distance = Math.hypot(dx, dy)
          if (distance > 188) continue
          if (distance < 0.01) { dx = Math.random() - .5; dy = Math.random() - .5; distance = Math.hypot(dx, dy) }
          const strength = Math.pow((188 - distance) / 188, 2) * 8.5
          const aForce = forces.get(a.path)!, bForce = forces.get(b.path)!
          aForce.x -= dx / distance * strength; aForce.y -= dy / distance * strength
          bForce.x += dx / distance * strength; bForce.y += dy / distance * strength
        }
      }
      edgePairs.forEach(({ source, target, rest }) => {
        const a = seedPositions.get(source), b = seedPositions.get(target)
        if (!a || !b) return
        const dx = b.x - a.x, dy = b.y - a.y, distance = Math.hypot(dx, dy) || 1
        const strength = Math.max(-10, Math.min(10, (distance - rest) * .075))
        const aForce = forces.get(source)!, bForce = forces.get(target)!
        aForce.x += dx / distance * strength; aForce.y += dy / distance * strength
        bForce.x -= dx / distance * strength; bForce.y -= dy / distance * strength
      })
      folderPositions.forEach((_, folder) => {
        const members = placementOrder.filter(node => node.path.split('/')[0] === folder)
        if (members.length < 2) return
        const center = members.reduce((sum, node) => {
          const point = seedPositions.get(node.path)!
          return { x: sum.x + point.x / members.length, y: sum.y + point.y / members.length }
        }, { x: 0, y: 0 })
        members.forEach(node => {
          const point = seedPositions.get(node.path)!, dx = center.x - point.x, dy = center.y - point.y
          const distance = Math.hypot(dx, dy) || 1
          if (distance < 440) return
          const force = forces.get(node.path)!
          force.x += dx / distance * Math.min(2.1, (distance - 440) * .009)
          force.y += dy / distance * Math.min(2.1, (distance - 440) * .009)
        })
      })
      placementOrder.forEach(node => {
        const point = seedPositions.get(node.path)!, force = forces.get(node.path)!
        const magnitude = Math.hypot(force.x, force.y) || 1
        const step = Math.min(11, magnitude)
        seedPositions.set(node.path, { x: point.x + force.x / magnitude * step, y: point.y + force.y / magnitude * step })
      })
    }

    /* Map API nodes (including isolates) and API edges directly — no generated topology. */
    const elements: ElementDefinition[] = [
      ...visibleNodes.map(n => {
        const segments = n.path.split('/')
        const isIndex = segments[segments.length - 1]?.toLowerCase() === 'index.md'
        return {
          data: {
            id: n.path,
            label: n.title || segments[segments.length - 1]?.replace(/\.md$/, '') || n.path,
            folder: segments[0],
            isolated: n.isolated,
            degree: nodeDegree.get(n.path) ?? 0,
          },
          position: shouldReuseSavedLayout ? savedLayout.positions[n.path] : seedPositions.get(n.path),
          classes: [
            `folder-${folderIndex.get(segments[0]) ?? 0}`,
            isIndex ? 'index-node' : 'note-node',
            isIndex && segments.length <= 2 ? 'root-index' : '',
            (nodeDegree.get(n.path) ?? 0) >= 5 ? 'hub-node' : '',
            pinnedPaths.has(n.path) ? 'pinned' : '',
          ].filter(Boolean).join(' '),
        }
      }),
      ...visibleEdges.map(e => ({
        data: { id: e.id, source: e.source, target: e.target, edge_type: e.edge_type, explicit: e.explicit },
      })),
    ]

    cy.current = cytoscape({
      container,
      elements,
      style: [
        {
          selector: 'node',
          style: {
            'shape': 'ellipse' as any,
            label: 'data(label)',
            'background-color': '#b8b8b8',
            color: '#dce9f0',
            'font-size': 10,
             'font-family': 'ui-sans-serif, sans-serif',
            'text-opacity': 0,
            'text-background-color': '#0b1117',
            'text-background-opacity': 0.9,
            'text-background-padding': 3,
            'text-background-shape': 'roundrectangle' as any,
            'text-margin-y': -14,
            'width': 'mapData(degree, 0, 18, 9, 20)',
            'height': 'mapData(degree, 0, 18, 9, 20)',
            'border-width': 1,
            'border-color': '#e5f5f3',
            'border-opacity': 0.72,
            'opacity': 0.94,
          },
        },
        ...folderOptions.map((folder, index) => ({ selector: `node.folder-${index}`, style: { 'background-color': FOLDER_PALETTE[index % FOLDER_PALETTE.length], 'border-color': '#e6fffa', 'border-width': 2 } as any })),
        { selector: 'node.index-node', style: { 'shape': 'diamond', 'width': 18, 'height': 18, 'border-width': 2, 'border-opacity': 0.95, 'text-opacity': 0, 'z-index': 100 } as any },
        { selector: 'node.root-index', style: { 'shape': 'hexagon', 'width': 25, 'height': 25, 'border-width': 2.5, 'text-opacity': 0.82, 'font-size': 8, 'font-weight': 600, 'text-margin-y': -22, 'text-background-opacity': 0.64 } as any },
        { selector: 'node.hub-node', style: { 'border-width': 2, 'border-opacity': 0.85 } as any },
        {
          selector: 'node[?isolated]',
          style: {
            'border-width': 1,
            'border-style': 'dashed' as any,
            'border-color': '#4a4d55',
            'opacity': 0.7,
          },
        },
        { selector: 'node.pinned', style: { 'border-width': 3, 'border-color': '#f2b84b' } as any },
        { selector: 'node.focused', style: { 'text-opacity': 1, 'font-size': 10, 'font-weight': 600, 'text-outline-width': 3, 'text-outline-color': '#0b1117', 'text-margin-y': -18, 'z-index': 9999 } as any },
        { selector: 'node.query-active', style: { 'background-color': '#59d9b1', 'border-width': 3, 'border-color': '#c9fff0', 'border-opacity': 1, 'opacity': 1 } as any },
        { selector: 'node.scan-active', style: { 'background-color': '#75cfc1', 'border-width': 3, 'border-color': '#d8fff7', 'border-opacity': 1, 'opacity': 1 } as any },
        { selector: 'node.proposal-active', style: { 'background-color': '#e0b35f', 'border-width': 3, 'border-color': '#f7dfaa', 'border-opacity': 1, 'opacity': 1 } as any },
        { selector: 'node.write-active', style: { 'background-color': '#d99a36', 'border-width': 3, 'border-color': '#f7dfaa', 'border-opacity': 1, 'opacity': 1 } as any },
        {
          selector: 'edge',
          style: {
            'curve-style': 'bezier',
            'line-cap': 'round',
            'width': 1,
            'line-color': '#829eaa',
            'target-arrow-color': '#829eaa',
            'target-arrow-shape': 'none',
            'opacity': 0.45,
          } as any,
        },
        { selector: 'edge[edge_type = "links_to"]', style: { 'width': 1.15, 'line-color': '#9ab7c1', 'target-arrow-color': '#9ab7c1', 'opacity': 0.6 } },
        { selector: 'edge[edge_type = "contains"]', style: { 'width': 1, 'line-style': 'dotted', 'line-color': '#7c9a91', 'target-arrow-shape': 'none', 'opacity': 0.62 } },
        { selector: 'edge.path-active', style: { 'width': 2.5, 'line-style': 'dashed', 'line-dash-pattern': [9, 7], 'line-color': '#59d9b1', 'target-arrow-color': '#59d9b1', 'target-arrow-shape': 'triangle', 'arrow-scale': 0.8, 'opacity': 1 } },
        { selector: 'edge.flow-scan', style: { 'line-color': '#75cfc1', 'target-arrow-color': '#75cfc1' } },
        { selector: 'edge.flow-proposal', style: { 'line-color': '#f2b84b', 'target-arrow-color': '#f2b84b' } },
        { selector: 'edge.flow-write', style: { 'line-color': '#d99a36', 'target-arrow-color': '#d99a36' } },
        { selector: 'edge.flow-reverse', style: { 'source-arrow-shape': 'triangle', 'source-arrow-color': '#59d9b1', 'target-arrow-shape': 'none' } },
        { selector: 'edge.flow-reverse.flow-scan', style: { 'source-arrow-color': '#75cfc1' } },
        { selector: 'edge.flow-reverse.flow-proposal', style: { 'source-arrow-color': '#f2b84b' } },
        { selector: 'edge.flow-reverse.flow-write', style: { 'source-arrow-color': '#d99a36' } },
        ...FOLDER_PALETTE.map((color, index) => ({ selector: `edge.flow-folder-${index}`, style: { 'line-color': color, 'target-arrow-color': color, 'source-arrow-color': color } })),
        ...FOLDER_PALETTE.map((color, index) => ({ selector: `node.transit-folder-${index}`, style: { 'border-width': 3, 'border-color': color, 'opacity': 1 } as any })),
      ],
      layout: { name: 'preset', fit: true, padding: shouldReuseSavedLayout ? 72 : 92 },
      minZoom: 0.3,
      maxZoom: 2,
    })

    const core = cy.current
    const syncAuras = () => {
      const container = ref.current
      const graphNodes = core.nodes() as any
      if (!container || typeof graphNodes.forEach !== 'function') return
      const viewport = { width: Math.max(1, container.clientWidth), height: Math.max(1, container.clientHeight) }
      setAuraViewport(current => current.width === viewport.width && current.height === viewport.height ? current : viewport)
      const groups = new Map<string, Position[]>()
      graphNodes.forEach((node: any) => {
        const folder = node.data('folder') as string
        const position = node.renderedPosition?.()
        if (!folder || !position) return
        groups.set(folder, [...(groups.get(folder) ?? []), position])
      })
      setGroupGas([...groups.entries()].filter(([, points]) => points.length > 1).map(([folder, points]) => {
        const index = folderIndex.get(folder) ?? 0
        return { id: `gas-${index}`, color: FOLDER_PALETTE[index % FOLDER_PALETTE.length], path: gasPath(points) }
      }))
    }
    core.on('layoutstop pan zoom dragfree', syncAuras)
    syncAuras()
    const auraTimer = window.setTimeout(syncAuras, 120)
    let lastDragPosition: { x: number; y: number } | null = null
    let activeDragNode: any | null = null
    let tensionFrame: number | null = null
    const springLengths = new Map<string, number>()
    const beginTension = (event: any) => {
      const node = event.target
      activeDragNode = node
      lastDragPosition = node.position()
      springLengths.clear()
      const remember = (edge: any) => {
        const source = edge.source().position(), target = edge.target().position()
        springLengths.set(edge.id(), Math.hypot(target.x - source.x, target.y - source.y))
      }
      node.connectedEdges?.().forEach(remember)
      node.neighborhood?.('node').connectedEdges?.().forEach(remember)
      if (tensionFrame === null) tensionFrame = window.requestAnimationFrame(runTension)
    }
    const runTension = () => {
      tensionFrame = null
      const node = activeDragNode
      if (!node) return
      const next = node.position()
      const previous = lastDragPosition
      lastDragPosition = next
      const dx = previous ? next.x - previous.x : 0, dy = previous ? next.y - previous.y : 0
      const affected = new Map<string, any>([[node.id(), node]])
      const move = (anchor: any, neighbour: any, edge: any, spring: number, carry: number) => {
        if (neighbour.id() === node.id() || neighbour.hasClass?.('pinned')) return
        const position = neighbour.position()
        const anchorPosition = anchor.position()
        const distanceX = position.x - anchorPosition.x, distanceY = position.y - anchorPosition.y
        const distance = Math.hypot(distanceX, distanceY) || 1
        const rest = springLengths.get(edge.id()) ?? distance
        /* A tensile spring only pulls when the link is stretched, then carries
           a little momentum so a whole connected constellation visibly follows. */
        const stretch = Math.max(0, Math.min(180, distance - rest))
        neighbour.position({
          x: position.x - distanceX / distance * stretch * spring + dx * carry,
          y: position.y - distanceY / distance * stretch * spring + dy * carry,
        })
        affected.set(neighbour.id(), neighbour)
      }
      const edges = node.connectedEdges?.()
      if (typeof edges?.forEach === 'function') core.batch(() => edges.forEach((edge: any) => {
          const neighbour = edge.source().id() === node.id() ? edge.target() : edge.source()
          move(node, neighbour, edge, 0.22, 0.18)
          const secondEdges = neighbour.connectedEdges?.()
          if (typeof secondEdges?.forEach !== 'function') return
          secondEdges.forEach((secondEdge: any) => {
            const second = secondEdge.source().id() === neighbour.id() ? secondEdge.target() : secondEdge.source()
            move(neighbour, second, secondEdge, 0.09, 0.045)
          })
        }))
      /* Keep the responsive physics local to the dragged constellation. Every
         nearby star gets a tiny shove instead of allowing two nodes to occupy
         the same visual space; nothing runs while the map is idle. */
      core.batch(() => affected.forEach(anchor => {
        const anchorPosition = anchor.position()
        core.nodes().forEach((other: any) => {
          if (other.id() === anchor.id() || other.id() === node.id() || other.hasClass?.('pinned')) return
          const position = other.position()
          let distanceX = position.x - anchorPosition.x, distanceY = position.y - anchorPosition.y
          let distance = Math.hypot(distanceX, distanceY)
          if (distance >= 42) return
          if (distance < .01) { distanceX = Math.random() - .5; distanceY = Math.random() - .5; distance = Math.hypot(distanceX, distanceY) }
          const nudge = Math.min(2.4, (42 - distance) * .14)
          other.position({ x: position.x + distanceX / distance * nudge, y: position.y + distanceY / distance * nudge })
        })
      }))
      tensionFrame = window.requestAnimationFrame(runTension)
    }
    const endTension = () => {
      activeDragNode = null
      if (tensionFrame !== null) window.cancelAnimationFrame(tensionFrame)
      tensionFrame = null
      lastDragPosition = null
      springLengths.clear()
      syncAuras()
    }
    core.on('grab', 'node', beginTension)
    core.on('dragfree', 'node', endTension)

    cy.current.on('tap', 'node', (e: any) => {
      const node = e.target
      setSelectedPath(node.id())
      cy.current?.nodes().removeClass('focused')
      node.addClass('focused')
    })

    /* Replay events that arrived before this core existed, then replay the most
       recent flow activity so a refresh rebuild re-highlights the relevant
       nodes — including nodes that only exist in the new snapshot. */
    const queued = pendingEvents.current
    pendingEvents.current = []
    queued.forEach(q => applyActivity(q))
    if (lastFlowEvent.current) applyActivity(lastFlowEvent.current)

    return () => {
      window.clearTimeout(auraTimer)
      if (tensionFrame !== null) window.cancelAnimationFrame(tensionFrame)
      if (typeof (core as any).off === 'function') core.off('layoutstop pan zoom dragfree', syncAuras)
      if (typeof (core as any).off === 'function') core.off('grab dragfree', 'node')
      if (cy.current === core) cy.current = null
      /* During a reflow, let any in-flight pointer event finish before the
         renderer is destroyed. On a real unmount, release it immediately. */
      if (unmounting.current) core.destroy()
      else window.setTimeout(() => core.destroy(), 0)
    }
    /* Rebuild only when the snapshot generation changes, never per activity event. */
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [generation, applyActivity])

  /* --- Manual rescan --- */
  const handleRescan = async () => {
    setScanning(true)
    setRescanError('')
    setRescanSuccess(null)
    try {
      const prev = await api<Status>('/api/v1/status').then(s => s.last_scan_completed_at).catch(() => null)
      await api('/api/v1/scan', { method: 'POST' })
      let completed = false
      let completedStatus: Status | null = null
      for (let attempts = 0; attempts < 60; attempts++) {
        const s = await api<Status>('/api/v1/status')
        if (s.last_scan_completed_at !== prev) { completed = true; completedStatus = s; break }
        if (!alive.current) return
        await new Promise(r => setTimeout(r, 1000))
      }
      if (!alive.current) return
      if (!completed) { setRescanError('scan did not complete in time'); return }
      setRescanSuccess({ notes: completedStatus?.indexed_notes ?? 0, diagnostics: completedStatus?.diagnostics ?? 0 })
      onRefresh?.()
      loadGraph('refresh')
    } catch (e) {
      setRescanError(e instanceof Error ? e.message : 'rescan failed')
    } finally {
      setScanning(false)
    }
  }

  /* --- Selection: click, or keyboard navigation inside the graph container --- */
  const nodes = visibleNodes
  const edges = visibleEdges
  const hasNodes = nodes.length > 0
  const selectedNode = nodes.find(n => n.path === selectedPath) ?? null
  const connections = selectedPath ? edges.filter(ed => ed.source === selectedPath || ed.target === selectedPath).length : 0
  useEffect(() => {
    const core = cy.current
    if (!core) return
    core.nodes().removeClass('focused')
    if (selectedPath) core.getElementById(selectedPath).addClass('focused')
  }, [generation, selectedPath])
  const saveLayout = () => {
    const core = cy.current
    if (!core) return
    const positions: GraphLayoutState['positions'] = {}
    core.nodes().forEach(node => { positions[node.id()] = node.position() })
    const saved = writeGraphLayout({ positions, pinned: [...pinnedPaths] })
    setLayoutNotice('Map layout saved on this device.')
    notify({ message: saved ? 'Chart layout saved' : 'Chart layout could not be saved', severity: saved ? 'success' : 'error' })
  }
  const resetLayout = () => {
    let cleared = true
    try { localStorage.removeItem(GRAPH_LAYOUT_KEY) } catch { cleared = false /* Storage is optional. */ }
    setPinnedPaths(new Set())
    setLayoutEpoch(previous => previous + 1)
    setLayoutNotice('Saved map layout cleared. Refresh to reflow the map.')
    notify({ message: cleared ? 'Chart layout reset' : 'Chart layout reset for this session, but saved layout could not be cleared', severity: cleared ? 'success' : 'error' })
  }
  const toggleFullscreen = async () => {
    try {
      if (document.fullscreenElement) await document.exitFullscreen()
      else await graphCardRef.current?.requestFullscreen()
    } catch { /* Fullscreen may be unavailable in an embedded browser. */ }
  }
  useEffect(() => {
    const syncFullscreen = () => {
      const fullscreen = document.fullscreenElement === graphCardRef.current
      setIsGraphFullscreen(fullscreen)
      window.setTimeout(() => {
        const core = cy.current as any
        core?.resize?.()
        if (fullscreen) core?.fit?.(undefined, 72)
      }, 80)
    }
    document.addEventListener('fullscreenchange', syncFullscreen)
    return () => document.removeEventListener('fullscreenchange', syncFullscreen)
  }, [])
  const togglePin = () => {
    if (!selectedPath) return
    const next = new Set(pinnedPaths)
    const pinning = !next.has(selectedPath)
    if (pinning) next.add(selectedPath)
    else next.delete(selectedPath)
    setPinnedPaths(next)
    const node = cy.current?.getElementById(selectedPath)
    if (pinning) node?.addClass('pinned')
    else node?.removeClass('pinned')
    const saved = writeGraphLayout({ ...readGraphLayout(), pinned: [...next] })
    notify({ message: saved ? `Note ${pinning ? 'pinned' : 'unpinned'}` : `Note ${pinning ? 'pinned' : 'unpinned'} for this session, but the ${pinning ? 'pin' : 'unpin'} could not be saved`, severity: saved ? 'success' : 'error' })
  }

  const moveSelection = useCallback((delta: number) => {
    const list = visibleNodes
    if (!list.length) return
    setSelectedPath(prev => {
      const idx = prev ? list.findIndex(n => n.path === prev) : -1
      /* No current selection: forward keys start at the first node,
         backward keys start at the last one. */
      const next = idx === -1 ? (delta > 0 ? 0 : list.length - 1) : (idx + delta + list.length) % list.length
      return list[next].path
    })
  }, [visibleNodes])

  const handleKeyDown = useCallback((e: React.KeyboardEvent) => {
    const list = visibleNodes
    if (!list.length) return
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') { e.preventDefault(); moveSelection(1) }
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') { e.preventDefault(); moveSelection(-1) }
    else if (e.key === 'Home') { e.preventDefault(); setSelectedPath(list[0].path) }
    else if (e.key === 'End') { e.preventDefault(); setSelectedPath(list[list.length - 1].path) }
    else if (e.key === 'Escape') { e.preventDefault(); setSelectedPath(null) }
  }, [moveSelection, visibleNodes])

  /* Accessible label for the canvas: state, counts, and how to operate it. */
  const graphLabel =
    phase === 'loading'
      ? 'Knowledge graph loading notes.'
      : phase === 'error'
        ? `Knowledge graph unavailable. ${graphError}. Use the retry button to load again.`
        : !hasNodes
          ? 'Knowledge graph with no indexed notes yet.'
          : `Knowledge graph with ${nodes.length} ${nodes.length === 1 ? 'note' : 'notes'} and ${edges.length} ${edges.length === 1 ? 'link' : 'links'}. Use arrow keys to move between notes and Escape to clear.${selectedNode ? ` Selected: ${selectedNode.title}, ${selectedNode.path}.` : ''}`

  return (
    <div className="content graph-screen">
      <Box className="graph-header screen-intro" sx={{ display: 'flex', alignItems: 'flex-end', gap: 2, flexWrap: 'wrap' }}>
        <Box sx={{ flex: 1, minWidth: 240 }}>
          <Typography variant="overline" color="text.secondary">MEMORY CHART · LOCAL INDEX</Typography>
           <Typography variant="h2">{hasNodes ? `${nodes.length} notes` : '…'}</Typography>
          <Typography variant="body2" color="text.secondary">This Harbor Ledger server keeps its vault local. Teal routes show reads; amber marks attention and approval.</Typography>
        </Box>
        <Box className="graph-controls" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap' }}>
          <span className="live-indicator"><i /> {scanning ? 'scanning…' : 'live'}</span>
          <Button onClick={handleRescan} disabled={scanning}>{scanning ? 'rescanning…' : 'rescan'}</Button>
          {rescanError && <Typography className="rescan-error" variant="body2" color="error.main" role="alert">{rescanError}</Typography>}
          {rescanSuccess && <Alert severity="success" role="status" sx={{ flexBasis: '100%', py: 0.75 }}>Catalog rebuilt from Markdown · {rescanSuccess.notes} notes · {rescanSuccess.diagnostics} diagnostics. No vault files were modified.</Alert>}
        </Box>
      </Box>
      <Box className="graph-workspace-toolbar" aria-label="Graph workspace controls" sx={{ display: 'flex', alignItems: 'center', gap: 2, flexWrap: 'wrap', p: 1.25, border: 1, borderColor: 'divider', borderRadius: 2, bgcolor: 'background.paper' }}>
        <label style={{ display: 'inline-flex', alignItems: 'center', gap: 1 }}>Folder
          <Select native size="small" aria-label="Filter graph by folder" value={folderScope} onChange={e => { setFolderScope(e.target.value); setSelectedPath(null) }}>
            <option value="all">All folders</option>
            {folderOptions.map(folder => <option key={folder} value={folder}>{folder}</option>)}
          </Select>
        </label>
        <FormControlLabel className="graph-toggle" control={<Checkbox checked={showDisconnected} onChange={e => setShowDisconnected(e.target.checked)} />} label={`show ${disconnectedCount} unlinked`} />
        <Box className="graph-layout-actions" sx={{ ml: 'auto', display: 'flex', gap: 1 }}>
          <Button size="small" variant="outlined" onClick={saveLayout}>save chart</Button>
          <Button size="small" variant="outlined" onClick={resetLayout}>reset chart</Button>
          <Button size="small" variant="outlined" onClick={toggleFullscreen} aria-label="View memory chart fullscreen">fullscreen</Button>
        </Box>
      </Box>
      <div ref={graphCardRef} className="graph-card" style={{ position: 'relative' }}>
        {isGraphFullscreen && <Button className="graph-fullscreen-exit" size="small" onClick={toggleFullscreen}>exit fullscreen</Button>}
        <svg className="graph-group-auras" aria-hidden="true" viewBox={`0 0 ${auraViewport.width} ${auraViewport.height}`} preserveAspectRatio="none">
          <defs>
            <filter id="group-gas-wide" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="19" /></filter>
            <filter id="group-gas-core" x="-20%" y="-20%" width="140%" height="140%"><feGaussianBlur stdDeviation="7" /></filter>
          </defs>
          {groupGas.map(gas => <g key={gas.id} color={gas.color}>
            <path className="group-gas-wide" d={gas.path} filter="url(#group-gas-wide)" />
            <path className="group-gas-core" d={gas.path} filter="url(#group-gas-core)" />
          </g>)}
        </svg>
        <div
          ref={ref}
          className="cytoscape"
          tabIndex={0}
          role="application"
          aria-label={graphLabel}
          aria-busy={phase === 'loading'}
          onKeyDown={handleKeyDown}
        />
        {phase === 'loading' && (
          <Box className="graph-loading" role="status" sx={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 1.5 }}>
            <CircularProgress size={28} />
            <Typography variant="body2" color="text.secondary">indexing notes…</Typography>
          </Box>
        )}
        {phase === 'error' && (
          <Box className="graph-empty" role="alert" sx={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 1.5 }}>
            <Typography variant="body2" color="error.main">{graphError || 'graph unavailable'}</Typography>
            <Button onClick={() => loadGraph('initial')}>retry</Button>
          </Box>
        )}
        {phase === 'ready' && !hasNodes && (
          <Box className="graph-empty" sx={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 1.5 }}>
            <CircularProgress size={28} />
            <Typography variant="body2" color="text.secondary">no indexed notes yet</Typography>
          </Box>
        )}
        {staleError && phase === 'ready' && (
          <Box className="graph-stale" role="status" sx={{ position: 'absolute', top: 12, left: '50%', transform: 'translateX(-50%)', display: 'flex', alignItems: 'center', gap: 1.5, p: 1, border: 1, borderColor: 'warning.main', bgcolor: 'warning.light', borderRadius: 1.5 }}>
            <Typography variant="body2">live update stale</Typography>
            <Button size="small" onClick={() => loadGraph('refresh')}>retry</Button>
          </Box>
        )}
        {hasNodes && (
          <div className="graph-legend">
            <span className="legend-item"><span className="legend-dot memory" /> note</span>
            <span className="legend-item"><span className="legend-diamond" /> index note</span>
            <span className="legend-item"><span className="legend-line solid" /> wiki link</span>
            <span className="legend-item"><span className="legend-line dotted" /> folder relation</span>
            <span className="legend-item legend-read"><span className="legend-dot query" /> read</span>
            <span className="legend-item legend-index"><span className="legend-dot scan" /> scan</span>
            <span className="legend-item legend-propose"><span className="legend-dot proposal" /> propose</span>
            <span className="legend-item legend-write"><span className="legend-dot write" /> write</span>
            <span className="graph-flow-hint">arrows show the live direction</span>
          </div>
        )}
        {selectedNode && (
          <section className="node-details" aria-label="Selected note details">
            <Box className="node-details-head" sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
               <Typography variant="h3" sx={{ flex: 1, minWidth: 160 }}>{selectedNode.title}</Typography>
              <Box sx={{ display: 'flex', gap: 1 }}>
                <Button size="small" variant={pinnedPaths.has(selectedNode.path) ? 'contained' : 'outlined'} onClick={togglePin}>{pinnedPaths.has(selectedNode.path) ? 'unpin' : 'pin'}</Button>
                <Button size="small" onClick={() => setSelectedPath(null)}>close</Button>
              </Box>
            </Box>
            <dl className="node-details-list">
              <div><dt>path</dt><dd>{selectedNode.path}</dd></div>
              <div><dt>links</dt><dd>{connections}</dd></div>
              {selectedNode.isolated && <div><dt>state</dt><dd>isolated</dd></div>}
            </dl>
          </section>
        )}
        {layoutNotice && <Box className="graph-layout-notice" role="status" sx={{ position: 'absolute', bottom: 12, left: 12, p: 1, border: 1, borderColor: 'divider', borderRadius: 1.5, bgcolor: 'background.paper' }}>{layoutNotice}</Box>}
        <span className="sr-only" role="status" aria-live="polite">
          {selectedNode ? `${selectedNode.title} selected. ${selectedNode.path}` : ''}
        </span>
      </div>
    </div>
  )
}

/* --- Activity row helper --- */
function ActivityRow({ event }: { event: Activity }) {
  const activityDescription = (e: Activity) => {
    const payload = e.payload
    if (e.event_type === 'scan') return `${payload.files_indexed ?? 0} notes indexed · ${payload.diagnostics ?? 0} diagnostics`
    if (e.event_type === 'query') return `retrieval trail · ${payload.selected_count ?? 0} memories selected`
    return Object.keys(payload).length ? `${Object.keys(payload).join(', ')} updated` : 'system signal received'
  }
  return (
    <div className="activity-row">
      <span className={`event-icon ${event.event_type}`}>
        {event.event_type === 'query' ? '⌕' : event.event_type === 'scan' ? '◌' : '↗'}
      </span>
      <div>
        <strong>{label(event.event_type)}</strong>
        <p>{activityDescription(event)}</p>
      </div>
      <time>{timeAgo(event.created_at)}</time>
    </div>
  )
}

/* --- Settings screen --- */
export type WriteProposal = {
  id: number
  path: string
  content: string
  operation: string
  status: string
  rule_access: string
  requested_at: string
  resolved_at: string | null
  failure_reason: string | null
  diff?: string | null
  base_hash?: string | null
  base_status?: string | null
}

/* Backend status surfaced as a review nudge. */
const statusLabel = (status: string) => (status === 'reconciliation_required' ? 'needs review' : label(status))
type MemoryState = {
  counts?: { pins?: number; pin?: number; active_pins?: number; feedback?: number; feedbacks?: number; active_feedback?: number }
  nearest_expiry?: string | null
  marks?: Array<{ kind?: string }>
}

const memoryCount = (state: MemoryState, kind: 'pins' | 'feedback') => {
  const counts = state.counts ?? {}
  const direct = kind === 'pins' ? counts.pins ?? counts.pin ?? counts.active_pins : counts.feedback ?? counts.feedbacks ?? counts.active_feedback
  if (typeof direct === 'number') return direct
  return state.marks?.filter(mark => mark.kind === (kind === 'pins' ? 'pin' : 'feedback')).length ?? 0
}
const normalizeMemoryState = (payload: unknown): MemoryState => {
  if (!payload || typeof payload !== 'object') return {}
  const value = payload as { state?: unknown; data?: unknown }
  const candidate = value.state && typeof value.state === 'object' ? value.state : value.data && typeof value.data === 'object' ? value.data : payload
  return candidate as MemoryState
}

function AuditEventRow({ event, eventLabel }: { event: Activity; eventLabel: string }) {
  const redacted = event.payload?.redacted === true
  const payload = redacted ? {} : event.payload ?? {}
  const actor = payload.actor && typeof payload.actor === 'object' ? payload.actor as Record<string, unknown> : {}
  const target = payload.target && typeof payload.target === 'object' ? payload.target as Record<string, unknown> : {}
  const text = (value: unknown) => typeof value === 'string' ? value : ''
  const actorText = redacted ? 'Details visible to admin tokens only' : [text(actor.source), text(actor.name), text(actor.agent_principal)].filter(Boolean).join(' · ') || 'Actor unavailable (legacy event)'
  const targetText = [text(target.name), text(target.agent_principal)].filter(Boolean).join(' · ')
  return <Paper elevation={0} className="audit-row" sx={{ display: 'grid', gap: 0.5, p: 1.5, border: 1, borderColor: 'divider', borderRadius: 1.5, my: 0.5, overflowWrap: 'anywhere' }}>
    <Typography variant="body2"><strong>{eventLabel}</strong>{targetText ? ` · ${targetText}` : ''}{text(payload.path) ? ` · ${text(payload.path)}` : ''}{text(payload.status) ? ` · ${text(payload.status)}` : ''}{text(payload.failure_reason) ? ` · ${text(payload.failure_reason)}` : ''}</Typography>
    <Typography variant="caption" color="text.secondary">{actorText} · <time dateTime={event.created_at}>{formatCreated(event.created_at) || 'Date unavailable'}</time></Typography>
  </Paper>
}

export function Settings({ approvals = false, history = false, onPendingCountChange }: { approvals?: boolean; history?: boolean; onPendingCountChange?: (count: number) => void } = {}) {
  const { notify } = useToast()
  const [settings, setSettings] = useState<any>(null)
  const [settingsError, setSettingsError] = useState('')
  const [settingsLoading, setSettingsLoading] = useState(false)
  const [fallbackFolders, setFallbackFolders] = useState<string[]>([])
  const [writes, setWrites] = useState<WriteProposal[] | null>(null)
  const [selectedWriteId, setSelectedWriteId] = useState<number | null>(null)
  const [writesError, setWritesError] = useState('')
  const [writesStale, setWritesStale] = useState('')
  const [busy, setBusy] = useState<{ id: number; action: 'approve' | 'reject' } | null>(null)
  const [actionErrors, setActionErrors] = useState<Record<number, string>>({})
  const [liveMessage, setLiveMessage] = useState('')
  const [newFolderPath, setNewFolderPath] = useState('')
  const [creatingFolder, setCreatingFolder] = useState(false)
  const [folderCreateError, setFolderCreateError] = useState('')
  const [tokenRows, setTokenRows] = useState<TokenSummary[] | null>(null)
  const [tokenName, setTokenName] = useState('')
  const [principal, setPrincipal] = useState('')
  const [principalBound, setPrincipalBound] = useState(false)
  const [activity, setActivity] = useState<Activity[] | null>(null)
  const [activityError, setActivityError] = useState('')
  const loadActivity = useCallback(() => {
    setActivity(null); setActivityError('')
    return api<{ events?: Activity[] }>('/api/v1/activity?limit=500').then(r => setActivity(r.events ?? [])).catch(e => setActivityError(e instanceof Error ? e.message : 'failed to load activity'))
  }, [])
  useEffect(() => { if (history && !approvals) void loadActivity() }, [approvals, history, loadActivity])
  const [tokenAdmin, setTokenAdmin] = useState(false)
  const [approveOwnProposals, setApproveOwnProposals] = useState(false)
  const [generating, setGenerating] = useState(false)
  const [justCreated, setJustCreated] = useState<{ name: string; token: string } | null>(null)
  const [revealed, setRevealed] = useState(false)
  const [copied, setCopied] = useState(false)
  /* 403 on GET /tokens is the non-admin signal: the stored token works, but it
     cannot manage tokens. */
  const [adminDenied, setAdminDenied] = useState(false)
  const [confirmRevoke, setConfirmRevoke] = useState<string | null>(null)
  const [tokenError, setTokenError] = useState('')
  const [editingToken, setEditingToken] = useState<string | null>(null)
  const [editAdmin, setEditAdmin] = useState(false)
  const [editApproveOwn, setEditApproveOwn] = useState(false)
  const [editing, setEditing] = useState(false)
  const [editError, setEditError] = useState('')
  const [editSuccess, setEditSuccess] = useState<string | null>(null)
  const [tokenEditor, setTokenEditor] = useState<'create' | 'edit' | null>(null)
  const [editorRules, setEditorRules] = useState<TokenRule[]>([])
  const [memoryState, setMemoryState] = useState<MemoryState | null>(null)
  const [memoryStateError, setMemoryStateError] = useState('')
  const [clearingMemoryState, setClearingMemoryState] = useState(false)
  const [confirmClearMemoryState, setConfirmClearMemoryState] = useState(false)
  const [trustStatus, setTrustStatus] = useState<Status | null>(null)
  const [trustStatusError, setTrustStatusError] = useState('')
  const [settingsSection, setSettingsSection] = useState('access')
  const loadTrustStatus = useCallback(() => {
    setTrustStatus(null); setTrustStatusError('')
    return api<Status>('/api/v1/status').then(status => { setTrustStatus(status); setTrustStatusError('') }).catch(error => setTrustStatusError(error instanceof Error ? error.message : 'failed to load trust status'))
  }, [])
  const confirmTimer = useRef<number | null>(null)

  const loadSettings = useCallback(async () => {
    if (approvals) return
    setSettingsLoading(true); setSettingsError(''); setSettings(null); setFallbackFolders([])
    try {
      const r = await api<any>('/api/v1/settings')
      setSettings(r)
      /* Older running services do not expose `folders` yet. Derive a useful
         tree from the graph so the settings page never collapses to an empty
         vault while the service is being upgraded. */
      if (!Array.isArray(r.folders) || r.folders.length === 0) {
          try {
            const graph = await api<GraphSnapshot>('/api/v1/graph')
            const paths = new Set<string>()
            ;(graph.nodes ?? []).forEach(node => {
            const parts = node.path.split('/').filter(Boolean)
            for (let index = 1; index < parts.length; index++) paths.add(parts.slice(0, index).join('/'))
          })
            setFallbackFolders([...paths].sort())
          } catch (error) { setSettingsError(error instanceof Error ? error.message : 'failed to load folders') }
      }
    } catch (error) { setSettingsError(error instanceof Error ? error.message : 'failed to load settings') }
    finally { setSettingsLoading(false) }
  }, [approvals])

  useEffect(() => { void loadSettings() }, [loadSettings])

  const loadMemoryState = useCallback(() => {
    setMemoryState(null); setMemoryStateError('')
    return api<unknown>('/api/v1/marks/status')
      .then(state => { setMemoryState(normalizeMemoryState(state)); setMemoryStateError('') })
      .catch(error => setMemoryStateError(error instanceof Error ? error.message : 'memory state unavailable'))
  }, [])

  useEffect(() => { if (!approvals) loadMemoryState() }, [approvals, loadMemoryState])

  useEffect(() => { if (!approvals) void loadTrustStatus() }, [approvals, loadTrustStatus])

  /* Proposals this session resolved via POST — guards against an older list
     snapshot re-exposing them as pending (and thus actionable) again. */
  const resolvedWrites = useRef(new Map<number, WriteProposal>())

  const applyWrites = (list: WriteProposal[]) => {
    setWrites(list.map(w => {
      const local = resolvedWrites.current.get(w.id)
      return local && w.status === 'pending' ? local : w
    }))
  }

  const loadWrites = (silent = false) => {
    if (!silent) { setWrites(null); setWritesStale('') }
    setWritesError('')
    return api<{ proposals: WriteProposal[] }>('/api/v1/writes')
      .then(r => { applyWrites(r.proposals ?? []); setWritesStale('') })
      .catch(e => {
        const message = e instanceof Error ? e.message : 'failed to load writes'
        if (silent) setWritesStale(message)
        else setWritesError(message)
      })
  }

  useEffect(() => { loadWrites() }, [])

  useEffect(() => {
    if (approvals && writes) onPendingCountChange?.(writes.filter(w => w.status === 'pending').length)
  }, [approvals, onPendingCountChange, writes])

  const refreshTokens = () =>
    api<TokenSummary[]>('/api/v1/tokens')
      .then(r => { setTokenRows(Array.isArray(r) ? r : []); setTokenError('') })
      .catch(e => {
        /* A 403 here is the non-admin signal, not a list failure: the token is
           valid but may not manage tokens. */
        if (e instanceof APIError && e.status === 403) { setAdminDenied(true); setTokenRows(null); setTokenError(''); return }
        setTokenRows([]); setTokenError(e instanceof Error ? e.message : 'failed to load tokens')
      })

  useEffect(() => { if (!approvals) refreshTokens() }, [approvals])

  useEffect(() => {
    if (editingToken && !tokenRows?.some(row => row.name === editingToken && !row.revoked_at)) setEditingToken(null)
  }, [editingToken, tokenRows])

  /* Generate the token from its local editor draft; global settings are not changed. */
  const generateToken = async () => {
    const name = tokenName.trim() || tokenNameSuggestion()
    setGenerating(true); setTokenError(''); setJustCreated(null)
    try {
      const r = await api<{ token: string } & TokenSummary>('/api/v1/tokens', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name, rules: editorRules, admin: tokenAdmin, approve_own_proposals: approveOwnProposals, ...(principal ? { agent_principal: principal } : {}) }) })
      setJustCreated({ name, token: r.token })
      notify({ message: 'Token created', severity: 'success' })
      setRevealed(false); setCopied(false)
      setTokenName(name)
      refreshTokens()
    } catch (e) { setTokenError(e instanceof Error ? e.message : 'failed to create token'); notify({ message: 'Token could not be created', severity: 'error' }) }
    finally { setGenerating(false) }
  }

  const copyToken = async () => {
    if (!justCreated) return
    const text = justCreated.token
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text)
      else {
        const el = document.createElement('textarea'); el.value = text; document.body.appendChild(el); el.select()
        document.execCommand('copy'); el.remove()
      }
      setCopied(true)
      window.setTimeout(() => setCopied(false), 2500)
    } catch { setTokenError('copy failed — select the token and copy it manually') }
  }

  const armRevoke = (name: string) => {
    setConfirmRevoke(name)
    if (confirmTimer.current !== null) window.clearTimeout(confirmTimer.current)
    confirmTimer.current = window.setTimeout(() => setConfirmRevoke(null), 4000)
  }

  const revokeToken = async (name: string) => {
    setConfirmRevoke(null)
    setTokenError('')
    try { await api(`/api/v1/tokens/${encodeURIComponent(name)}`, { method: 'DELETE' }); refreshTokens(); notify({ message: 'Token revoked', severity: 'success' }) }
    catch (e) { setTokenError(e instanceof Error ? e.message : 'failed to revoke token'); notify({ message: 'Token could not be revoked', severity: 'error' }) }
  }

  const beginTokenEdit = (row: TokenSummary) => {
    if (row.revoked_at) return
    void loadSettings()
    setJustCreated(null)
    setEditingToken(row.name)
    setPrincipal(row.agent_principal ?? ''); setPrincipalBound(Boolean(row.agent_principal))
    setEditorRules(row.rules ?? [])
    setEditAdmin(row.admin)
    setEditApproveOwn(row.approve_own_proposals)
    setEditError('')
    setEditSuccess(null)
    setTokenEditor('edit')
  }

  const saveTokenEdit = async () => {
    if (!editingToken) return
    if (!tokenRows?.some(row => row.name === editingToken && !row.revoked_at)) { setEditingToken(null); return }
    const parsedRules = editorRules
    setEditing(true); setEditError(''); setEditSuccess(null)
    try {
      const updated = await api<TokenSummary>(`/api/v1/tokens/${encodeURIComponent(editingToken)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rules: parsedRules, admin: editAdmin, approve_own_proposals: editApproveOwn, ...(!principalBound && principal ? { agent_principal: principal } : {}) }),
      })
      setTokenRows(prev => prev?.map(row => row.name === updated.name ? updated : row) ?? prev)
       closeTokenEditor()
      setEditSuccess(`${updated.name} updated just now.`)
      notify({ message: 'Token updated', severity: 'success' })
    } catch (error) {
      setEditError(error instanceof Error ? error.message : 'failed to update token')
      notify({ message: 'Token update failed', severity: 'error' })
    } finally { setEditing(false) }
  }

  const openTokenCreator = () => {
    void loadSettings()
    setTokenName(''); setEditorRules([]); setTokenAdmin(false); setApproveOwnProposals(false)
    setPrincipal(''); setPrincipalBound(false)
    setTokenError(''); setJustCreated(null); setTokenEditor('create')
  }

  const closeTokenEditor = () => { setTokenEditor(null); setEditingToken(null) }

  const clearMemoryState = async () => {
    setConfirmClearMemoryState(false)
    setClearingMemoryState(true); setMemoryStateError('')
    try {
      await api('/api/v1/marks/reset', { method: 'POST' })
      setMemoryState({ counts: { pins: 0, feedback: 0 }, nearest_expiry: null, marks: [] })
      notify({ message: 'Memory state cleared', severity: 'success' })
    } catch (error) {
      setMemoryStateError(error instanceof Error ? error.message : 'failed to clear memory state')
      notify({ message: 'Memory state could not be cleared', severity: 'error' })
    } finally { setClearingMemoryState(false) }
  }

  const resolveProposal = async (action: 'approve' | 'reject', proposal: WriteProposal, quietToast = false): Promise<boolean> => {
    setBusy({ id: proposal.id, action })
    setActionErrors(prev => { const next = { ...prev }; delete next[proposal.id]; return next })
    try {
      const resolved = await api<WriteProposal>(`/api/v1/writes/${proposal.id}/${action}`, { method: 'POST' })
      setLiveMessage(action === 'approve' ? `${proposal.path} approved and written to the vault.` : `${proposal.path} denied. The vault was not modified.`)
      notify({ message: action === 'approve' ? 'Proposal approved' : 'Proposal denied', severity: 'success' })
      /* Trust the POST response: move the proposal into the audit immediately so
         a failed (stale) refresh can never re-expose it as actionable. */
      resolvedWrites.current.set(resolved.id, resolved)
      setWrites(prev => (prev ? prev.map(w => (w.id === resolved.id ? resolved : w)) : prev))
      /* Keep the card busy until the refresh lands so a stale card cannot be re-submitted. */
      await loadWrites(true)
      return true
    } catch (e) {
      const message = e instanceof Error ? e.message : 'the action failed'
      setSelectedWriteId(proposal.id)
      setActionErrors(prev => ({ ...prev, [proposal.id]: message }))
      setLiveMessage(`${proposal.path}: ${action === 'approve' ? 'approval' : 'denial'} failed.`)
      if (!quietToast) notify({ message: action === 'approve' ? 'Proposal approval failed' : 'Proposal denial failed', severity: 'error' })
      return false
    } finally {
      setBusy(prev => (prev && prev.id === proposal.id ? null : prev))
    }
  }

  /* Bulk decisions reuse each proposal's endpoint and failure handling. */
  const [bulkAction, setBulkAction] = useState<'approve' | 'reject' | null>(null)
  const [confirmDenyAll, setConfirmDenyAll] = useState(false)
  const [bulkStatus, setBulkStatus] = useState('')
  const resolveAll = async (action: 'approve' | 'reject') => {
    const targets = pending
    if (targets.length === 0 || busy !== null || bulkAction !== null) return
    setBulkAction(action)
    setBulkStatus(`${action === 'approve' ? 'Approving' : 'Denying'} ${targets.length} request${targets.length === 1 ? '' : 's'}…`)
    let resolvedCount = 0
    const failedPaths: string[] = []
    for (const w of targets) {
      if (await resolveProposal(action, w, true)) resolvedCount += 1
      else failedPaths.push(w.path)
    }
    const verb = action === 'approve' ? 'approved' : 'denied'
    const summary = failedPaths.length === 0
      ? `${resolvedCount} of ${targets.length} ${verb}`
      : `${resolvedCount} of ${targets.length} ${verb} — ${failedPaths.join(', ')} failed`
    setBulkStatus(summary)
    setLiveMessage(summary)
    notify({
      message: failedPaths.length ? `Bulk ${action === 'approve' ? 'approval' : 'denial'} finished with failures` : `All proposals ${verb}`,
      severity: failedPaths.length ? 'error' : 'success',
    })
    setBulkAction(null)
  }

  const proposeFolder = async () => {
    const path = newFolderPath.trim()
    if (!path) { setFolderCreateError('Enter a folder path.'); return }
    setCreatingFolder(true); setFolderCreateError('')
    try {
      await api<WriteProposal>('/api/v1/writes', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path, content: '', operation: 'mkdir' }),
      })
      setNewFolderPath('')
      notify({ message: 'Folder proposal submitted', severity: 'success' })
      await loadWrites(true)
    } catch (error) {
      setFolderCreateError(error instanceof Error ? error.message : 'failed to create folder proposal')
      notify({ message: 'Folder proposal failed', severity: 'error' })
    } finally { setCreatingFolder(false) }
  }

  const discoveredFolders = useMemo(() => {
    const configured: string[] = Array.isArray(settings?.folders) && settings.folders.length > 0
      ? settings.folders.filter((path: unknown): path is string => typeof path === 'string')
      : fallbackFolders
    const paths = configured
    return [...new Set(paths.filter((path: string) => path && path !== '.'))]
  }, [fallbackFolders, settings?.folders])
  const pending = (writes ?? []).filter(w => w.status === 'pending')
  const auditLabels: Record<string, string> = { token_created: 'Token created', token_updated: 'Token updated', token_revoked: 'Token revoked', 'vault.mutation.requested': 'Write requested', 'vault.mutation.applied': 'Write applied', 'vault.mutation.rejected': 'Write rejected', 'vault.mutation.failed': 'Write failed', 'vault.mutation.reconciled': 'Write reconciled', 'vault.mutation.superseded': 'Write superseded', 'vault.mutation.abandoned': 'Write abandoned' }
  const audit = (activity ?? []).filter(e => Object.prototype.hasOwnProperty.call(auditLabels, e.event_type)).sort ( (a, b) => b.created_at.localeCompare(a.created_at))

  if (history && !approvals) return <section className="activity-history-screen" aria-label="Activity history">
    <Box className="history-masthead">
      <Typography variant="overline">CAPTAIN’S LOG / EVENT REGISTER</Typography>
      <Typography component="h2">Recorded changes</Typography>
      <Typography variant="body1" color="text.secondary">A dated log of changes to tokens and the vault.</Typography>
    </Box>
    {activityError && <Alert severity="error" action={<AppButton aria-label="Retry activity" onClick={() => void loadActivity()}>Retry</AppButton>}>Activity unavailable — {activityError}</Alert>}
    {!activityError && activity === null && <Typography role="status">Loading activity…</Typography>}
    {activity !== null && audit.length === 0 && <Typography>No activity yet.</Typography>}
    <Stack className="activity-history-list" component="ol" aria-label="Dated activity" spacing={1.5} sx={{ listStyle: 'none', p: 0 }}>{audit.map((event, index) => <Box component="li" className="history-entry" key={event.id}>
      {(index === 0 || new Date(event.created_at).toDateString() !== new Date(audit[index - 1].created_at).toDateString()) && <Typography component="h3" variant="h3" sx={{ mt: 2 }}>{formatCreated(event.created_at) || 'Date unavailable'}</Typography>}
      <AuditEventRow event={event} eventLabel={auditLabels[event.event_type]} />
    </Box>)}</Stack>
  </section>

  return (
    <Box component="section" className={!approvals ? 'settings-section-shell' : undefined} sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      {!approvals && <Box className="settings-lede"><Typography variant="overline" className="settings-harbor-label">Port instruments</Typography><Typography variant="h2" component="h2">{({ access: 'Access & safety', memory: 'Memory state', health: 'Service health' } as Record<string, string>)[settingsSection]}</Typography></Box>}
      {approvals && <Box className="approvals-intro" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap' }}>
        <Box><Typography variant="h2">Pending requests</Typography><Typography variant="body2" color="text.secondary">{writesError ? 'Requests unavailable' : writes === null ? 'Loading requests…' : `${pending.length} need review`}</Typography></Box>
        {writes !== null && !writesError && pending.length > 0 && <Box className="approval-bulk-actions" role="group" aria-label="Bulk proposal actions">
          <AppButton className="write-bulk-approve" disabled={busy !== null || bulkAction !== null || confirmDenyAll} aria-busy={bulkAction === 'approve'} onClick={() => void resolveAll('approve')} color="success">{bulkAction === 'approve' ? 'Approving…' : `Approve all (${pending.length})`}</AppButton>
          <AppButton className="write-bulk-deny" disabled={busy !== null || bulkAction !== null || confirmDenyAll} aria-busy={bulkAction === 'reject'} onClick={() => { setBulkStatus(''); setConfirmDenyAll(true) }} color="error">{bulkAction === 'reject' ? 'Denying…' : `Deny all (${pending.length})`}</AppButton>
        </Box>}
      </Box>}
      {!approvals && settingsError && <Alert severity="error" role="alert" action={<AppButton color="inherit" size="small" aria-label="Retry settings" onClick={() => void loadSettings()} disabled={settingsLoading}>Retry</AppButton>}>{settingsError}</Alert>}
      {!approvals && settingsLoading && <Typography role="status" variant="body2">Loading settings…</Typography>}
      {!approvals && <ToggleButtonGroup className="settings-section-index" value={settingsSection} exclusive aria-label="Settings sections" onChange={(_, value) => value && setSettingsSection(value)}>{[['access', 'Access'], ['memory', 'Memory'], ['health', 'Health']].map(([value, label]) => <ToggleButton id={`settings-section-${value}`} key={value} value={value} aria-pressed={settingsSection === value}>{label}</ToggleButton>)}</ToggleButtonGroup>}
      <Grid container spacing={2} className={`settings-workspace-layout ${approvals ? 'approvals-workspace' : 'settings-workspace'}`} data-layout={approvals ? 'approvals-full' : 'focused-sections'}>
        {!approvals && <Grid component="section" size={{ xs: 12 }} role="tabpanel" id="access-settings-panel" className="access-settings-panel tokens-section" aria-labelledby="settings-section-access" hidden={settingsSection !== 'access'} aria-hidden={settingsSection !== 'access'}>
           <Grid container spacing={2} className="tokens-layout" data-layout="single-column">
             <Grid size={{ xs: 12 }}><Stack className="tokens-primary-column" spacing={2}>
            <Card component="form" className="folder-proposal-controls" variant="outlined" aria-label="Propose a vault folder" onSubmit={event => { event.preventDefault(); proposeFolder() }} sx={{ display: 'flex', alignItems: 'flex-start', gap: 1.5, flexWrap: 'wrap', p: 1.5 }}>
              <AppTextField label="New folder path" value={newFolderPath} onChange={event => setNewFolderPath(event.target.value)} placeholder="AI/Inbox" inputProps={{ spellCheck: false }} sx={{ flex: '1 1 220px' }} />
              <Box className="utility-action-bar" role="toolbar" aria-label="Folder proposal actions"><AppButton type="submit" variant="contained" aria-label={creatingFolder ? 'Creating folder proposal' : 'Create folder proposal'} disabled={creatingFolder} aria-busy={creatingFolder}>{creatingFolder ? 'Creating…' : 'Create folder'}</AppButton></Box>
              {folderCreateError && <Alert severity="error" role="alert" sx={{ flexBasis: '100%', py: 0 }}>{folderCreateError}</Alert>}
            </Card>
            <Paper elevation={0} className="token-zone token-existing" sx={{ p: { xs: 2, md: 2.5 }, border: 1, borderColor: 'divider' }} aria-labelledby="tokens-heading">
             <Box className="tokens-intro" sx={{ mb: 3, display: 'flex', alignItems: 'flex-start', gap: 2 }}>
               <Box sx={{ minWidth: 0, flex: 1 }}>
                  <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                   <Typography variant="h2" id="tokens-heading">Tokens</Typography>
                    {!adminDenied && <Box className="utility-action-bar" role="toolbar" aria-label="Token actions"><AppIconButton label="Generate token" icon={<Add />} onClick={openTokenCreator} color="primary" /></Box>}
                   {tokenRows !== null && <Chip size="small" label={tokenRows.length} />}
                  </Box>
                   <Typography variant="body2" color="text.secondary">The Web UI uses its own authenticated session. REST and MCP tokens carry their own folder permissions. Private-memory access also depends on server configuration and folder ACLs.</Typography>
                  {adminDenied && <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>This local session cannot manage external tokens — ask an admin to generate or revoke them.</Typography>}
               </Box>
             </Box>
             {tokenError && <Alert severity="error" sx={{ mt: 2 }}>{tokenError}</Alert>}
            {tokenRows !== null && <Box component="ul" sx={{ listStyle: 'none', p: 0, m: 0, mt: 2, display: 'grid', gap: 1 }}>
               {tokenRows.length === 0 && <Box component="li" sx={{ listStyle: 'none' }}><Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>No tokens yet — generate the first one above.</Typography></Box>}
              {tokenRows.map(row => (
                 <Box component="li" key={row.name} sx={{ display: 'flex', alignItems: 'center', gap: 2, p: 1.5, border: 1, borderColor: editingToken === row.name ? 'primary.main' : 'divider', borderRadius: 1.5, flexWrap: 'wrap' }}>
                  <Box sx={{ minWidth: 0, flexGrow: 1 }}>
                    <Typography component="div" variant="body2" sx={{ fontWeight: 600 }}>{row.name}{row.admin && <Chip size="small" label="admin" sx={{ ml: 1, height: 18, fontSize: 10 }} />}</Typography>
                    <Typography variant="caption" color="text.secondary">{ruleSummary(row.rules)}{formatCreated(row.created_at) ? ` · created ${formatCreated(row.created_at)}` : ''}</Typography>
                    <Typography variant="caption" color="text.secondary"> · {row.agent_principal ? `Principal: ${row.agent_principal}` : 'No principal bound'}</Typography>
                  </Box>
                   <Box className="utility-action-bar" role="toolbar" aria-label={`Actions for token ${row.name}`}>
                     {!row.revoked_at && <AppButton aria-label={`${editingToken === row.name ? 'Close editor for' : 'Edit'} token ${row.name}`} onClick={() => editingToken === row.name ? closeTokenEditor() : beginTokenEdit(row)}>{editingToken === row.name ? 'Close' : 'Edit'}</AppButton>}
                      <AppButton aria-label={`${confirmRevoke === row.name ? 'Confirm revoke' : 'Revoke'} token ${row.name}`} variant={confirmRevoke === row.name ? 'contained' : 'outlined'} color={confirmRevoke === row.name ? 'error' : 'primary'} className={confirmRevoke === row.name ? 'token-revoke armed' : 'token-revoke'} onClick={() => (confirmRevoke === row.name ? revokeToken(row.name) : armRevoke(row.name))}>{confirmRevoke === row.name ? 'Confirm revoke' : 'Revoke'}</AppButton>
                   </Box>
                </Box>
              ))}
            </Box>}
            {editSuccess && <Alert severity="success" role="status" sx={{ mt: 2 }}>{editSuccess}</Alert>}
          </Paper>
            </Stack></Grid>
          </Grid>
        </Grid>}
        {!approvals && <Grid component="section" size={{ xs: 12 }} role="tabpanel" id="memory-settings-panel" className="memory-settings-panel" aria-labelledby="settings-section-memory" hidden={settingsSection !== 'memory'} aria-hidden={settingsSection !== 'memory'}>
          <Paper elevation={0} className="memory-state-surface" sx={{ mt: 2, p: { xs: 2, md: 2.5 }, border: 1, borderColor: 'divider', bgcolor: 'background.default' }} aria-labelledby="memory-state-heading">
         <Box sx={{ display: 'flex', alignItems: 'center', gap: 2, flexWrap: 'wrap' }}>
            <Typography variant="h3" id="memory-state-heading">Recall state</Typography>
             <Box className="utility-action-bar" role="toolbar" aria-label="Memory state actions" sx={{ ml: 'auto' }}><AppButton color="error" onClick={() => setConfirmClearMemoryState(true)} disabled={clearingMemoryState} aria-busy={clearingMemoryState}>{clearingMemoryState ? 'Clearing memory state' : 'Clear memory state'}</AppButton></Box>
          </Box>
         {memoryStateError
            ? <Box sx={{ mt: 1.5, display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap' }}><Typography role="alert" variant="body2" color="text.secondary">Memory state unavailable — try again later.</Typography><AppButton size="small" variant="text" aria-label="Retry memory state" onClick={loadMemoryState}>Retry</AppButton></Box>
           : memoryState === null
             ? <Typography role="status" variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>Loading memory state…</Typography>
             : <Box sx={{ mt: 1.5, display: 'grid', gap: 1 }}>
                 <Typography variant="body2" color="text.secondary">Only explicit pins affect recall.</Typography>
                 <Box sx={{ display: 'flex', gap: 2, flexWrap: 'wrap' }}>
                   <Typography variant="body2"><strong>{memoryCount(memoryState, 'pins')}</strong> active pins</Typography>
                   <Typography variant="body2"><strong>{memoryCount(memoryState, 'feedback')}</strong> feedback marks</Typography>
                   <Typography variant="body2" color="text.secondary">Nearest expiry: {memoryState.nearest_expiry ? (formatCreated(memoryState.nearest_expiry) || memoryState.nearest_expiry) : 'none'}</Typography>
                 </Box>
               </Box>}
         </Paper>
        </Grid>}
        {!approvals && <Grid component="section" size={{ xs: 12 }} role="tabpanel" id="health-settings-panel" className="health-settings-panel" aria-labelledby="settings-section-health" hidden={settingsSection !== 'health'} aria-hidden={settingsSection !== 'health'}>
           <Card component="section" variant="outlined" className="trust-summary" sx={{ p: { xs: 2, md: 2.5 } }} aria-labelledby="trust-summary-heading">
          <Typography variant="h3" id="trust-summary-heading">Trust summary</Typography>
            {trustStatusError
              ? <Alert severity="error" role="alert" sx={{ mt: 1 }} action={<AppButton color="inherit" size="small" aria-label="Retry trust status" onClick={() => void loadTrustStatus()}>Retry</AppButton>}>Trust status unavailable — {trustStatusError}</Alert>
             : !trustStatus
            ? <Typography role="status" variant="body2" color="text.secondary" sx={{ mt: 1 }}>Loading trust status…</Typography>
            : <Box component="dl" sx={{ mt: 1.5, mb: 0, display: 'grid', gridTemplateColumns: { xs: '1fr', sm: 'repeat(2, minmax(0, 1fr))' }, gap: 1.5, '& dt': { color: 'text.secondary', fontSize: 12 }, '& dd': { m: 0, fontWeight: 600, overflowWrap: 'anywhere' } }}>
                <Box><Typography component="dt">Last successful scan</Typography><Typography component="dd">{trustStatus.last_scan_completed_at ? formatCreated(trustStatus.last_scan_completed_at) : 'unavailable'}</Typography></Box>
                <Box><Typography component="dt">Indexed notes</Typography><Typography component="dd">{typeof trustStatus.indexed_notes === 'number' ? trustStatus.indexed_notes : 'unavailable'}</Typography></Box>
                <Box><Typography component="dt">Diagnostics</Typography><Typography component="dd">{typeof trustStatus.diagnostics === 'number' ? trustStatus.diagnostics : 'unavailable'}</Typography></Box>
                <Box><Typography component="dt">Scan runs</Typography><Typography component="dd">{typeof trustStatus.scan_runs === 'number' ? trustStatus.scan_runs : 'unavailable'}</Typography></Box>
                <Box><Typography component="dt">Broken links</Typography><Typography component="dd">{typeof trustStatus.broken_links === 'number' ? trustStatus.broken_links : 'unavailable'}</Typography></Box>
                <Box><Typography component="dt">Ambiguous links</Typography><Typography component="dd">{typeof trustStatus.ambiguous_links === 'number' ? trustStatus.ambiguous_links : 'unavailable'}</Typography></Box>
              </Box>}
         </Card>
        </Grid>}
        <UtilityDialog open={confirmClearMemoryState} onClose={() => setConfirmClearMemoryState(false)} titleId="clear-memory-state-title" title="Clear memory state?" actions={<Box className="utility-action-bar" role="toolbar" aria-label="Confirm memory state removal"><AppButton onClick={() => setConfirmClearMemoryState(false)}>Cancel</AppButton><AppButton color="error" variant="contained" onClick={clearMemoryState} disabled={clearingMemoryState} aria-busy={clearingMemoryState}>Clear memory state</AppButton></Box>}>
          <Typography>Remove your active pins and feedback marks from recall state?</Typography>
        </UtilityDialog>
        <TokenEditor open={tokenEditor !== null} mode={tokenEditor ?? 'create'} tokenName={tokenEditor === 'edit' ? (editingToken ?? '') : tokenName} principal={principal} principalBound={principalBound} onPrincipalChange={setPrincipal} rules={editorRules} folders={discoveredFolders} admin={tokenEditor === 'edit' ? editAdmin : tokenAdmin} approveOwn={tokenEditor === 'edit' ? editApproveOwn : approveOwnProposals} busy={tokenEditor === 'edit' ? editing : generating} error={tokenEditor === 'edit' ? editError : tokenError} created={justCreated} revealed={revealed} copied={copied} onClose={closeTokenEditor} onNameChange={setTokenName} onRulesChange={setEditorRules} onAdminChange={value => tokenEditor === 'edit' ? setEditAdmin(value) : setTokenAdmin(value)} onApproveOwnChange={value => tokenEditor === 'edit' ? setEditApproveOwn(value) : setApproveOwnProposals(value)} onSubmit={tokenEditor === 'edit' ? saveTokenEdit : generateToken} onReveal={() => setRevealed(value => !value)} onCopy={copyToken} />
            {approvals && <Grid component="section" size={{ xs: 12 }} className="writes-section" aria-label="Pending requests">
              <Box className="writes-panel write-proposals-region" component="div" sx={{ display: 'grid', gap: 2, minWidth: 0 }}>
             {writesStale && writes !== null && (
              <Box className="writes-stale" role="status" title={writesStale} sx={{ display: 'flex', alignItems: 'center', gap: 2, flexWrap: 'wrap', p: 1.5, border: 1, borderColor: 'warning.main', bgcolor: 'warning.light', borderRadius: 1.5 }}>
                <Typography variant="body2">live update failed — the list may be out of date</Typography>
                  <AppButton size="small" aria-label="Retry pending changes" onClick={() => loadWrites(true)}>retry</AppButton>
              </Box>
            )}
            {bulkStatus && <Typography className="writes-bulk-status" component="p" role="status" variant="body2" color="text.secondary">{bulkStatus}</Typography>}
            {writesError && (
              <Box className="writes-error" role="alert" sx={{ display: 'flex', alignItems: 'center', gap: 2, flexWrap: 'wrap', p: 1.5, border: 1, borderColor: 'error.main', bgcolor: 'error.light', borderRadius: 1.5 }}>
                <Typography variant="body2">{writesError}</Typography>
                <AppButton size="small" aria-label="Retry pending changes" onClick={() => loadWrites()}>retry</AppButton>
              </Box>
            )}
            {!writesError && writes === null && (
              <Box className="writes-loading" role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
                <CircularProgress size={16} /><Typography variant="body2">loading proposals…</Typography>
              </Box>
            )}
            {confirmDenyAll && pending.length > 0 && <Paper className="bulk-deny-confirmation" role="group" aria-label="Confirm bulk denial">
              <Typography variant="body2">Deny all {pending.length} pending requests? The vault will not be modified.</Typography>
              <Box className="bulk-deny-confirmation-actions">
                <AppButton disabled={bulkAction !== null} onClick={() => setConfirmDenyAll(false)}>Cancel</AppButton>
                <AppButton color="error" variant="contained" disabled={bulkAction !== null} onClick={() => { setConfirmDenyAll(false); void resolveAll('reject') }}>Confirm deny all</AppButton>
              </Box>
            </Paper>}
            {!writesError && writes !== null && pending.length === 0 && (
              <Typography className="queue-empty" variant="body2" color="text.secondary">All caught up. Nothing needs review.</Typography>
            )}
            {pending.length > 0 && (() => {
              const selected = pending.find(proposal => proposal.id === selectedWriteId) ?? pending[0]
              return <Box className="proposal-review-layout" sx={{ display: 'grid', gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'minmax(205px, .34fr) minmax(0, .66fr)' }, gap: 2, alignItems: 'start' }}>
              <Paper variant="outlined" component="nav" aria-label="Pending proposal queue" sx={{ p: .75, display: 'grid', gridTemplateColumns: '1fr', gap: .5, maxHeight: { md: '60vh' }, overflowY: 'auto' }}>
          {pending.map(proposal => <ListItemButton key={proposal.id} selected={proposal.id === selected.id} aria-current={proposal.id === selected.id ? 'true' : undefined} onClick={() => setSelectedWriteId(proposal.id)} sx={{ minHeight: 56, alignItems: 'flex-start', borderRadius: 1 }}>
            <ListItemText primary={proposal.path} secondary={`${label(proposal.operation)} · ${timeAgo(proposal.requested_at)}`} primaryTypographyProps={{ sx: { fontFamily: '"IBM Plex Mono", monospace', fontSize: 12, overflowWrap: 'anywhere' } }} />
          </ListItemButton>)}
              </Paper>
              <Box>
              {[selected].map(w => {
              return (
                <Card component="article" key={w.id} variant="outlined" className="write-card" aria-label={`write proposal for ${w.path}`}>
                <CardContent sx={{ display: 'grid', gap: 1.5, p: 2, '&:last-child': { pb: 2 } }}>
                <Box component="header" className="write-card-head" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap' }}>
                  <Box sx={{ minWidth: 0, flex: 1 }}>
                    <Box component="code" className="write-path" sx={{ fontFamily: '"IBM Plex Mono", monospace', fontSize: 12 }}>{w.path}</Box>
                    <Typography variant="body2" color="text.secondary">{label(w.operation)} · requested {timeAgo(w.requested_at)}</Typography>
                  </Box>
                </Box>
                <Box component="section" className="write-diff" aria-label={`Proposal diff for ${w.path}`} sx={{ display: 'grid', gap: 0.75, order: { xs: 3, md: 2 } }}>
                  <Typography variant="caption" color="text.secondary">Requested change</Typography>
                  <Box component="pre" sx={{ m: 0, p: 1.25, border: 1, borderColor: 'divider', borderRadius: 1.5, bgcolor: 'background.paper', fontFamily: '"IBM Plex Mono", monospace', fontSize: 12, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{w.diff || 'Diff unavailable for this proposal.'}</Box>
                  {(w.rule_access || w.base_status || w.base_hash) && <details className="proposal-metadata">
                    <summary>Request details</summary>
                    <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap' }}>
                      {w.rule_access && <Typography variant="caption" color="text.secondary">Access: {label(w.rule_access)}</Typography>}
                      {w.base_status && <Typography variant="caption" color="text.secondary">Base status: {w.base_status}</Typography>}
                      {w.base_hash && <Typography component="code" variant="caption" color="text.secondary">Base hash: {w.base_hash}</Typography>}
                    </Box>
                  </details>}
                </Box>
                <Box component="footer" className="write-card-foot" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap', order: { xs: 2, md: 3 } }}>
                  <Box className="write-actions utility-action-bar" role="toolbar" aria-label={`Proposal actions for ${w.path}`} sx={{ ml: 'auto', display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                    {actionErrors[w.id] ? <span className="write-action-error" role="alert" style={{ color: 'var(--mui-error-main)', fontSize: 12 }}>{actionErrors[w.id]}</span> : null}
                    <AppButton className="write-btn" variant="contained" color="success" aria-label={`Approve ${w.path}`} disabled={busy !== null || bulkAction !== null || confirmDenyAll} onClick={() => resolveProposal('approve', w)}>{busy?.id === w.id && busy.action === 'approve' ? 'Approving…' : 'Approve'}</AppButton>
                    <AppButton className="write-btn" variant="outlined" color="error" aria-label={`Deny ${w.path}`} disabled={busy !== null || bulkAction !== null || confirmDenyAll} onClick={() => resolveProposal('reject', w)}>{busy?.id === w.id && busy.action === 'reject' ? 'Denying…' : 'Deny'}</AppButton>
                  </Box>
                </Box>
                </CardContent>
                </Card>
              )
              })}
              </Box></Box>
            })()}
            </Box>
        <span className="sr-only" role="status" aria-live="polite">{liveMessage}</span>
       </Grid>}
      </Grid>
    </Box>
  )
}

export const Approvals = ({ onPendingCountChange }: { onPendingCountChange?: (count: number) => void } = {}) => (
  <Settings approvals onPendingCountChange={onPendingCountChange} />
)

/* Bootstrap only when mounted into a real page shell (skipped under jsdom tests). */
type RootHost = HTMLElement & { __neuralMemoryReactRoot?: Root }
const rootEl = document.getElementById('root') as RootHost | null
if (rootEl) {
  const root = rootEl.__neuralMemoryReactRoot ?? (rootEl.__neuralMemoryReactRoot = createRoot(rootEl))
  root.render(<React.StrictMode><App /></React.StrictMode>)
}
