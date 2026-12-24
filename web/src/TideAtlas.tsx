import React, { useCallback, useEffect, useRef, useState } from 'react'
import cytoscape, { Core, StylesheetJson } from 'cytoscape'
import fcose from 'cytoscape-fcose'
import { Box, Button, Drawer, IconButton, Paper, Stack, Tooltip, Typography, useMediaQuery } from '@mui/material'
import { Add, CenterFocusStrong, Close, Fullscreen, Palette, PaletteOutlined, Remove, Refresh, Shuffle } from '@mui/icons-material'
import { api, type Activity } from './main'
import { activityColors, graphPalette, type ActivityKind } from './appTheme'
import { MAX_ZOOM, MIN_ZOOM, viewLevelForZoom, type GraphView, type GraphCluster } from './graphView'
import { buildCoastalPlacement, clearPositionOverrides, isIndexPath, loadPositionOverrides, savePositionOverride, settleOneHop, type Island } from './coastalLayout'
import { compressRadii, fcoseOptions, resolveOverlaps, scatterPosition, scatterSpread, separateGroups, shouldRefine, tightenClusters } from './graphLayout'
import { LiveTraversalController, type LiveTraversalEvent } from './liveTraversal'
import { GraphMotionLayer } from './graphMotion'
import { useToast } from './ToastProvider'

/* fcose settles the scattered nodes into organic, topology-driven clusters (see graphLayout). */
cytoscape.use(fcose)

type ViewState = { pan: { x: number; y: number }; zoom: number }

/* Map event types to activity colour categories. */
const eventToKind = (eventType: string, action?: unknown): ActivityKind => {
  if (eventType === 'memory_access' && ['query_result', 'explicit_read'].includes(String(action))) return 'read'
  const t = eventType.toLowerCase()
  if (['read', 'query', 'retrieval', 'retrieve', 'get'].some(k => t.includes(k))) return 'read'
  if (['write', 'create', 'update', 'mutation', 'delete', 'insert'].some(k => t.includes(k))) return 'write'
  if (['scan', 'explore', 'index', 'reindex', 'crawl'].some(k => t.includes(k))) return 'scan'
  if (['propose', 'proposal', 'suggest', 'recommend'].some(k => t.includes(k))) return 'propose'
  return 'default'
}

/* Folder colouring is on by default so projects and folders can be told
   apart at a glance; the palette toggle switches back to the monochrome
   Obsidian chart and the choice persists per browser. */
const FOLDER_COLOR_KEY = 'hlm:tide-atlas:folder-colors'
const readFolderColorsPreference = () => {
  try { return window.localStorage.getItem(FOLDER_COLOR_KEY) !== '0' } catch { return true }
}

export const topLevelFolder = (scope: string) => scope.split('/').filter(Boolean)[0] || '(root)'

/* One distinguishable colour per top-level folder. Folders are sorted
   alphabetically for a stable index; the golden angle spreads hues across
   the full wheel; saturation and lightness then cycle on a period of 5
   (coprime with the 8-index gap between the closest hue pairs) over a
   wide muted-to-vivid range, so no two folders share a family.
   Deterministic: the same folder set always yields the same palette,
   across reloads and views. */
const hslToHex = (hue: number, saturation: number, lightness: number) => {
  const s = saturation / 100
  const l = lightness / 100
  const channel = (n: number) => {
    const k = (n + hue / 30) % 12
    const a = s * Math.min(l, 1 - l)
    const value = l - a * Math.max(-1, Math.min(k - 3, Math.min(9 - k, 1)))
    return Math.round(value * 255).toString(16).padStart(2, '0')
  }
  return `#${channel(0)}${channel(8)}${channel(4)}`
}

export const folderColorMap = (folders: Iterable<string>) => new Map(
  [...new Set(folders)].sort().map((folder, index) => [
    folder,
    hslToHex(
      (index * 137.508) % 360,
      45 + (index % 5) * 10,
      48 + ((index * 2) % 5) * 7,
    ),
  ]),
)

/* Spatially close clusters are usually notes from the same folder, so
   colouring by top-level folder paints every neighbour the same hue —
   and a folder holding most of the vault (AI is 64% of ours) paints the
   whole chart one colour. Split any folder that dominates the chart into
   its subfolders until every group holds at most MAX_GROUP_SHARE of the
   nodes, so neighbouring regions carry different colours and no single
   hue dominates the view. Folders whose children are all singletons
   (daily-note calendars) stay whole. Deterministic: groups derive purely
   from the scope list, stable across reloads and view changes. */
const MAX_GROUP_SHARE = 0.12
const MAX_GROUP_DEPTH = 4

export const colorGroups = (scopes: string[]) => {
  const total = scopes.length
  const counts = Array.from({ length: MAX_GROUP_DEPTH }, () => new Map<string, number>())
  const childMax = Array.from({ length: MAX_GROUP_DEPTH }, () => new Map<string, number>())
  const childSeen = new Map<string, number>()
  const paths = scopes.map(scope => scope.split('/').filter(Boolean))
  for (const parts of paths) {
    const limit = Math.min(parts.length, MAX_GROUP_DEPTH)
    for (let depth = 1; depth <= limit; depth += 1) {
      const prefix = parts.slice(0, depth).join('/') || '(root)'
      const bucket = counts[depth - 1]
      bucket.set(prefix, (bucket.get(prefix) ?? 0) + 1)
      if (depth < limit) {
        const parent = parts.slice(0, depth).join('/')
        const key = `${parent}\u0000${parts[depth]}`
        const seen = (childSeen.get(key) ?? 0) + 1
        childSeen.set(key, seen)
        const maxima = childMax[depth - 1]
        maxima.set(parent, Math.max(maxima.get(parent) ?? 0, seen))
      }
    }
  }
  return paths.map(parts => {
    let depth = 1
    const limit = Math.min(parts.length, MAX_GROUP_DEPTH)
    while (
      depth < limit
      && (counts[depth - 1].get(parts.slice(0, depth).join('/')) ?? 0) > total * MAX_GROUP_SHARE
      && (childMax[depth - 1].get(parts.slice(0, depth).join('/')) ?? 0) >= 2
    ) {
      depth += 1
    }
    return parts.slice(0, depth).join('/') || '(root)'
  })
}

const activityScope = (event: Activity) => {
  const { scope_kind: kind } = event.payload
  if (typeof kind !== 'string' || !kind) return null
  return kind === 'agent' ? 'Agent' : kind === 'token' ? 'Token' : 'Scope'
}

export const readableActivityType = (eventType: string) => eventType
  .replace(/[._-]+/g, ' ')
  .trim()
  .replace(/\b\w/g, character => character.toUpperCase()) || 'Activity'

export const activityTarget = (event: Activity) => {
  const payload = event.payload as Record<string, unknown>
  const target = payload.path ?? payload.note_path
  return typeof target === 'string' && target.trim() ? target : 'No target'
}

export const relativeActivityTime = (createdAt: string, now = Date.now()) => {
  const timestamp = Date.parse(createdAt)
  if (!Number.isFinite(timestamp)) return 'recently'
  const seconds = Math.max(0, Math.floor((now - timestamp) / 1000))
  if (seconds < 10) return 'just now'
  if (seconds < 60) return `${seconds}s ago`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours}h ago`
  const days = Math.floor(hours / 24)
  return `${days}d ago`
}

/* Nodes carry no text — identity lives in the ledger browser list and the
   detail panel. Flat discs read as paper cut-outs, so every node gets a
   darker rim of its own colour plus a soft underlay glow in the same hue:
   depth and light without shadow-* (unsupported here). */
const shadeHex = (hex: string, factor: number) => {
  const value = parseInt(hex.slice(1), 16)
  const channel = (shift: number) => Math.round(((value >> shift) & 255) * factor)
  return `#${((channel(16) << 16) | (channel(8) << 8) | channel(0)).toString(16).padStart(6, '0')}`
}
const MONO_RIM = shadeHex(graphPalette.node, 0.62)
/* Sphere shading: a radial gradient from a lightened centre to the dark rim
   reads as a lit bead instead of a paper disc. */
const lightenHex = (hex: string, amount: number) => {
  const value = parseInt(hex.slice(1), 16)
  const mix = (shift: number) => {
    const channel = (value >> shift) & 255
    return Math.round(channel + (255 - channel) * amount)
  }
  return `#${((mix(16) << 16) | (mix(8) << 8) | mix(0)).toString(16).padStart(6, '0')}`
}

/* Build Cytoscape stylesheet — Obsidian-style monochrome chart; node size tracks
   connection count, folder colours are an opt-in variant, and nodes carry
   no text — identity lives in the ledger browser list and the detail panel. */
const computeStyles = (small = false, folderColors = false): StylesheetJson => [
  { selector: 'node', style: {
    label: '',
    'background-color': folderColors ? 'data(color)' : graphPalette.node,
    'background-fill': 'radial-gradient',
    /* The colour parser refuses data() tokens inside gradient stops, so the
       stops ride as a function mapper: hex per element, parsed at render. */
    'background-gradient-stop-colors': (ele: { data: (key: string) => unknown }) => {
      const tint = folderColors ? String(ele.data('color') ?? graphPalette.node) : graphPalette.node
      return [lightenHex(tint, 0.45), tint, shadeHex(tint, 0.62)]
    },
    'background-gradient-stop-positions': ['0%', '55%', '100%'],
    'border-color': folderColors ? 'data(rim)' : MONO_RIM,
    'border-width': '2',
    'underlay-color': folderColors ? 'data(color)' : graphPalette.node,
    'underlay-opacity': 0.22,
    'underlay-padding': 6,
    /* cytoscape draws the underlay as a round-rectangle by default; the box
       read as a square around every node. */
    'underlay-shape': 'ellipse',
    width: small ? 'mapData(degree, 0, 24, 8, 24)' : 'mapData(degree, 0, 24, 11, 32)',
    height: small ? 'mapData(degree, 0, 24, 8, 24)' : 'mapData(degree, 0, 24, 11, 32)',
    shape: 'ellipse',
  }},
  { selector: 'node.index-port', style: {
    shape: 'diamond',
    width: '20',
    height: '20',
    'border-width': '1.5',
  }},
  { selector: 'node.folder-hub', style: {
    shape: 'round-rectangle',
    width: '26',
    height: '26',
    'border-width': '2',
    'background-opacity': 0.6,
  }},
  { selector: 'node:selected', style: {
    'border-width': '3',
    'border-color': '#b77a22',
    'z-index': 99,
  }},
  { selector: 'node:active', style: {
    'border-color': '#b77a22',
    'border-width': '2.5',
  }},
  { selector: 'edge', style: {
    /* Links are a soft white, deliberately distinct from the coloured
       beads, so the connection web reads clearly against the dark chart.
       Kept faint: at 3800+ links a brighter stroke turns the dense core
       into a white hairball. Long cross-cluster links fade further so the
       empty space between knots stays clean, like Obsidian's gaps. */
    'line-color': '#f4f1e8',
    width: '1',
    opacity: (ele: { data: (field: string) => unknown }) => {
      const span = Number(ele.data('span') ?? 0)
      return span > 260 ? 0.12 : 0.32
    },
    'curve-style': 'straight',
    'line-style': 'solid',
  }},
  { selector: 'edge:active', style: {
    'line-color': 'rgba(226, 161, 125, 0.48)',
    opacity: 0.6,
    width: '1.5',
  }},
  { selector: '.is-muted', style: {
    opacity: 0.16,
  }},
  { selector: 'node.is-neighbor', style: {
    'z-index': 98,
  }},
  { selector: 'edge.is-neighbor', style: {
    'line-color': 'rgba(140, 182, 200, .78)',
    opacity: 0.9,
    width: '1.5',
  }},
  { selector: 'node.traversal-read', style: {
    'border-color': '#62e8f2', 'border-width': '3.5',
    'underlay-color': '#62e8f2', 'underlay-opacity': 0.72, 'underlay-padding': 16,
    'z-index': 125,
  }},
  { selector: 'node.traversal-write', style: {
    'border-color': '#f4bd62', 'border-width': '3.5',
    'underlay-color': '#f4bd62', 'underlay-opacity': 0.72, 'underlay-padding': 16,
    'z-index': 125,
  }},
  { selector: 'node.traversal-pulse', style: { 'underlay-padding': 28, 'underlay-opacity': 1 } },
  { selector: 'edge.traversal-forward', style: {
    'line-color': '#62e8f2', 'target-arrow-color': '#62e8f2', 'target-arrow-shape': 'triangle', 'arrow-scale': 1.2,
    opacity: 1, width: '3', 'line-style': 'dashed', 'line-dash-pattern': [8, 5], 'line-dash-offset': 0, 'z-index': 124,
  }},
  { selector: 'edge.traversal-forward-write', style: {
    'line-color': '#f4bd62', 'target-arrow-color': '#f4bd62', 'target-arrow-shape': 'triangle', 'arrow-scale': 1.2,
    opacity: 1, width: '3', 'line-style': 'dashed', 'line-dash-pattern': [8, 5], 'line-dash-offset': 0, 'z-index': 124,
  }},
  ...(['read', 'write', 'scan', 'propose', 'default'] as ActivityKind[]).map(kind => ({ selector: `node.activity-${kind}`, style: {
    'border-color': activityColors[kind],
    'border-width': '4',
    'z-index': 120,
  }})),
  { selector: 'node.route-trace', style: {
    'border-width': '2.5',
    'z-index': 110,
  }},
  ...(['read', 'write', 'scan', 'propose', 'default'] as ActivityKind[]).map(kind => ({ selector: `edge.route-${kind}`, style: {
    'line-color': activityColors[kind],
    opacity: 1,
    width: '2.5',
    'line-style': 'dashed',
    'line-dash-pattern': [8, 5],
  }})),
  { selector: 'node.activity-beacon', style: {
    'border-color': '#b77a22',
    'border-width': '3',
    'z-index': 115,
  }},
]

/* Diff the bounded view onto the existing core. */
const applyView = (instance: Core, view: GraphView, layoutSeed?: string | number) => {
  const generation = view.generation ?? `${view.level}:${view.scope ?? 'vault'}`
  const placement = buildCoastalPlacement(
    view.clusters.map(cluster => ({ id: cluster.id, scope: cluster.scope, kind: cluster.kind })),
    view.edges,
    loadPositionOverrides(generation),
    layoutSeed,
  )
  const degree = new Map<string, number>()
  for (const edge of view.edges) {
    degree.set(edge.source, (degree.get(edge.source) ?? 0) + 1)
    degree.set(edge.target, (degree.get(edge.target) ?? 0) + 1)
  }
  const existingIds = new Set(instance.nodes().map(node => String(node.id())))
  const viewGroups = colorGroups(view.clusters.map(cluster => cluster.scope))
  const folderTints = folderColorMap(viewGroups)
  const desiredNodes = view.clusters.map((cluster, index) => ({
    data: {
      id: cluster.id,
      label: cluster.label,
      kind: cluster.kind,
      count: cluster.member_count,
      scope: cluster.scope,
       color: folderTints.get(viewGroups[index]),
       group: viewGroups[index],
       rim: shadeHex(folderTints.get(viewGroups[index]) ?? MONO_RIM, 0.62),
       degree: degree.get(cluster.id) ?? 0,
       folder: topLevelFolder(cluster.scope),
       island: topLevelFolder(cluster.scope),
    },
    ...(existingIds.has(cluster.id) ? {} : { position: placement.positions[cluster.id] }),
    locked: false,
       classes: view.level === 2 && isIndexPath(cluster.scope) ? 'index-port'
      : 'file-node',
  }))
  const desiredEdges = view.edges.map(edge => ({ data: { id: edge.id, source: edge.source, target: edge.target, weight: edge.weight, edge_type: edge.edge_type } }))
  const desiredIds = new Set([...desiredNodes.map(n => String(n.data.id)), ...desiredEdges.map(e => String(e.data.id))])
  const current = instance.elements()
  const currentIds = new Set(current.map(el => String(el.id())))
  current.filter(el => !desiredIds.has(String(el.id()))).remove()

  desiredNodes.forEach(n => {
    if (existingIds.has(String(n.data.id))) {
      const existing = instance.getElementById(String(n.data.id))
      existing.forEach(el => Object.entries(n.data).forEach(([key, value]) => el.data(key, value)))
      existing.removeClass('index-port file-node')
      existing.addClass(String(n.classes))
    }
  })

  const additions = [
    ...desiredNodes.filter(n => !currentIds.has(String(n.data.id))),
    ...desiredEdges.filter(e => !currentIds.has(String(e.data.id))),
  ]
  if (additions.length) instance.add(additions)
  instance.nodes().filter(node => !currentIds.has(String(node.id()))).forEach(node => {
    const position = placement.positions[node.id()]
    if (position) node.position(position)
  })
  return { placement, generation }
}

const coastHash = (value: string) => [...value].reduce((acc, char) => ((acc * 31) + char.charCodeAt(0)) >>> 0, 2166136261)

/* A deterministic, bounded coastline: fixed segments keep the overlay calm and cheap. */
const coastPath = (radius: number, key: string) => {
  const phase = (coastHash(key) % 628) / 100
  const segments = 24
  const points = Array.from({ length: segments }, (_, index) => {
    const angle = (index / segments) * Math.PI * 2
    const wobble = 1 + Math.sin(angle * 3 + phase) * 0.08 + Math.sin(angle * 5 + phase * 0.7) * 0.035
    return `${Math.cos(angle) * radius * wobble} ${Math.sin(angle) * radius * wobble}`
  })
  return points.map((point, index) => `${index === 0 ? 'M' : 'L'} ${point}`).join(' ') + ' Z'
}

/* Re-anchor the visual island to the positions that the final layout actually produced. */
const islandsFromFinalPositions = (instance: Core, islands: Island[]): Island[] => islands.map(island => {
  const points: { x: number; y: number }[] = []
  instance.nodes().filter(node => island.nodeIds.includes(node.id())).forEach(node => { points.push(node.position()) })
  if (!points.length) return island
  const center = {
    x: points.reduce((sum, point) => sum + point.x, 0) / points.length,
    y: points.reduce((sum, point) => sum + point.y, 0) / points.length,
  }
  const radius = Math.max(island.radius, ...points.map(point => Math.hypot(point.x - center.x, point.y - center.y) + 34))
  return { ...island, center, radius }
})

export function TideAtlas({ events, onRefresh, publicGraphOnly = false }: { events: Activity[]; onRefresh?: () => void; publicGraphOnly?: boolean }) {
  const { notify } = useToast()
  const container = useRef<HTMLDivElement>(null)
  const chartContainer = useRef<HTMLDivElement>(null)
  const coreRef = useRef<Core | null>(null)
  const topoRef = useRef<SVGSVGElement>(null)
  const [view, setView] = useState<GraphView | null>(null)
  const [selected, setSelected] = useState<GraphCluster | null>(null)
  const [scope, setScope] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [fullScreen, setFullScreen] = useState(false)
  const [scanning, setScanning] = useState(false)
  const [traversalError, setTraversalError] = useState(false)
  const [islands, setIslands] = useState<Island[]>([])
  const [layoutRevision, setLayoutRevision] = useState(0)
  const [folderColors, setFolderColors] = useState(readFolderColorsPreference)
  const mountedRef = useRef(true)
  const scanTimeoutRef = useRef<number | null>(null)
  const viewRef = useRef(view)
  const scopeRef = useRef(scope)
  const viewportRef = useRef<ViewState>({ pan: { x: 0, y: 0 }, zoom: 0.8 })
  const fullscreenViewportRef = useRef<ViewState | null>(null)
  const fullscreenFrameRef = useRef<number | null>(null)
  const requestGenerationRef = useRef(0)
  const rearrangeNonceRef = useRef(0)
  /* Set when the user pans, zooms or drags: the settled organic layout
     then leaves their viewport alone instead of re-framing it. */
  const userInteractedRef = useRef(false)
  const requestControllerRef = useRef<AbortController | null>(null)
  const traversalControllerRef = useRef<LiveTraversalController | null>(null)
  const motionCanvasRef = useRef<HTMLCanvasElement>(null)
  const motionLayerRef = useRef<GraphMotionLayer | null>(null)
  const levelDebounceRef = useRef<number | null>(null)
  const initialWholeVaultLayoutRef = useRef(false)
  const suppressViewportHandlingRef = useRef(false)
  const pulseRef = useRef<{ cancelled: boolean; motionDisabled: boolean; eventId: number; view: GraphView; elements: ReturnType<Core['elements']>[]; timer: number | null } | null>(null)
  const draggingRef = useRef(new Set<string>())
  /* Nodes already scattered into an organic arrangement: automatic view
     updates keep them in place and only scatter newcomers. */
  const arrangedNodesRef = useRef(new Set<string>())
  const restingPositionsRef = useRef<Record<string, { x: number; y: number }>>({})
  const dragSamplesRef = useRef(new Map<string, { x: number; y: number; time: number }[]>())
  const momentumFramesRef = useRef(new Map<string, number>())
  const lastEventId = useRef<number | null>(null)
  viewRef.current = view
  scopeRef.current = scope
  const small = useMediaQuery('(max-width:700px)')
  const reducedMotion = useMediaQuery('(prefers-reduced-motion: reduce)')
  const reducedMotionRef = useRef(reducedMotion)
  reducedMotionRef.current = reducedMotion

  const loadView = useCallback(async (level: number, nextScope: string | null = scopeRef.current) => {
    const generation = ++requestGenerationRef.current
    requestControllerRef.current?.abort()
    const controller = new AbortController()
    requestControllerRef.current = controller
    try {
      setError('')
      let cursor: string | null = null
      let firstResponse: GraphView | null = null
      const clusters = new Map<string, GraphCluster>()
      const edges = new Map<string, GraphView['edges'][number]>()
      do {
        const params = new URLSearchParams({ level: String(level), page_size: '500' })
        if (nextScope) params.set('scope', nextScope)
        if (cursor) params.set('cursor', cursor)
        const response = await api<GraphView & { next_cursor?: string | null }>(`/api/v1/graph/view?${params}`, { signal: controller.signal })
        if (!firstResponse) firstResponse = response
        response.clusters?.forEach(cluster => clusters.set(cluster.id, cluster))
        response.edges?.forEach(edge => edges.set(edge.id, edge))
        cursor = response.next_cursor ?? null
      } while (cursor)
      if (generation === requestGenerationRef.current && firstResponse && Array.isArray(firstResponse.clusters) && Array.isArray(firstResponse.edges)) {
        setView({ ...firstResponse, clusters: [...clusters.values()], edges: [...edges.values()] })
        setSelected(current => current ? clusters.get(current.id) ?? null : null)
      }
    } catch (e) {
      if (generation === requestGenerationRef.current && nextScope && e instanceof Error && e.message === 'scope is not accessible or contains no notes') {
        scopeRef.current = null
        setScope(null)
        setSelected(null)
        void loadView(2, null)
        return
      }
      if (generation === requestGenerationRef.current && !(e instanceof DOMException && e.name === 'AbortError')) {
        setError(e instanceof Error ? e.message : 'chart unavailable')
      }
    }
  }, [])

  /* Default: load all individual files (level 2, no scope = whole vault). */
  useEffect(() => { loadView(2, null) }, [loadView])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      if (scanTimeoutRef.current !== null) window.clearTimeout(scanTimeoutRef.current)
    }
  }, [])

  const syncViewport = useCallback(() => {
    const instance = coreRef.current
    if (!instance) return
    const pan = typeof instance.pan === 'function' ? instance.pan() : { x: 0, y: 0 }
     const zoom = typeof instance.zoom === 'function' ? instance.zoom() : 0.8
     const next = { pan: pan as { x: number; y: number }, zoom: zoom as number }
     viewportRef.current = next
     if (suppressViewportHandlingRef.current) {
       if (levelDebounceRef.current !== null) window.clearTimeout(levelDebounceRef.current)
       levelDebounceRef.current = null
       return
     }
     /* A real user pan/zoom — the settled layout must not steal it back. */
     userInteractedRef.current = true
     /* Debounced level-change check: only fires if zoom is stable for 400ms. */
    if (levelDebounceRef.current !== null) window.clearTimeout(levelDebounceRef.current)
    levelDebounceRef.current = window.setTimeout(() => {
      const currentView = viewRef.current
      const currentZoom = viewportRef.current.zoom
      if (scopeRef.current && currentView?.level === 2) return
      const level = viewLevelForZoom(currentZoom, Boolean(scopeRef.current), currentView?.level)
      if (currentView && level !== currentView.level) {
        loadView(level, scopeRef.current)
      }
    }, 400)
  }, [loadView])

  /* Organic arrangement: nodes scatter from deterministic hash noise, then
     fcose rebuilds the layout purely from link topology, so clusters emerge
     from who connects to whom rather than from folder geometry (see
     graphLayout). Runs a frame after the view lands so the chart is
     interactive immediately, and only for graphs fcose can settle on the
     main thread. Hand-placed (dragged) positions outrank the simulation and
     are snapped back when the pass finishes; if the user has not panned,
     zoomed or dragged, the settled layout re-frames the view.

     Scatter is per-node and once only: automatic view updates (LOD changes,
     rescans, scope switches) keep already-arranged nodes where they are and
     only scatter newcomers, so the chart updates in place. An explicit seed
     (Rearrange, Reset) scatters everything into a fresh arrangement. */
  const runRefinement = useCallback((instance: Core, currentView: GraphView, seed?: string) => {
    if (!shouldRefine(currentView.clusters.length)) return
    const generation = currentView.generation ?? `${currentView.level}:${currentView.scope ?? 'vault'}`
    const spread = scatterSpread(currentView.clusters.length)
    const scatterAll = seed !== undefined
    instance.nodes().forEach(node => {
      const id = node.id()
      if (!scatterAll && arrangedNodesRef.current.has(id)) return
      node.position(scatterPosition(id, seed ?? generation, spread))
      arrangedNodesRef.current.add(id)
    })
    const layout = instance.layout(fcoseOptions(() => {
      /* Round the silhouette: collapse the outer tail toward the 90th-
         percentile radius before hand-placed positions are re-applied. */
      const tightened = separateGroups(tightenClusters(
        instance.nodes().map(node => ({ ...node.position(), group: String(node.data('group') ?? '') })),
        0.3,
      ))
      const compressed = compressRadii(tightened)
      /* Mirror the rendered disc: width mapData(0,24,11,32) halved plus the
         2px border, so the collision target matches what the canvas draws. */
      const radii = instance.nodes().map(node => 7.5 + (Math.min((node.data('degree') as number) ?? 0, 24) / 24) * 10.5)
      const separated = resolveOverlaps(compressed, radii)
      /* The separation pass pushes clumps outward and smears the disc, so
         re-compress the tail, then run a tight-gap pass that only repairs
         whatever the compression reintroduced — the round silhouette wins
         and overlaps stay at zero. */
      const rounded = compressRadii(separated)
      const final = resolveOverlaps(rounded, radii, 512, 2)
      instance.nodes().forEach((node, index) => { node.position(final[index]) })
      /* Record link length so the edge style can fade cross-cluster spans
         and keep the gaps between knots clean. */
      instance.edges().forEach(edge => {
        const source = edge.source().position()
        const target = edge.target().position()
        edge.data('span', Math.hypot(source.x - target.x, source.y - target.y))
      })
      const pinned = loadPositionOverrides(generation)
      Object.entries(pinned).forEach(([id, position]) => {
        instance.getElementById(id).forEach(node => { node.position(position) })
      })
      const refined = buildCoastalPlacement(
        currentView.clusters.map(cluster => ({ id: cluster.id, scope: cluster.scope, kind: cluster.kind })),
        currentView.edges,
        pinned,
      )
      setIslands(islandsFromFinalPositions(instance, refined.islands))
      if (!userInteractedRef.current) {
        suppressViewportHandlingRef.current = true
        instance.fit(instance.nodes(), 72)
        syncViewport()
        suppressViewportHandlingRef.current = false
      }
    }))
    layout.run()
  }, [syncViewport])

  useEffect(() => {
    const chart = chartContainer.current
    if (!chart || typeof document === 'undefined') return
    const onFullscreenChange = () => {
      const entering = document.fullscreenElement === chart
      setFullScreen(entering)
      if (fullscreenFrameRef.current !== null) window.cancelAnimationFrame(fullscreenFrameRef.current)
      fullscreenFrameRef.current = window.requestAnimationFrame(() => {
        fullscreenFrameRef.current = null
        if (chartContainer.current !== chart) return
        const instance = coreRef.current
        instance?.resize()
        if (!instance) return
        if (entering && !fullscreenViewportRef.current) {
          fullscreenViewportRef.current = { pan: instance.pan(), zoom: instance.zoom() }
          suppressViewportHandlingRef.current = true
          instance.fit(instance.nodes(), 72)
          syncViewport()
          suppressViewportHandlingRef.current = false
        } else if (!entering && fullscreenViewportRef.current) {
          const previous = fullscreenViewportRef.current
          fullscreenViewportRef.current = null
          suppressViewportHandlingRef.current = true
          instance.pan(previous.pan)
          instance.zoom(previous.zoom)
          syncViewport()
          suppressViewportHandlingRef.current = false
        }
      })
    }
    document.addEventListener('fullscreenchange', onFullscreenChange)
    return () => {
      document.removeEventListener('fullscreenchange', onFullscreenChange)
      if (fullscreenFrameRef.current !== null) window.cancelAnimationFrame(fullscreenFrameRef.current)
      fullscreenFrameRef.current = null
    }
  }, [syncViewport])

  /* Create the core exactly once. */
  useEffect(() => {
    if (!container.current || coreRef.current) return
    const instance = cytoscape({
      container: container.current,
      elements: [],
      layout: { name: 'null' },
      minZoom: MIN_ZOOM,
      maxZoom: MAX_ZOOM,
      /* Large-graph rendering: cap the backing store on high-DPI screens and
         swap edges for a cached texture while panning, so thousands of links
         stay smooth instead of redrawing every frame. */
      pixelRatio: Math.min(window.devicePixelRatio || 1, 2),
      hideEdgesOnViewport: true,
      textureOnViewport: true,
      style: computeStyles(small, folderColors),
    })
    coreRef.current = instance
    const traversalController = new LiveTraversalController(instance, {
      reducedMotion,
      nodeIdForPath: path => {
        const current = viewRef.current
        if (!current) return undefined
        return current.clusters
          .filter(cluster => path === cluster.scope || path.startsWith(`${cluster.scope}/`))
          .sort((left, right) => right.scope.length - left.scope.length)[0]?.id
      },
      edgeIdForEvent: event => {
        const current = viewRef.current
        if (!current || !event.source_path || !event.target_path || !event.edge_type) return undefined
        const resolve = (path: string) => {
          return current.clusters
            .filter(cluster => path === cluster.scope || path.startsWith(`${cluster.scope}/`))
            .sort((left, right) => right.scope.length - left.scope.length)[0]?.id
        }
        const source = resolve(event.source_path)
        const target = resolve(event.target_path)
        if (!source || !target) return undefined
        const matches = current.edges.filter(edge => edge.source === source && edge.target === target && edge.edge_type === event.edge_type)
        return matches.length === 1 ? matches[0].id : undefined
      },
    })
    traversalControllerRef.current = traversalController
    instance.on('tap', 'node', event => {
      const id = event.target.id()
      const selectedNode = instance.getElementById(id)
      const connectedIds = new Set([id])
      instance.edges().forEach(edge => {
        const source = String(edge.data('source'))
        const target = String(edge.data('target'))
        if (source === id || target === id) {
          connectedIds.add(source)
          connectedIds.add(target)
        }
      })
      const allElements = instance.elements()
      allElements.removeClass('is-muted is-neighbor')
      allElements.addClass('is-muted')
      const neighborhood = instance.elements().filter(element => {
        const elementId = element.id()
        return connectedIds.has(elementId) || (element.data('source') === id) || (element.data('target') === id)
      })
      neighborhood.removeClass('is-muted')
      neighborhood.addClass('is-neighbor')
      selectedNode.removeClass('is-muted')
      selectedNode.addClass('is-neighbor')
      setSelected(viewRef.current?.clusters.find(cluster => cluster.id === id) ?? null)
    })
    instance.on('tap', event => {
      if (event.target === instance) {
        instance.elements().removeClass('is-muted is-neighbor')
        setSelected(null)
      }
    })
     instance.on('pan zoom', syncViewport)
    instance.on('grab', 'node', event => {
      const node = event.target
      const activeFrame = momentumFramesRef.current.get(node.id())
      if (activeFrame !== undefined) window.cancelAnimationFrame(activeFrame)
      momentumFramesRef.current.delete(node.id())
      draggingRef.current.add(node.id())
      dragSamplesRef.current.set(node.id(), [{ ...node.position(), time: performance.now() }])
    })
    instance.on('drag position', 'node', event => {
      const node = event.target
      if (!draggingRef.current.has(node.id())) return
      const samples = dragSamplesRef.current.get(node.id()) ?? []
      samples.push({ ...node.position(), time: performance.now() })
      dragSamplesRef.current.set(node.id(), samples.slice(-4))
    })
    instance.on('dragfree', 'node', event => {
      const node = event.target
      const currentView = viewRef.current
      if (!currentView) return
      const generation = currentView.generation ?? `${currentView.level}:${currentView.scope ?? 'vault'}`
      userInteractedRef.current = true
      draggingRef.current.delete(node.id())
      const samples = dragSamplesRef.current.get(node.id()) ?? []
      dragSamplesRef.current.delete(node.id())
      const settled = settleOneHop(
        Object.fromEntries(instance.nodes().map(candidate => [candidate.id(), candidate.position()])),
        currentView.edges,
        node.id(),
      )
      Object.entries(settled).forEach(([id, position]) => {
        instance.getElementById(id).forEach(candidate => { candidate.position(position) })
      })
      restingPositionsRef.current = { ...restingPositionsRef.current, ...settled }
      Object.entries(settled).forEach(([id, position]) => savePositionOverride(generation, id, position))
      if (reducedMotionRef.current || samples.length < 2) return
      const first = samples[0]
      const last = samples[samples.length - 1]
      const dt = Math.max(16, last.time - first.time)
      const velocity = { x: (last.x - first.x) / dt, y: (last.y - first.y) / dt }
      const started = performance.now()
      const frame = (time: number) => {
        const elapsed = time - started
        const progress = Math.min(1, elapsed / 280)
        const damping = Math.pow(1 - progress, 2)
        const current = node.position()
        const next = { x: current.x + velocity.x * 16 * damping, y: current.y + velocity.y * 16 * damping }
        node.position(next)
        const affected = settleOneHop(Object.fromEntries(instance.nodes().map(candidate => [candidate.id(), candidate.position()])), currentView.edges, node.id(), 18)
        Object.entries(affected).forEach(([id, position]) => instance.getElementById(id).forEach(candidate => { candidate.position(position) }))
        restingPositionsRef.current = { ...restingPositionsRef.current, ...affected }
        Object.entries(affected).forEach(([id, position]) => savePositionOverride(generation, id, position))
        if (progress < 1) momentumFramesRef.current.set(node.id(), window.requestAnimationFrame(frame))
        else momentumFramesRef.current.delete(node.id())
      }
      momentumFramesRef.current.set(node.id(), window.requestAnimationFrame(frame))
    })
    syncViewport()
    return () => {
      if (levelDebounceRef.current !== null) window.clearTimeout(levelDebounceRef.current)
      requestControllerRef.current?.abort()
      traversalController.dispose()
      traversalControllerRef.current = null
      momentumFramesRef.current.forEach(frame => window.cancelAnimationFrame(frame))
      momentumFramesRef.current.clear()
      instance.destroy()
      coreRef.current = null
    }
  }, [syncViewport])

  useEffect(() => { traversalControllerRef.current?.setReducedMotion(reducedMotion) }, [reducedMotion])

  /* Ambient motion layer: one canvas above the graph, one rAF loop, particles
     travelling along links so the web reads as alive between events. */
  useEffect(() => {
    const canvas = motionCanvasRef.current
    if (!canvas || typeof document === 'undefined') return
    /* jsdom and other headless environments have no 2d context: without a
       real one the rAF loop would spin (and starve fake-timer tests) for
       nothing. Browsers always return a context here. */
    if (!canvas.getContext('2d')) return
    const layer = new GraphMotionLayer(canvas, () => coreRef.current)
    layer.setReducedMotion(reducedMotionRef.current)
    motionLayerRef.current = layer
    layer.start()
    return () => {
      layer.stop()
      motionLayerRef.current = null
    }
  }, [])

  /* A traversal event is a real link being used: send a bright particle down
     it so the viewer sees exactly which connection the activity rode. */
  const spawnTraversalBurst = (event: LiveTraversalEvent) => {
    const layer = motionLayerRef.current
    const instance = coreRef.current
    const current = viewRef.current
    if (!layer || !instance || !current || reducedMotionRef.current) return
    const resolve = (path?: string) => {
      if (!path) return undefined
      return current.clusters
        .filter(cluster => path === cluster.scope || path.startsWith(`${cluster.scope}/`))
        .sort((left, right) => right.scope.length - left.scope.length)[0]?.id
    }
    const source = resolve(event.source_path)
    const target = resolve(event.target_path)
    if (!source || !target) return
    const burst = {
      color: event.mode === 'write' ? '#e27036' : '#62e8f2',
      alpha: 0.85,
      width: 2.4,
      duration: 900,
    }
    const edge = current.edges.find(candidate => candidate.source === source && candidate.target === target)
    const edgeElement = edge ? instance.getElementById(edge.id) : instance.collection()
    if (edgeElement.length) {
      layer.spawn({ source: edgeElement.source().position(), target: edgeElement.target().position(), ...burst })
      return
    }
    const sourceNode = instance.getElementById(source)
    const targetNode = instance.getElementById(target)
    if (sourceNode.length && targetNode.length) {
      layer.spawn({ source: sourceNode[0].position(), target: targetNode[0].position(), ...burst })
    }
  }

  useEffect(() => { coreRef.current?.style(computeStyles(small, folderColors)) }, [small, folderColors])

  useEffect(() => {
    if (!reducedMotion) return
    const current = pulseRef.current
    if (!current) return
    current.motionDisabled = true
    current.elements.forEach(elements => {
      elements.stop().removeStyle('opacity border-width')
    })
  }, [reducedMotion])

  /* Traversal is deliberately separate from the activity history stream. */
  useEffect(() => {
    if (publicGraphOnly) return
    if (typeof EventSource === 'undefined') return
    const stream = new EventSource('/api/v1/graph/traversal/stream')
    stream.onopen = () => setTraversalError(false)
    stream.onerror = () => setTraversalError(true)
    const onTraversal = (event: Event) => {
      try {
        const parsed = JSON.parse((event as MessageEvent).data) as LiveTraversalEvent
        traversalControllerRef.current?.apply(parsed)
        spawnTraversalBurst(parsed)
      } catch { /* ignore malformed events */ }
    }
    stream.addEventListener('traversal', onTraversal)
    return () => { stream.removeEventListener('traversal', onTraversal); stream.close(); setTraversalError(false) }
  }, [publicGraphOnly])

  /* Apply view data without a global layout. Every node stays draggable. */
  useEffect(() => {
    const instance = coreRef.current
    if (!instance || !view) return
    /* A fresh view is a fresh arrangement: any earlier pan/zoom/drag must not
       suppress the settle re-frame of the new organic layout. */
    userInteractedRef.current = false
    const { placement, generation } = applyView(instance, view)
    traversalControllerRef.current?.flush()
    if (!initialWholeVaultLayoutRef.current) {
      /* The first view is the only automatic viewport adjustment. Cytoscape's
         fit emits pan/zoom events, so keep those events out of LOD handling. */
      suppressViewportHandlingRef.current = true
      instance.fit(instance.nodes(), 72)
      syncViewport()
      suppressViewportHandlingRef.current = false
    }
    setIslands(placement.islands)
    restingPositionsRef.current = { ...restingPositionsRef.current, ...placement.positions }
    initialWholeVaultLayoutRef.current = true
    /* Scatter first, refine a frame later: geometry lands first, organic
       clusters right after. Cleared if the view is replaced before it runs. */
    const refineTimer = window.setTimeout(() => {
      if (coreRef.current === instance) runRefinement(instance, view)
    }, 0)
    return () => window.clearTimeout(refineTimer)
  }, [view, runRefinement])

  /* Trace only the target and its directly connected route. No layout or viewport
     work happens here: activity is a visual signal layered over stable positions. */
  useEffect(() => {
    const instance = coreRef.current
    if (!instance || !view) return
    const latest = events.slice().reverse().find(event => event.event_type === 'memory_access')
    const previous = pulseRef.current
    if (previous && (previous.view !== view || previous.eventId !== latest?.id)) {
      previous.cancelled = true
      if (previous.timer !== null) window.clearTimeout(previous.timer)
      previous.elements.forEach(elements => {
        elements.stop().removeStyle('opacity border-width')
        elements.removeClass('activity-glow activity-read activity-write activity-scan activity-propose activity-default activity-beacon route-trace route-read route-write route-scan route-propose route-default')
      })
      pulseRef.current = null
    }
    if (!latest) return
    if (lastEventId.current === latest.id) return
    const payload = latest.payload as Record<string, string>
    const targetPath = payload.path ?? payload.note_path ?? payload.scope ?? ''
    if (!targetPath) return
    const target = view.clusters.filter(cluster => targetPath === cluster.scope || targetPath.startsWith(`${cluster.scope}/`)).sort((a, b) => b.scope.length - a.scope.length)[0]
    const matches = instance.nodes().filter(n => n.id() === target?.id)
    if (!matches.length) return
    lastEventId.current = latest.id
    const targetIds = new Set(matches.map(node => node.id()))
    const routeEdges = instance.edges().filter(edge => targetIds.has(String(edge.data('source'))) || targetIds.has(String(edge.data('target'))))
    const routeNodeIds = new Set([...targetIds, ...routeEdges.map(edge => String(edge.data('source'))), ...routeEdges.map(edge => String(edge.data('target')))])
    const routeNodes = instance.nodes().filter(node => routeNodeIds.has(node.id()))
    const prev = pulseRef.current
    if (prev) {
      prev.cancelled = true
      if (prev.timer !== null) window.clearTimeout(prev.timer)
      prev.elements.forEach(elements => {
        elements.stop().removeStyle('opacity border-width')
        elements.removeClass('activity-glow activity-read activity-write activity-scan activity-propose activity-default activity-beacon route-trace route-read route-write route-scan route-propose route-default')
      })
    }
    const reduced = reducedMotionRef.current
    const duration = reduced ? 0 : 260
    const handle = { cancelled: false, motionDisabled: reduced, eventId: latest.id, view, elements: [routeNodes, routeEdges], timer: null as number | null }
    pulseRef.current = handle
    matches.addClass('activity-glow')
    routeNodes.addClass('route-trace')
    routeEdges.addClass('route-trace')
    const kind = eventToKind(latest.event_type, payload.action)
    matches.addClass(`activity-${kind}`)
    routeEdges.addClass(`route-${kind}`)
    if (kind === 'write' || kind === 'scan') matches.addClass('activity-beacon')
    if (!reduced) {
      routeNodes.animate({ style: { opacity: 1 } as Record<string, unknown>, duration })
      routeEdges.animate({ style: { opacity: 1 } as Record<string, unknown>, duration })
    }
    if (!reduced && (kind === 'write' || kind === 'scan')) {
      matches.animate({ style: { 'border-width': 6, opacity: 0.65 } as Record<string, unknown>, duration })
    }
    const midTimer = window.setTimeout(() => {
      if (handle.cancelled) return
      if (!handle.motionDisabled && !reducedMotionRef.current) {
        routeNodes.animate({ style: { opacity: 1 } as Record<string, unknown>, duration })
        routeEdges.animate({ style: { opacity: 0.4 } as Record<string, unknown>, duration })
        if (kind === 'write' || kind === 'scan') matches.animate({ style: { 'border-width': 2, opacity: 1 } as Record<string, unknown>, duration })
      }
    }, duration)
    handle.timer = window.setTimeout(() => {
      if (handle.cancelled) return
      window.clearTimeout(midTimer)
        routeEdges.stop()
        routeNodes.removeStyle('opacity border-width')
        routeEdges.removeStyle('opacity border-width')
       matches.removeClass('activity-glow activity-read activity-write activity-scan activity-propose activity-default activity-beacon')
       routeNodes.removeClass('route-trace')
       routeEdges.removeClass('route-trace route-read route-write route-scan route-propose route-default')
       if (pulseRef.current === handle) pulseRef.current = null
     }, 900)
  }, [events, view])

  /* Cleanup pulse on unmount. */
  useEffect(() => () => {
    const prev = pulseRef.current
    if (prev) {
      prev.cancelled = true
      if (prev.timer !== null) window.clearTimeout(prev.timer)
      prev.elements.forEach(elements => {
        elements.stop().removeStyle('opacity border-width')
        elements.removeClass('activity-glow activity-read activity-write activity-scan activity-propose activity-default activity-beacon route-trace route-read route-write route-scan route-propose route-default')
      })
    }
  }, [])

  const zoomBy = (factor: number) => {
    const instance = coreRef.current
    if (!instance) return
    const currentZoom = typeof instance.zoom === 'function' ? instance.zoom() : viewportRef.current.zoom
    instance.zoom(Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, currentZoom * factor)))
  }
  const selectCluster = async (cluster: GraphCluster) => { scopeRef.current = cluster.scope; setScope(cluster.scope); setSelected(cluster); await loadView(2, cluster.scope) }
  const handleRescan = async () => {
    if (scanning) return
    setScanning(true); setError('')
    try {
      const before = await api<{ last_scan_completed_at?: string | null }>('/api/v1/status')
      if (!mountedRef.current) return
      await api('/api/v1/scan', { method: 'POST' })
      if (!mountedRef.current) return
      let status: { indexed_notes?: number; diagnostics?: number; last_scan_completed_at?: string | null } | undefined
      for (let poll = 0; poll < 60; poll += 1) {
        await new Promise<void>(resolve => {
          scanTimeoutRef.current = window.setTimeout(() => {
            scanTimeoutRef.current = null
            resolve()
          }, 1000)
        })
        if (!mountedRef.current) return
        status = await api<{ indexed_notes?: number; diagnostics?: number; last_scan_completed_at?: string | null }>('/api/v1/status')
        if (!mountedRef.current) return
        if (status.last_scan_completed_at && status.last_scan_completed_at !== before.last_scan_completed_at) break
        status = undefined
      }
      if (!status) throw new Error('Scan is still running. Try again shortly.')
      notify({ message: 'Memory chart refreshed', severity: 'success' })
      onRefresh?.()
      await loadView(viewRef.current?.level ?? 2, scopeRef.current)
    } catch (e) {
      if (mountedRef.current) {
        setError(e instanceof Error ? e.message : 'rescan failed')
        notify({ message: 'Chart rescan failed', severity: 'error' })
      }
    } finally { if (mountedRef.current) setScanning(false) }
  }
  const chartGeneration = (currentView: GraphView) => currentView.generation ?? `${currentView.level}:${currentView.scope ?? 'vault'}`
  const rearrangeChart = () => {
    const instance = coreRef.current
    const currentView = viewRef.current
    if (!instance || !currentView) return
    const generation = chartGeneration(currentView)
    /* Rearrange is a local reset with a fresh seed. Clear drag overrides first
       so the freshly computed placement is also what the next chart refresh uses. */
    clearPositionOverrides(generation)
    rearrangeNonceRef.current += 1
    const { placement } = applyView(instance, currentView, `rearrange-${rearrangeNonceRef.current}`)
    instance.nodes().forEach(node => {
      const position = placement.positions[node.id()]
      if (position) node.position(position)
    })
    restingPositionsRef.current = { ...restingPositionsRef.current, ...placement.positions }
    setIslands(islandsFromFinalPositions(instance, placement.islands))
    setLayoutRevision(revision => revision + 1)
    /* The button itself is the interaction — the freshly scattered arrangement
       should re-frame the view once fcose settles it. */
    userInteractedRef.current = false
    runRefinement(instance, currentView, `rearrange-${rearrangeNonceRef.current}`)
    notify({ message: 'Chart layout rearranged', severity: 'success' })
  }
  const resetChartLayout = () => {
    const instance = coreRef.current
    const currentView = viewRef.current
    if (!instance || !currentView) return
    const generation = chartGeneration(currentView)
    clearPositionOverrides(generation)
    const { placement } = applyView(instance, currentView)
    instance.nodes().forEach(node => {
      const position = placement.positions[node.id()]
      if (position) node.position(position)
    })
    setIslands(placement.islands)
    suppressViewportHandlingRef.current = true
    instance.fit(instance.nodes(), 72)
    syncViewport()
    suppressViewportHandlingRef.current = false
    /* Reset restores the default arrangement: the deterministic scatter for
       this generation, refined back into organic clusters. For graphs too
       large to refine the coastal placement above stands as-is. */
    userInteractedRef.current = false
    runRefinement(instance, currentView, generation)
    notify({ message: 'Chart layout reset', severity: 'success' })
  }
  const toggleFolderColors = () => {
    const next = !folderColors
    setFolderColors(next)
    try { window.localStorage.setItem(FOLDER_COLOR_KEY, next ? '1' : '0') } catch { /* storage unavailable */ }
  }
  const toggleFullscreen = async () => {
    const chart = chartContainer.current
    if (!chart || typeof document === 'undefined') return
    try {
      if (document.fullscreenElement === chart) {
        if (typeof document.exitFullscreen === 'function') await document.exitFullscreen()
      } else if (typeof chart.requestFullscreen === 'function') {
        await chart.requestFullscreen()
      }
    } catch {
      /* Fullscreen is optional; browsers can reject it without affecting the chart. */
    }
  }
  const chartHeight = '100dvh'

  /* The activity stream is supplied oldest first. */
  const latestActivity = events.slice().reverse().find(event => event.event_type === 'memory_access')
  const colorGroupList = colorGroups((view?.clusters ?? []).map(cluster => cluster.scope))
  const folderGroups = [...new Set(colorGroupList.map(group => group.split('/')[0]))].sort()
  const folderTintMap = folderColorMap(colorGroupList)
  /* Legend mirrors the node colours: top-level folders as headers, with
     their split subfolders listed beneath when a folder was subdivided. */
  const folderLegendEntries = folderGroups.flatMap(folder => {
    const rows = colorGroupList
      .filter(group => group === folder || group.startsWith(`${folder}/`))
      .sort()
    if (rows.length > 1) {
      return [
        { key: folder, label: folder, tint: undefined as string | undefined },
        ...rows.map(row => ({
          key: row,
          label: row.slice(folder.length + 1),
          tint: folderTintMap.get(row),
        })),
      ]
    }
    return [{ key: folder, label: folder, tint: folderTintMap.get(folder) }]
  })

  return <Box className="atlas-workspace" component="section" aria-label="Memory chart workspace" sx={{ width: '100%', maxWidth: 'none', mx: 'auto' }}>
    {error && <Box sx={{ mb: 1, p: 1.5, borderRadius: 6, background: 'rgba(240, 128, 114, .1)', border: '1px solid rgba(240, 128, 114, .3)', color: '#f08072', fontSize: 13, display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}><span>{error}</span><Button size="small" onClick={() => loadView(view?.level ?? 2, scope)} sx={{ color: '#f08072', fontSize: 12 }}>Retry</Button></Box>}
     <Typography component="h1" className="sr-only">Memory Chart</Typography>
         <Paper ref={chartContainer} className="tide-atlas" sx={{ position: 'relative', height: chartHeight, width: '100vw', overflow: 'hidden', bgcolor: 'transparent', border: 0, borderRadius: 0 }}>
       {/* Cytoscape graph */}
       <Box ref={container} role="application" tabIndex={0} aria-label="Tide Atlas memory chart. Pan and zoom to explore notes." sx={{ position: 'absolute', inset: 0, cursor: 'grab', '&:active': { cursor: 'grabbing' } }} />
       {/* Motion overlay: particles travelling along links (ambient flow and
           traversal bursts). Pointer-transparent, above the graph, below the
           vignette so the depth shading still darkens the periphery. */}
       <canvas ref={motionCanvasRef} className="atlas-motion" aria-hidden style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', pointerEvents: 'none', zIndex: 1 }} />
       {/* Depth vignette: darkens the chart periphery so the lit beads read
           as sitting in space rather than on a flat sheet. Pointer-transparent. */}
       <Box aria-hidden sx={{ position: 'absolute', inset: 0, pointerEvents: 'none', zIndex: 2, background: 'radial-gradient(ellipse at center, rgba(0,0,0,0) 42%, rgba(8,9,12,0.28) 74%, rgba(6,7,10,0.55) 100%)' }} />
        {!error && view && view.clusters.length === 0 && <Box role="status" aria-live="polite"><Typography component="h2" className="atlas-empty-state">{publicGraphOnly ? 'No notes to display. Browse ledger entries.' : 'No notes to display. Browse ledger entries or rescan.'}</Typography></Box>}
       <Box className="atlas-readout" aria-label="Chart totals"><span><strong>{view?.clusters.reduce((total, cluster) => total + cluster.member_count, 0) ?? '—'}</strong> NOTES</span><i /><span><strong>{view?.edges.length ?? '—'}</strong> LINKS</span><i /><span><strong>{folderGroups.length || '—'}</strong> COLLECTIONS</span></Box>

      {/* Controls — top-left */}
        <Stack className="atlas-controls glass-panel" component="nav" aria-label="Chart controls" direction="row" spacing={.5} sx={{ position: 'absolute', top: 14, right: 14, zIndex: 3 }} data-layout-revision={layoutRevision}>
          <Tooltip title="Zoom in"><IconButton aria-label="Zoom in" onClick={() => zoomBy(1.25)} sx={{ color: 'rgba(233, 243, 242, .7)', border: 1, borderColor: 'rgba(118, 163, 174, .25)', borderRadius: 1, background: 'rgba(10, 16, 22, .6)', backdropFilter: 'blur(6px)', '&:hover': { borderColor: 'rgba(230, 191, 105, .4)', background: 'rgba(230, 191, 105, .08)' } }}><Add sx={{ fontSize: 16 }} /></IconButton></Tooltip>
          <Tooltip title="Zoom out"><IconButton aria-label="Zoom out" onClick={() => zoomBy(.8)} sx={{ color: 'rgba(233, 243, 242, .7)', border: 1, borderColor: 'rgba(118, 163, 174, .25)', borderRadius: 1, background: 'rgba(10, 16, 22, .6)', backdropFilter: 'blur(6px)', '&:hover': { borderColor: 'rgba(230, 191, 105, .4)', background: 'rgba(230, 191, 105, .08)' } }}><Remove sx={{ fontSize: 16 }} /></IconButton></Tooltip>
          <Tooltip title="Rearrange layout"><IconButton aria-label="Rearrange layout" onClick={rearrangeChart} sx={{ color: 'rgba(233, 243, 242, .7)', border: 1, borderColor: 'rgba(118, 163, 174, .25)', borderRadius: 1, background: 'rgba(10, 16, 22, .6)', backdropFilter: 'blur(6px)', '&:hover': { borderColor: 'rgba(230, 191, 105, .4)', background: 'rgba(230, 191, 105, .08)' } }}><Shuffle sx={{ fontSize: 16 }} /></IconButton></Tooltip>
          <Tooltip title="Reset view"><IconButton aria-label="Reset view" onClick={resetChartLayout} sx={{ color: 'rgba(233, 243, 242, .7)', border: 1, borderColor: 'rgba(118, 163, 174, .25)', borderRadius: 1, background: 'rgba(10, 16, 22, .6)', backdropFilter: 'blur(6px)', '&:hover': { borderColor: 'rgba(230, 191, 105, .4)', background: 'rgba(230, 191, 105, .08)' } }}><CenterFocusStrong sx={{ fontSize: 16 }} /></IconButton></Tooltip>
          <Tooltip title={folderColors ? 'Node colours: folders — switch to monochrome' : 'Node colours: monochrome — switch to folders'}><IconButton aria-label="Toggle node colours between monochrome and folders" aria-pressed={folderColors} onClick={toggleFolderColors} sx={{ color: 'rgba(233, 243, 242, .7)', border: 1, borderColor: 'rgba(118, 163, 174, .25)', borderRadius: 1, background: 'rgba(10, 16, 22, .6)', backdropFilter: 'blur(6px)', '&:hover': { borderColor: 'rgba(230, 191, 105, .4)', background: 'rgba(230, 191, 105, .08)' } }}>{folderColors ? <Palette sx={{ fontSize: 16 }} /> : <PaletteOutlined sx={{ fontSize: 16 }} />}</IconButton></Tooltip>
          {!publicGraphOnly && <Tooltip title={scanning ? 'Rescan in progress' : 'Rescan'}><span><IconButton aria-label="Rescan" aria-busy={scanning} disabled={scanning} onClick={() => void handleRescan()} sx={{ color: 'rgba(233, 243, 242, .7)', border: 1, borderColor: 'rgba(118, 163, 174, .25)', borderRadius: 1, background: 'rgba(10, 16, 22, .6)', '&:hover': { borderColor: 'rgba(230, 191, 105, .4)', background: 'rgba(230, 191, 105, .08)' } }}><Refresh sx={{ fontSize: 16 }} /></IconButton></span></Tooltip>}
          <Tooltip title={fullScreen ? 'Exit fullscreen' : 'Enter fullscreen'}><IconButton aria-label={fullScreen ? 'Exit fullscreen' : 'Enter fullscreen'} onClick={toggleFullscreen} sx={{ color: 'rgba(233, 243, 242, .7)', border: 1, borderColor: 'rgba(118, 163, 174, .25)', borderRadius: 1, background: 'rgba(10, 16, 22, .6)', backdropFilter: 'blur(6px)', '&:hover': { borderColor: 'rgba(230, 191, 105, .4)', background: 'rgba(230, 191, 105, .08)' } }}>{fullScreen ? <Close sx={{ fontSize: 16 }} /> : <Fullscreen sx={{ fontSize: 16 }} />}</IconButton></Tooltip>
      </Stack>


      <Box className="atlas-bottom-dock">
      {/* Legend — bottom-left */}
       <Box className="atlas-legend glass-panel">
         {folderColors && folderGroups.length > 0 && <>
           <Box className="legend-heading">FOLDERS</Box>
           <Box sx={{ maxHeight: '32vh', overflowY: 'auto', pr: 0.5 }}>
             {folderLegendEntries.map(entry => entry.tint
               ? <Box className="legend-item" key={entry.key}>
                 <Box className="legend-dot" sx={{ background: entry.tint, boxShadow: `0 0 5px ${entry.tint}` }} />
                 <span>{entry.label}</span>
               </Box>
               : <Box className="legend-heading" key={entry.key} sx={{ opacity: 0.75, marginTop: entry.key === folderGroups[0] ? 0 : 0.75 }}>{entry.label}</Box>)}
           </Box>
           <Box sx={{ borderTop: '1px solid rgba(232,228,216,.14)', marginY: 1 }} />
         </>}
         <Box className="legend-item"><Box className="legend-dot read" /><span>read</span></Box>
        <Box className="legend-item"><Box className="legend-dot write" /><span>write</span></Box>
        <Box className="legend-item"><Box className="legend-dot scan" /><span>scan</span></Box>
        <Box className="legend-item"><Box className="legend-dot propose" /><span>propose</span></Box>
        <Box className="legend-item"><Box className="legend-dot memory" /><span>memory</span></Box>
        <Box className="legend-item" sx={{ mt: .5, pt: .5, borderTop: '1px solid rgba(118,163,174,.15)' }}><Box sx={{ width: 10, height: 10, borderRadius: '50%', background: 'rgba(84, 110, 122, .6)', border: '1px solid rgba(84, 110, 122, .8)' }} /><span>file</span></Box>
         <Box className="legend-item"><Box sx={{ width: 10, height: 10, transform: 'rotate(45deg)', background: 'rgba(200, 216, 214, .34)', border: '1px solid rgba(200, 216, 214, .72)' }} /><span>index</span></Box>
       </Box>
       {!publicGraphOnly && <Box component="section" className="activity-queue" aria-label="Latest activity" sx={{ bgcolor: 'background.paper', color: 'text.primary', borderColor: 'divider' }}>
        {latestActivity ? <div className="activity-queue-item">
          <span className="activity-queue-detail"><span className="activity-queue-action">{latestActivity.payload.action === 'query_result' ? 'Query result' : latestActivity.payload.action === 'explicit_read' ? 'Explicit read' : 'Memory access'}</span><span className="activity-queue-path">{activityTarget(latestActivity)}</span>{activityScope(latestActivity) && <span className="activity-queue-scope">{activityScope(latestActivity)}</span>}</span>
        </div> : <p className="activity-queue-empty">No recent activity</p>}
       </Box>}
       </Box>

      </Paper>
      <Box component="details" className="atlas-feature-browser" sx={{ mt: 1.5, color: 'text.secondary', fontSize: 13, '& summary': { cursor: 'pointer', py: 1 }, '& ol': { maxHeight: 240, overflowY: 'auto', pl: 3 }, '& button': { color: 'text.primary', background: 'transparent', border: 0, textAlign: 'left', cursor: 'pointer', py: 1, px: 1, overflowWrap: 'anywhere' }, '& button:hover': { textDecoration: 'underline' } }}>
       <summary>Browse ledger entries</summary>
       {!view ? <p>Loading ledger entries…</p> : view.clusters.length === 0 ? <p>No ledger entries available.</p> : <ol>
        {[...view.clusters].sort((a, b) => a.scope.localeCompare(b.scope)).map(cluster => <li key={cluster.id}><button type="button" onClick={() => view.level === 2 ? setSelected(cluster) : void selectCluster(cluster)}>{cluster.label} · {cluster.scope}</button></li>)}
      </ol>}
    </Box>
    {/* Node detail drawer */}
    <Drawer anchor={small ? 'bottom' : 'right'} open={Boolean(selected)} onClose={() => setSelected(null)} PaperProps={{ sx: { p: 3, width: small ? '100%' : 360, maxHeight: small ? '70vh' : '100%', bgcolor: 'background.paper', borderLeft: small ? 0 : 1, borderTop: small ? 1 : 0, borderColor: 'divider' } }}>
      {selected && <Box component="section" aria-label="Selected chart feature">
        <Stack direction="row" justifyContent="space-between" alignItems="start">
          <Box>
            <Typography variant="overline" color="primary">{selected.kind} · SURVEYED</Typography>
         <Typography variant="h3">{selected.label}</Typography>
          </Box>
          <IconButton aria-label="Close inspector" onClick={() => setSelected(null)} sx={{ color: 'text.secondary' }}><Close /></IconButton>
        </Stack>
        <Typography sx={{ mt: 2 }} color="text.secondary">{selected.member_count} {selected.member_count === 1 ? 'note' : 'notes'} in this bearing.</Typography>
        <Typography variant="body2" sx={{ mt: 1, fontFamily: '"IBM Plex Mono", monospace', overflowWrap: 'anywhere', color: 'text.secondary' }}>{selected.scope}</Typography>
        {view?.level !== 2 && <Button fullWidth sx={{ mt: 3, fontWeight: 600 }} variant="contained" onClick={() => selectCluster(selected)}>Enter archive</Button>}
      </Box>}
    </Drawer>
  </Box>
}
