import { describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { TideAtlas, activityTarget, colorGroups, folderColorMap, readableActivityType, relativeActivityTime, topLevelFolder } from '../TideAtlas'
import { cytoscapeMock, emitMockEvent, setMockZoom } from '../test/cytoscape-mock'
import { ToastProvider } from '../ToastProvider'

const cluster = (id: string, scope: string, label = id) => ({ id, label, kind: 'file', type_counts: { file: 1 }, member_count: 1, scope })
const view = (level: number, scope: string | null, clusters = [cluster('harbor', 'AI')]) => ({ level, scope, clusters, edges: [], generation: `level-${level}` })

function mockAtlas(responses: unknown[]) {
  let viewCall = 0
  let statusCall = 0
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if (url.includes('/api/v1/settings')) return { ok: true, json: async () => ({ theme: { preset: 'deepwater' } }) } as Response
    if (url.includes('/api/v1/graph/view')) return { ok: true, json: async () => responses[Math.min(viewCall++, responses.length - 1)] } as Response
    if (url.includes('/api/v1/scan')) return { ok: true, json: async () => ({ accepted: true }) } as Response
    if (url.includes('/api/v1/status')) {
      const completedAt = statusCall++ === 0 ? '2026-11-28T00:00:00Z' : '2026-11-29T00:00:01Z'
      return { ok: true, json: async () => ({ last_scan_completed_at: completedAt, indexed_notes: 4, diagnostics: 0 }) } as Response
    }
    return { ok: true, json: async () => ({}) } as Response
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

class MockTraversalEventSource {
  static current: MockTraversalEventSource | null = null
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  listeners: Record<string, EventListener> = {}
  constructor(readonly url: string) { MockTraversalEventSource.current = this }
  addEventListener(type: string, listener: EventListener) { this.listeners[type] = listener }
  removeEventListener(type: string) { delete this.listeners[type] }
  emit(data: unknown) { this.listeners.traversal?.({ data: JSON.stringify(data) } as MessageEvent) }
  close() {}
}

describe('TideAtlas controls and viewport', () => {
  it('renders nodes without text labels', () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    const styles = (cytoscapeMock.current as unknown as { styleList: Array<{ selector: string; style: Record<string, unknown> }> }).styleList
    const node = styles.find(rule => rule.selector === 'node')?.style
    expect(node?.['label']).toBe('')
    expect(node?.['text-opacity']).toBeUndefined()
    expect(node?.['min-zoomed-font-size']).toBeUndefined()
  })
  it('uses supported underlay styles for traversal highlights', () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    const styles = (cytoscapeMock.current as unknown as { styleList: Array<{ selector: string; style: Record<string, unknown> }> }).styleList
    const read = styles.find(rule => rule.selector === 'node.traversal-read')?.style
    const pulse = styles.find(rule => rule.selector === 'node.traversal-pulse')?.style
    expect(read).toMatchObject({ 'underlay-color': '#62e8f2', 'underlay-opacity': 0.72, 'underlay-padding': 16 })
    expect(pulse).toMatchObject({ 'underlay-padding': 28, 'underlay-opacity': 1 })
    expect(styles.flatMap(rule => Object.keys(rule.style)).some(property => property.startsWith('shadow-'))).toBe(false)
  })
  it('defaults to the folder-colour chart', () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    const styles = (cytoscapeMock.current as unknown as { styleList: Array<{ selector: string; style: Record<string, unknown> }> }).styleList
    const node = styles.find(rule => rule.selector === 'node')?.style
    const edge = styles.find(rule => rule.selector === 'edge')?.style
    expect(node?.['background-color']).toBe('data(color)')
    expect(node?.['background-fill']).toBe('radial-gradient')
    expect(typeof node?.['background-gradient-stop-colors']).toBe('function')
    expect(node?.['background-gradient-stop-positions']).toEqual(['0%', '55%', '100%'])
    expect(node?.['underlay-shape']).toBe('ellipse')
    expect(node?.['border-color']).toBe('data(rim)')
    expect(node?.['underlay-opacity']).toBe(0.22)
    expect(node?.['width']).toBe('mapData(degree, 0, 24, 11, 32)')
    expect(edge?.['opacity']).toBe(0.4)
    /* Edges carry a per-edge vein colour mapper, not a flat stroke. */
    expect(typeof edge?.['line-color']).toBe('function')
  })
  it('sizes nodes from connection count', async () => {
    mockAtlas([{ level: 2, scope: null, generation: 'level-2', clusters: [cluster('one', 'AI'), cluster('two', 'AI'), cluster('three', 'AI')], edges: [
      { id: 'e1', source: 'one', target: 'two', weight: 1, edge_type: 'link' },
      { id: 'e2', source: 'one', target: 'three', weight: 1, edge_type: 'link' },
    ] }])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('one'))
    expect(cytoscapeMock.node('one').data('degree')).toBe(2)
    expect(cytoscapeMock.node('two').data('degree')).toBe(1)
    expect(cytoscapeMock.node('three').data('degree')).toBe(1)
    /* Every edge carries a vein colour derived from its endpoints' tints. */
    const edgeData = (cytoscapeMock.current as unknown as { els: Array<{ data: Record<string, unknown> }> })
      .els.filter(el => el.data.id === 'e1' || el.data.id === 'e2').map(el => el.data.vein)
    expect(edgeData).toHaveLength(2)
    for (const vein of edgeData) expect(String(vein)).toMatch(/^#[0-9a-f]{6}$/)
  })
  it('toggles folder node colours without rebuilding the core', async () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    const name = 'Toggle node colours between monochrome and folders'
    const nodeStyle = () => {
      const styles = (cytoscapeMock.current as unknown as { styleList: Array<{ selector: string; style: Record<string, unknown> }> }).styleList
      return styles.find(rule => rule.selector === 'node')?.style
    }
    await userEvent.click(screen.getByRole('button', { name }))
    await waitFor(() => expect(nodeStyle()?.['background-color']).toBe('#a0a0a0'))
    expect(cytoscapeMock.createCalls).toBe(1)
    expect(window.localStorage.getItem('hlm:tide-atlas:folder-colors')).toBe('0')
    await userEvent.click(screen.getByRole('button', { name }))
    await waitFor(() => expect(nodeStyle()?.['background-color']).toBe('data(color)'))
    expect(window.localStorage.getItem('hlm:tide-atlas:folder-colors')).toBe('1')
    expect(cytoscapeMock.createCalls).toBe(1)
  })
  it('uses larger nodes on mobile without rebuilding the graph', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: query === '(max-width:700px)', media: query, addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn() }))
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => {
      const styles = (cytoscapeMock.current as unknown as { styleList: Array<{ selector: string; style: Record<string, unknown> }> }).styleList
      const node = styles.find(rule => rule.selector === 'node')?.style
      expect(node?.['width']).toBe('mapData(degree, 0, 24, 8, 24)')
      expect(node?.['label']).toBe('')
    })
    expect(cytoscapeMock.createCalls).toBe(1)
  })
  it('keeps reconnect and rescan controls without redundant header status chips', async () => {
    vi.stubGlobal('EventSource', MockTraversalEventSource)
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    expect(screen.getByRole('button', { name: 'Rescan' })).toBeEnabled()
    expect(screen.queryByText(/^active$/i)).not.toBeInTheDocument()
    expect(screen.queryByText(/^LIVE/)).not.toBeInTheDocument()
    act(() => MockTraversalEventSource.current?.onerror?.())
    await waitFor(() => expect(screen.queryByText('RECONNECTING')).not.toBeInTheDocument())
    act(() => MockTraversalEventSource.current?.onopen?.())
    expect(screen.queryByText(/^LIVE/)).not.toBeInTheDocument()
  })

  it('renders chart chrome and activity with distinct landmarks', () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    expect(screen.queryByText('MEMORY CHART · TIDE ATLAS')).not.toBeInTheDocument()
    expect(screen.getByRole('navigation', { name: 'Chart controls' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Memory chart workspace' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Zoom in' }).closest('.atlas-controls')).toBeInTheDocument()
    expect(document.querySelector('.atlas-legend')).toBeInTheDocument()
    expect(screen.queryByText('No recent activity')).toBeInTheDocument()
    expect(screen.queryByRole('status', { name: /No notes to display/ })).not.toBeInTheDocument()
  })

  it('shows accessible on-chart guidance for a successfully loaded empty graph', async () => {
    mockAtlas([view(2, null, [])])
    render(<TideAtlas events={[]} />)
    expect(await screen.findByRole('status')).toHaveTextContent('No notes to display. Browse ledger entries or rescan.')
    expect(screen.getByRole('heading', { level: 2, name: 'No notes to display. Browse ledger entries or rescan.' })).toBeInTheDocument()
  })

  it('omits rescan guidance when the public graph hides rescan', async () => {
    mockAtlas([view(2, null, [])])
    render(<TideAtlas events={[]} publicGraphOnly />)
    expect(await screen.findByRole('status')).toHaveTextContent('No notes to display. Browse ledger entries.')
    expect(screen.getByRole('heading', { level: 2, name: 'No notes to display. Browse ledger entries.' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Rescan' })).not.toBeInTheDocument()
  })

  it('shows live activity while a traversal trace is draining', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('EventSource', MockTraversalEventSource)
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await act(async () => {})
    await act(async () => {
      MockTraversalEventSource.current?.onopen?.()
      MockTraversalEventSource.current?.emit({ trace_id: 'trace', sequence: 1, mode: 'read', node_path: 'AI' })
    })

    expect(screen.queryByText(/^LIVE/)).not.toBeInTheDocument()
    await act(async () => { vi.advanceTimersByTime(1550) })
    expect(screen.queryByText(/^LIVE/)).not.toBeInTheDocument()
    vi.useRealTimers()
  })

  it('updates reduced-motion behavior without rebuilding chart state', async () => {
    const listeners: Array<(event: Event) => void> = []
    const media = {
      matches: false,
      media: '(prefers-reduced-motion: reduce)',
      addEventListener: (_type: string, listener: (event: Event) => void) => listeners.push(listener),
      removeEventListener: () => undefined,
      addListener: () => undefined,
      removeListener: () => undefined,
    }
    vi.stubGlobal('matchMedia', vi.fn(() => media))
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const position = cytoscapeMock.positionFor('harbor')
    media.matches = true
    listeners.forEach(listener => listener(new Event('change')))
    expect(cytoscapeMock.createCalls).toBe(1)
    expect(cytoscapeMock.destroyCalls).toBe(0)
    expect(cytoscapeMock.positionFor('harbor')).toEqual(position)
  })
  it('keeps an active chart cue static for its bounded lifetime when reduced motion is enabled', async () => {
    const listeners: Array<(event: Event) => void> = []
    const media = {
      matches: false,
      media: '(prefers-reduced-motion: reduce)',
      addEventListener: (_type: string, listener: (event: Event) => void) => listeners.push(listener),
      removeEventListener: () => undefined,
      addListener: () => undefined,
      removeListener: () => undefined,
    }
    vi.stubGlobal('matchMedia', vi.fn(() => media))
    mockAtlas([{ ...view(2, null, [cluster('harbor', 'AI/Harbor.md')]), edges: [] }])
    const rendered = render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    rendered.rerender(<TideAtlas events={[{ id: 12, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/Harbor.md', action: 'explicit_read' } }]} />)
    await waitFor(() => expect(cytoscapeMock.classesFor('harbor')).toContain('activity-read'))
    media.matches = true
    await act(async () => listeners.forEach(listener => listener(new Event('change'))))
    expect(cytoscapeMock.classesFor('harbor')).toContain('activity-read')
    expect(cytoscapeMock.stopCalls.some(ids => ids.includes('harbor'))).toBe(true)
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 950)) })
    expect(cytoscapeMock.classesFor('harbor')).not.toContain('activity-read')
  })
  it('assigns stable accessible colors by top-level folder', () => {
    expect(topLevelFolder('AI/Notes/Harbor.md')).toBe('AI')
    expect(topLevelFolder('/')).toBe('(root)')
    const vaultFolders = ['AI', 'Calendar', 'Schedule', 'HDA', 'Archive', 'House research', 'Personal', 'Cars', '.trash', 'Uni', 'DND notes', 'Books', 'Hermes', 'INDEX.md', 'Secure']
    const tints = folderColorMap(vaultFolders)
    expect(tints.size).toBe(vaultFolders.length)
    expect(new Set(tints.values()).size).toBe(vaultFolders.length)
    expect(folderColorMap([...vaultFolders].reverse()).get('AI')).toBe(tints.get('AI'))
    expect(folderColorMap(vaultFolders)).toEqual(tints)
  })

  it('splits dominant folders so neighbouring regions differ', () => {
    const scopes = [
      ...Array.from({ length: 60 }, (_, i) => `AI/Projects/harbor-ledger-memory/note-${i}.md`),
      ...Array.from({ length: 40 }, (_, i) => `AI/Projects/glimpse-dock/note-${i}.md`),
      ...Array.from({ length: 10 }, (_, i) => `AI/Knowledge/note-${i}.md`),
      ...Array.from({ length: 10 }, (_, i) => `Calendar/day-${i}.md`),
    ]
    const groups = colorGroups(scopes)
    expect(groups[0]).toBe('AI/Projects/harbor-ledger-memory')
    expect(groups[60]).toBe('AI/Projects/glimpse-dock')
    expect(groups[100]).toBe('AI/Knowledge')
    expect(groups[110]).toBe('Calendar')
    // deterministic and order-independent per scope
    expect(colorGroups([...scopes].reverse())).toEqual([...groups].reverse())
    // a folder whose children are all singletons stays whole even when dominant
    const solo = Array.from({ length: 50 }, (_, i) => `Solo/file-${i}.md`)
    expect(new Set(colorGroups(solo))).toEqual(new Set(['Solo']))
  })

  it('fits the initial graph once after all first-view nodes render', async () => {
    const fetchMock = mockAtlas([view(2, null, [cluster('first', 'AI'), cluster('second', 'Projects')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toEqual(expect.arrayContaining(['first', 'second'])))
    expect(cytoscapeMock.fitCalls).toBe(1)
    expect(cytoscapeMock.centerCalls).toBe(0)
    expect(cytoscapeMock.zoomCalls).toHaveLength(0)
    /* The only layout is the organic fcose refinement seeded from the coastal
       placement — no randomising global layout runs on load. */
    expect(cytoscapeMock.layoutCalls).toHaveLength(1)
    expect(cytoscapeMock.layoutCalls[0].name).toBe('fcose')
    expect(cytoscapeMock.layoutCalls[0].randomize).toBe(false)
    await new Promise(resolve => setTimeout(resolve, 450))
    expect(fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view'))).toHaveLength(1)
  })

  it('applies a traversal event emitted before the view resolves', async () => {
    vi.stubGlobal('EventSource', MockTraversalEventSource)
    let resolveView!: (response: Response) => void
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      if (String(input).includes('/api/v1/graph/view')) return new Promise<Response>(resolve => { resolveView = resolve })
      return Promise.resolve({ ok: true, json: async () => ({}) } as Response)
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<TideAtlas events={[]} />)

    MockTraversalEventSource.current?.emit({ trace_id: 'early', sequence: 1, mode: 'read', node_path: 'AI' })
    expect(cytoscapeMock.classesFor('harbor')).not.toContain('traversal-read')

    resolveView({ ok: true, json: async () => view(2, null) } as Response)
    await waitFor(() => expect(cytoscapeMock.classesFor('harbor')).toContain('traversal-read'))
  })

  it('does not autonomously change node positions while idle', async () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const node = cytoscapeMock.node('harbor')
    node.position({ x: 48, y: -24 })
    await new Promise(resolve => setTimeout(resolve, 650))
    expect(cytoscapeMock.positionFor('harbor')).toEqual({ x: 48, y: -24 })
  })
  it('zooms through Cytoscape without rebuilding the chart', async () => {
    mockAtlas([view(1, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Zoom in' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    expect(cytoscapeMock.zoomCalls).toHaveLength(1)
    expect(cytoscapeMock.createCalls).toBe(1)
  })

  it('labels every top-left chart control with a tooltip', async () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Enter fullscreen' })).toBeEnabled())

    for (const label of ['Zoom in', 'Zoom out', 'Rearrange layout', 'Reset view', 'Enter fullscreen']) {
      const button = screen.getByRole('button', { name: label })
      fireEvent.mouseOver(button)
      expect(await screen.findByRole('tooltip', { name: label })).toBeInTheDocument()
      fireEvent.mouseOut(button)
    }
  })

  it('uses the current Cytoscape zoom for predictable repeated zoom controls', async () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Zoom in' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    fireEvent.click(screen.getByRole('button', { name: 'Zoom out' }))
    expect(cytoscapeMock.zoomCalls).toEqual([1.25, 1.5625, 1.25])
  })

  it('resets layout and viewport with a guarded fit and no graph request', async () => {
    const fetchMock = mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const fits = cytoscapeMock.fitCalls
    fireEvent.click(screen.getByRole('button', { name: 'Reset view' }))
    expect(cytoscapeMock.fitCalls).toBe(fits + 1)
    await new Promise(resolve => setTimeout(resolve, 450))
    expect(fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view'))).toHaveLength(1)
  })

  it('uses the browser fullscreen API and resizes Cytoscape on transitions', async () => {
    mockAtlas([view(2, null)])
    let fullscreenElement: Element | null = null
    Object.defineProperty(document, 'fullscreenElement', { configurable: true, get: () => fullscreenElement })
    const requestFullscreen = vi.fn(async function (this: Element) {
      fullscreenElement = this
      document.dispatchEvent(new Event('fullscreenchange'))
    })
    const exitFullscreen = vi.fn(async () => {
      fullscreenElement = null
      document.dispatchEvent(new Event('fullscreenchange'))
    })
    Object.defineProperty(document, 'exitFullscreen', { configurable: true, value: exitFullscreen })
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Enter fullscreen' })).toBeEnabled())
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const chart = document.querySelector('.tide-atlas') as HTMLElement
    const core = cytoscapeMock.current as unknown as {
      panValue: { x: number; y: number }
      zoomValue: number
      fit: (nodes: unknown, padding: number) => unknown
    }
    core.panValue = { x: 27, y: -11 }
    core.zoomValue = 1.4
    const fit = vi.fn(() => {
      core.panValue = { x: 0, y: 0 }
      core.zoomValue = 0.5
    })
    core.fit = fit as unknown as typeof core.fit
    Object.defineProperty(chart, 'requestFullscreen', { configurable: true, value: requestFullscreen })
    fireEvent.click(screen.getByRole('button', { name: 'Enter fullscreen' }))
    await waitFor(() => expect(requestFullscreen).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Exit fullscreen' })).toBeInTheDocument())
    await waitFor(() => expect(fit).toHaveBeenCalledWith(expect.anything(), 72))
    expect(core.zoomValue).toBe(0.5)
    fireEvent.click(screen.getByRole('button', { name: 'Exit fullscreen' }))
    await waitFor(() => expect(exitFullscreen).toHaveBeenCalledTimes(1))
    await waitFor(() => {
      expect(cytoscapeMock.resizeCalls).toBe(2)
      expect(core.panValue).toEqual({ x: 27, y: -11 })
      expect(core.zoomValue).toBe(1.4)
    })
  })

  it('leaves fullscreen state unchanged when the browser API is unavailable', async () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Enter fullscreen' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: 'Enter fullscreen' }))
    expect(screen.getByRole('button', { name: 'Enter fullscreen' })).toBeInTheDocument()
  })

  it('cancels a scheduled fullscreen resize when the chart unmounts', async () => {
    mockAtlas([view(2, null)])
    let fullscreenElement: Element | null = null
    Object.defineProperty(document, 'fullscreenElement', { configurable: true, get: () => fullscreenElement })
    const requestFullscreen = vi.fn(async function (this: Element) {
      fullscreenElement = this
      document.dispatchEvent(new Event('fullscreenchange'))
    })
    let frame: FrameRequestCallback | undefined
    const requestFrame = vi.spyOn(window, 'requestAnimationFrame').mockImplementation(callback => {
      frame = callback
      return 41
    })
    const cancelFrame = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => undefined)
    const rendered = render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Enter fullscreen' })).toBeEnabled())
    const chart = document.querySelector('.tide-atlas') as HTMLElement
    Object.defineProperty(chart, 'requestFullscreen', { configurable: true, value: requestFullscreen })
    fireEvent.click(screen.getByRole('button', { name: 'Enter fullscreen' }))
    await waitFor(() => expect(requestFullscreen).toHaveBeenCalledTimes(1))

    rendered.unmount()

    expect(requestFrame).toHaveBeenCalled()
    expect(cancelFrame).toHaveBeenCalledWith(41)
    expect(frame).toBeDefined()
    requestFrame.mockRestore()
    cancelFrame.mockRestore()
  })

  it('runs only the organic refinement pass on load, never a randomising layout', async () => {
    mockAtlas([view(2, null, [cluster('harbor', 'AI'), cluster('second', 'Projects')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    /* The coastal placement stays pure geometry; the single layout call is the
       fcose refinement seeded from it. */
    expect(cytoscapeMock.layoutCalls).toHaveLength(1)
    expect(cytoscapeMock.layoutCalls[0].name).toBe('fcose')
    expect(cytoscapeMock.layoutCalls[0].randomize).toBe(false)
  })

  it('loads every graph page instead of dropping the cursor remainder', async () => {
    const fetchMock = mockAtlas([
      { ...view(1, null, [cluster('first', 'AI')]), next_cursor: 'cursor-1' },
      view(1, null, [cluster('second', 'Projects')]),
    ])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toEqual(expect.arrayContaining(['first', 'second'])))
    const graphCalls = fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view'))
    expect(graphCalls).toHaveLength(2)
    expect(String(graphCalls[1][0])).toContain('cursor=cursor-1')
  })

  it('waits for scan completion then refreshes the bounded view in place', async () => {
    const fetchMock = mockAtlas([view(1, null), view(1, null, [cluster('new-harbor', 'Projects')])])
    render(<TideAtlas events={[]} onRefresh={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: /rescan/i })).toBeEnabled())
    const core = cytoscapeMock.current as unknown as { panValue: { x: number; y: number }; zoomValue: number }
    core.panValue = { x: 27, y: -11 }
    core.zoomValue = 1.4
    fireEvent.click(screen.getByRole('button', { name: /rescan/i }))
    await waitFor(() => expect(fetchMock.mock.calls.some(call => String(call[0]).includes('/api/v1/scan') && call[1]?.method === 'POST')).toBe(true))
    expect(fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view'))).toHaveLength(1)
    await waitFor(() => expect(fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view')).length).toBe(2), { timeout: 2500 })
    expect(cytoscapeMock.createCalls).toBe(1)
    expect(cytoscapeMock.destroyCalls).toBe(0)
    expect(core.panValue).toEqual({ x: 27, y: -11 })
    expect(core.zoomValue).toBe(1.4)
    expect(screen.queryByText(/Catalog rebuilt from Markdown/)).not.toBeInTheDocument()
  })

  it('shows rescan progress and errors without a separate scanning chip', async () => {
    let rejectScan!: (reason: Error) => void
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      if (String(input).includes('/api/v1/scan')) return new Promise<Response>((_, reject) => { rejectScan = reject })
      return Promise.resolve({ ok: true, json: async () => view(2, null) } as Response)
    }))
    render(<TideAtlas events={[]} />)
    fireEvent.click(screen.getByRole('button', { name: 'Rescan' }))
    expect(screen.getByRole('button', { name: 'Rescan' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Rescan' })).toHaveAttribute('aria-busy', 'true')
    expect(screen.queryByText(/^scanning$/i)).not.toBeInTheDocument()
    await waitFor(() => expect(rejectScan).toBeTypeOf('function'))
    await act(async () => rejectScan(new Error('Scan unavailable')))
    expect(await screen.findByText('Scan unavailable')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Rescan' })).toBeEnabled()
  })

  it('announces user-initiated rescan failure while keeping retry details inline', async () => {
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => String(input).includes('/api/v1/scan')
      ? Promise.reject(new Error('scan unavailable'))
      : Promise.resolve({ ok: true, json: async () => view(2, null) } as Response)))
    render(<ToastProvider><TideAtlas events={[]} /></ToastProvider>)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Rescan' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: 'Rescan' }))
    expect(await screen.findByText('Chart rescan failed')).toBeInTheDocument()
    expect(await screen.findByText('scan unavailable')).toBeInTheDocument()
  })

  it('updates in place across a LOD boundary without refitting', async () => {
    mockAtlas([view(1, null), view(0, null, [cluster('coast', 'AI')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    setMockZoom(.1)
    emitMockEvent('zoom')
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('coast'))
    expect(cytoscapeMock.createCalls).toBe(1)
    expect((cytoscapeMock.current as unknown as { zoom?: () => number })?.zoom?.()).toBeCloseTo(.1)
  })

  it('preserves existing node positions and viewport when the graph view updates', async () => {
    mockAtlas([view(2, null, [cluster('harbor', 'AI'), cluster('second', 'Projects')]), view(1, null, [cluster('harbor', 'AI'), cluster('third', 'Work')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('second'))
    const original = { x: 48, y: -24 }
    cytoscapeMock.node('harbor').position(original)
    const core = cytoscapeMock.current as unknown as { pan: (point?: { x: number; y: number }) => { x: number; y: number } | void; panValue: { x: number; y: number }; zoomValue: number }
    core.panValue = { x: 31, y: -12 }
    core.zoomValue = 1.4

    setMockZoom(.1)
    emitMockEvent('zoom')
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('third'))

    expect(cytoscapeMock.positionFor('harbor')).toEqual(original)
    expect(core.panValue).toEqual({ x: 31, y: -12 })
    expect(core.zoomValue).toBeCloseTo(.1)
  })

  it('refreshes metadata for retained nodes without moving them', async () => {
    mockAtlas([
      view(1, null, [cluster('harbor', 'AI/Old.md', 'Old label')]),
      view(0, null, [{ ...cluster('harbor', 'AI/New.md', 'New label'), member_count: 3 }]),
    ])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const original = { x: 18, y: -42 }
    cytoscapeMock.node('harbor').position(original)
    setMockZoom(.1)
    emitMockEvent('zoom')
    await waitFor(() => expect(screen.getByText(/New label/)).toBeInTheDocument())
    expect(cytoscapeMock.positionFor('harbor')).toEqual(original)
  })

  it('does not let scoped file views trigger automatic LOD swaps', async () => {
    mockAtlas([view(1, null, [cluster('archive', 'AI/Knowledge')]), view(2, 'AI/Knowledge', [cluster('note', 'AI/Knowledge/Note.md')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('archive'))
    emitMockEvent('tap', { target: { id: () => 'archive' } })
    fireEvent.click(await screen.findByRole('button', { name: 'Enter archive' }))
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('note'))
    setMockZoom(.2)
    emitMockEvent('zoom')
    await new Promise(resolve => setTimeout(resolve, 450))
    expect(cytoscapeMock.nodeIds()).toContain('note')
  })

  it('keeps an older graph response from replacing the newest view', async () => {
    let resolveInitial!: (value: Response) => void
    let resolveOlder!: (value: Response) => void
    let resolveNewer!: (value: Response) => void
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/api/v1/graph/view')) {
        if (fetchMock.mock.calls.length === 1) return new Promise<Response>(resolve => { resolveInitial = resolve })
        if (fetchMock.mock.calls.length === 2) return new Promise<Response>(resolve => { resolveOlder = resolve })
        return new Promise<Response>(resolve => { resolveNewer = resolve })
      }
      return Promise.resolve({ ok: true, json: async () => ({}) } as Response)
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(resolveInitial).toBeTypeOf('function'))
    resolveInitial({ ok: true, json: async () => view(1, null, [cluster('initial', 'AI')]) } as Response)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('initial'))
    setMockZoom(.1)
    emitMockEvent('zoom')
    await new Promise(resolve => setTimeout(resolve, 450))
    setMockZoom(.8)
    emitMockEvent('zoom')
    await waitFor(() => expect(resolveNewer).toBeTypeOf('function'))
    resolveNewer({ ok: true, json: async () => view(2, null, [cluster('newer', 'AI/New')]) } as Response)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('newer'))
    resolveOlder({ ok: true, json: async () => view(0, null, [cluster('older', 'AI/Old')]) } as Response)
    await new Promise(resolve => setTimeout(resolve, 20))
    expect(cytoscapeMock.nodeIds()).not.toContain('initial')
    expect(cytoscapeMock.nodeIds()).not.toContain('older')
  })

  it('enters an archive at level 2 and clears selection when that bearing leaves the view', async () => {
    const fetchMock =     mockAtlas([view(1, null, [cluster('archive', 'AI/Knowledge', 'Knowledge')]), view(2, 'AI/Knowledge', [cluster('note', 'AI/Knowledge/Note.md', 'Note')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('archive'))
    emitMockEvent('tap', { target: { id: () => 'archive' } })
    await waitFor(() => expect(screen.getByRole('button', { name: 'Enter archive' })).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Enter archive' }))
    await waitFor(() => expect(fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view')).length).toBe(2))
    const graphCalls = fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view'))
    expect(graphCalls[1][0]).toContain('level=2')
    expect(graphCalls[1][0]).toContain('scope=AI%2FKnowledge')
    expect(screen.queryByRole('region', { name: 'Selected chart feature' })).not.toBeInTheDocument()
  })

  it('offers a collapsed keyboard browse route into level 1 archives', async () => {
    const user = userEvent.setup()
    const fetchMock = mockAtlas([view(1, null, [cluster('archive', 'AI/Knowledge', 'Knowledge')]), view(2, 'AI/Knowledge', [cluster('note', 'AI/Knowledge/Note.md', 'Note')])])
    render(<TideAtlas events={[]} />)
    const summary = await screen.findByText('Browse ledger entries')
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('archive'))
    expect(summary.parentElement).not.toHaveAttribute('open')
    await user.tab()
    summary.focus()
    await user.keyboard('{Enter}')
    await user.tab()
    expect(screen.getByRole('button', { name: /Knowledge/ })).toHaveFocus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(fetchMock.mock.calls.some(call => String(call[0]).includes('scope=AI%2FKnowledge'))).toBe(true))
  })

  it('opens a level 2 feature with the keyboard while keeping latest activity on the chart', async () => {
    const user = userEvent.setup()
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md', 'One'), cluster('two', 'AI/Two.md', 'Two')])])
    render(<TideAtlas events={[
      { id: 1, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/One.md', action: 'query_result' } },
      { id: 2, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/Two.md', action: 'explicit_read' } },
    ]} />)
    await waitFor(() => expect(cytoscapeMock.classesFor('two')).toContain('activity-glow'))
    expect(cytoscapeMock.classesFor('one')).not.toContain('activity-glow')
    const summary = screen.getByText('Browse ledger entries')
    summary.focus()
    await user.keyboard('{Enter}{Tab}')
    expect(screen.getByRole('button', { name: /One/ })).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(await screen.findByRole('region', { name: 'Selected chart feature' })).toHaveTextContent('AI/One.md')
  })

  it('clears a stale scope and reloads the whole vault after a scoped 400', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/api/v1/graph/view') && url.includes('scope=')) {
        return {
          ok: false,
          status: 400,
          statusText: 'Bad Request',
          text: async () => JSON.stringify({ detail: 'scope is not accessible or contains no notes' }),
        } as Response
      }
      if (url.includes('/api/v1/graph/view')) {
        const wholeVault = fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view')).length > 1
        return { ok: true, json: async () => wholeVault ? view(2, null, [cluster('whole', 'AI')]) : view(1, null, [cluster('archive', 'AI/Knowledge')]) } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('archive'))
    emitMockEvent('tap', { target: { id: () => 'archive' } })
    fireEvent.click(await screen.findByRole('button', { name: 'Enter archive' }))

    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('whole'))
    const graphCalls = fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view'))
    expect(graphCalls).toHaveLength(3)
    expect(String(graphCalls[2][0])).not.toContain('scope=')
    expect(screen.queryByText('scope is not accessible or contains no notes')).not.toBeInTheDocument()
  })

  it('does not run a layout after pan, zoom, or selection', async () => {
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md'), cluster('two', 'AI/Two.md')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('one'))
    const layouts = cytoscapeMock.layoutCalls.length
    emitMockEvent('pan')
    emitMockEvent('zoom')
    emitMockEvent('tap', { target: { id: () => 'one' } })
    await new Promise(resolve => setTimeout(resolve, 450))
    expect(cytoscapeMock.layoutCalls).toHaveLength(layouts)
  })

  it('restores a locally dragged node position after remount', async () => {
    localStorage.clear()
    mockAtlas([view(2, null)])
    const rendered = render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const node = cytoscapeMock.node('harbor')
    emitMockEvent('grab', { target: node })
    node.position({ x: 48, y: -24 })
    emitMockEvent('dragfree', { target: node })
    rendered.unmount()
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.positionFor('harbor')).toEqual({ x: 48, y: -24 }))
  })

  it('snaps hand-placed nodes back over the refined layout', async () => {
    localStorage.clear()
    mockAtlas([view(2, null, [cluster('harbor', 'AI'), cluster('second', 'Projects')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const node = cytoscapeMock.node('harbor')
    emitMockEvent('grab', { target: node })
    node.position({ x: 48, y: -24 })
    emitMockEvent('dragfree', { target: node })
    /* The refinement pass finished: dragged positions outrank the simulation. */
    cytoscapeMock.runLastLayoutStop()
    expect(cytoscapeMock.positionFor('harbor')).toEqual({ x: 48, y: -24 })
  })

  it('re-frames the view when the organic layout settles untouched', async () => {
    localStorage.clear()
    mockAtlas([view(2, null, [cluster('harbor', 'AI'), cluster('second', 'Projects')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    expect(cytoscapeMock.fitCalls).toBe(1)
    /* The scatter-then-refine pass completed and the user never moved: the
       settled arrangement re-frames the view so it is fully visible. */
    cytoscapeMock.runLastLayoutStop()
    expect(cytoscapeMock.fitCalls).toBe(2)
  })

  it('leaves the viewport alone when the user panned before the layout settled', async () => {
    localStorage.clear()
    mockAtlas([view(2, null, [cluster('harbor', 'AI'), cluster('second', 'Projects')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    expect(cytoscapeMock.fitCalls).toBe(1)
    emitMockEvent('pan')
    cytoscapeMock.runLastLayoutStop()
    expect(cytoscapeMock.fitCalls).toBe(1)
  })

  it('leaves the viewport alone when the user dragged before the layout settled', async () => {
    localStorage.clear()
    mockAtlas([view(2, null, [cluster('harbor', 'AI'), cluster('second', 'Projects')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    expect(cytoscapeMock.fitCalls).toBe(1)
    const node = cytoscapeMock.node('harbor')
    emitMockEvent('grab', { target: node })
    node.position({ x: 48, y: -24 })
    emitMockEvent('dragfree', { target: node })
    cytoscapeMock.runLastLayoutStop()
    expect(cytoscapeMock.fitCalls).toBe(1)
  })

  it('ignores positions from the previous layout storage version', async () => {
    localStorage.setItem('hlm:tide-atlas:positions:level-2', JSON.stringify({ harbor: { x: 999, y: 999 } }))
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    expect(cytoscapeMock.positionFor('harbor')).not.toEqual({ x: 999, y: 999 })
  })

  it('shows only the newest memory action without query text or note contents', async () => {
    const createdAt = new Date(Date.now() - 65_000).toISOString()
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[
      { id: 4, event_type: 'memory_access', created_at: createdAt, payload: { path: 'AI/Notes/Harbor.md', action: 'query_result', scope_kind: 'token', scope_id: 'secret-token-name', query: 'private query', content: 'private content' } },
      { id: 5, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/Notes/Other.md', action: 'explicit_read', scope_kind: 'agent', scope_id: 'private-agent-principal' } },
    ]} />)
    expect(screen.getByText('Explicit read')).toBeInTheDocument()
    expect(screen.getByText('AI/Notes/Other.md')).toBeInTheDocument()
    expect(screen.queryByText('Query result')).not.toBeInTheDocument()
    expect(screen.queryByText('AI/Notes/Harbor.md')).not.toBeInTheDocument()
    expect(screen.queryByText('Recent activity ·')).not.toBeInTheDocument()
    expect(screen.queryByText('private query')).not.toBeInTheDocument()
    expect(screen.queryByText('private content')).not.toBeInTheDocument()
    expect(screen.getByText('Agent')).toBeInTheDocument()
    expect(screen.queryByText('Token')).not.toBeInTheDocument()
    expect(screen.queryByText('secret-token-name')).not.toBeInTheDocument()
    expect(screen.queryByText('private-agent-principal')).not.toBeInTheDocument()

    const empty = render(<TideAtlas events={[]} />)
    expect(empty.container.querySelector('.activity-queue-empty')).toHaveTextContent('No recent activity')
    empty.unmount()
  })

  it('does not render recent-activity disclosure or older actions', () => {
    mockAtlas([view(2, null)])
    const events = Array.from({ length: 20 }, (_, index) => ({
      id: index + 1,
      event_type: 'memory_access',
      created_at: new Date().toISOString(),
      payload: { path: `note-${index + 1}.md`, action: 'explicit_read' },
    }))

    render(<TideAtlas events={events} />)

    expect(document.querySelector('details.activity-queue')).not.toBeInTheDocument()
    const dock = document.querySelector('.atlas-bottom-dock')
    expect(dock?.querySelector('.atlas-legend')).not.toBeNull()
    expect(dock?.querySelector('.activity-queue')).not.toBeNull()
    expect(document.querySelector('.activity-queue')?.compareDocumentPosition(document.querySelector('.atlas-legend')!)).toBe(Node.DOCUMENT_POSITION_PRECEDING)
    expect(screen.getByText('note-20.md')).toBeInTheDocument()
    expect(screen.queryByText('note-19.md')).not.toBeInTheDocument()
  })

  it('excludes unrelated events from the queue and graph highlight', async () => {
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md'), cluster('two', 'AI/Two.md')])])
    render(<TideAtlas events={[
      { id: 1, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/One.md', action: 'explicit_read' } },
      { id: 2, event_type: 'vault.create', created_at: new Date().toISOString(), payload: { path: 'AI/Two.md' } },
    ]} />)
    expect(screen.getByText('AI/One.md')).toBeInTheDocument()
    expect(screen.queryByText('Vault Create')).not.toBeInTheDocument()
    await waitFor(() => expect(cytoscapeMock.classesFor('one')).toContain('activity-glow'))
    expect(cytoscapeMock.classesFor('two')).not.toContain('activity-glow')
  })

  it('maps the latest incoming event after the graph loads', async () => {
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md')])])
    render(<TideAtlas events={[{ id: 1, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/One.md', action: 'query_result' } }]} />)
    await waitFor(() => expect(cytoscapeMock.classesFor('one')).toContain('activity-glow'))
  })

  it('highlights memory reads with read classes and promptly cleans up for reduced motion', async () => {
    vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: true, media: '(prefers-reduced-motion: reduce)', addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn() })))
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md')])])
    render(<TideAtlas events={[{ id: 1, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/One.md', action: 'explicit_read' } }]} />)
    await waitFor(() => expect(cytoscapeMock.classesFor('one')).toContain('activity-read'))
    expect(cytoscapeMock.animations).toHaveLength(0)
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 950)) })
    expect(cytoscapeMock.classesFor('one')).not.toContain('activity-read')
  })

  it('removes transient route styles and classes after a read cue', async () => {
    mockAtlas([{ ...view(2, null, [cluster('one', 'AI/One.md'), cluster('two', 'AI/Two.md')]), edges: [{ id: 'lane', source: 'one', target: 'two', weight: 1 }] }])
    const rendered = render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('one'))
    rendered.rerender(<TideAtlas events={[{ id: 9, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/One.md', action: 'explicit_read' } }]} />)
    await waitFor(() => expect(cytoscapeMock.classesFor('one')).toContain('activity-read'))
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 950)) })
    expect(cytoscapeMock.classesFor('one')).not.toContain('activity-read')
    expect(cytoscapeMock.classesFor('one')).not.toContain('activity-glow')
    expect(cytoscapeMock.classesFor('lane')).not.toContain('route-read')
    expect(cytoscapeMock.classesFor('lane')).not.toContain('route-trace')
    expect(cytoscapeMock.styleRemovals).toEqual(expect.arrayContaining([
      expect.objectContaining({ ids: expect.arrayContaining(['one', 'two']), properties: 'opacity border-width' }),
      expect.objectContaining({ ids: ['lane'], properties: 'opacity border-width' }),
    ]))
  })

  it('clears all prior inline cue styles when a newer event replaces it', async () => {
    cytoscapeMock.asyncAnimations = true
    mockAtlas([{ ...view(2, null, [cluster('one', 'AI/One.md'), cluster('two', 'AI/Two.md')]), edges: [{ id: 'lane', source: 'one', target: 'two', weight: 1 }] }])
    const rendered = render(<TideAtlas events={[{ id: 9, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/One.md', action: 'explicit_read' } }]} />)
    await waitFor(() => expect(cytoscapeMock.classesFor('one')).toContain('activity-read'))
    rendered.rerender(<TideAtlas events={[{ id: 10, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/Two.md', action: 'explicit_read' } }]} />)
    await waitFor(() => expect(cytoscapeMock.classesFor('two')).toContain('activity-read'))
    const stoppedAnimation = cytoscapeMock.animations.find(animation => animation.ids.includes('one'))!
    expect(cytoscapeMock.classesFor('one')).not.toContain('activity-read')
    expect(cytoscapeMock.styleRemovals).toContainEqual(expect.objectContaining({ ids: expect.arrayContaining(['one', 'two']), properties: 'opacity border-width' }))
    expect(cytoscapeMock.styleRemovals).toContainEqual({ ids: ['lane'], properties: 'opacity border-width' })
    expect(cytoscapeMock.stopCalls).toContainEqual(expect.arrayContaining(['one', 'two']))
    expect(cytoscapeMock.stopCalls).toContainEqual(['lane'])
    cytoscapeMock.completeAnimation(stoppedAnimation)
    expect(cytoscapeMock.classesFor('one')).not.toContain('activity-read')
  })

  it('cleans an active chart cue when refresh replaces its graph view', async () => {
    cytoscapeMock.asyncAnimations = true
    mockAtlas([
      { ...view(2, null, [cluster('one', 'AI/One.md')]), edges: [] },
      { ...view(2, null, [cluster('two', 'AI/Two.md')]), edges: [] },
    ])
    render(<TideAtlas events={[{ id: 20, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/One.md', action: 'explicit_read' } }]} />)
    await waitFor(() => expect(cytoscapeMock.classesFor('one')).toContain('activity-read'))

    fireEvent.click(screen.getByRole('button', { name: 'Rescan' }))
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('two'), { timeout: 2500 })
    expect(cytoscapeMock.classesFor('one')).not.toContain('activity-read')
  })

  it('uses stable scope labels without displaying unknown principals', () => {
    mockAtlas([view(2, null)])
    const event = { id: 1, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'A.md', action: 'explicit_read', scope_kind: 'custom-principal', scope_id: 'private-principal' } }
    const rendered = render(<TideAtlas events={[event]} />)
    expect(screen.getByText('Scope')).toBeInTheDocument()
    expect(screen.queryByText(/private-principal|custom-principal|[a-f0-9]{8}/)).not.toBeInTheDocument()
    rendered.rerender(<TideAtlas events={[{ ...event, id: 2 }]} />)
    expect(screen.getByText('Scope')).toBeInTheDocument()
  })

  it('formats activity values without exposing raw event names', () => {
    const event = { id: 1, event_type: 'vault.mutation.applied', created_at: new Date().toISOString(), payload: { note_path: 'A.md' } }
    expect(readableActivityType(event.event_type)).toBe('Vault Mutation Applied')
    expect(activityTarget(event)).toBe('A.md')
    expect(relativeActivityTime(event.created_at)).toBe('just now')
  })

  it('adds bounded drag momentum without issuing graph or scan requests', async () => {
    const fetchMock = mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const node = cytoscapeMock.node('harbor')
    emitMockEvent('grab', { target: node })
    node.position({ x: 0, y: 0 })
    emitMockEvent('drag', { target: node })
    node.position({ x: 100, y: 0 })
    emitMockEvent('drag', { target: node })
    emitMockEvent('dragfree', { target: node })
    await new Promise(resolve => setTimeout(resolve, 40))
    expect(fetchMock.mock.calls.filter(call => String(call[0]).includes('/api/v1/graph/view')).length).toBe(1)
    expect(fetchMock.mock.calls.some(call => String(call[0]).includes('/api/v1/scan'))).toBe(false)
  })

  it('rearranges locally without a global layout', async () => {
    localStorage.removeItem('hlm:tide-atlas:positions:level-2')
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const layouts = cytoscapeMock.layoutCalls.length
    fireEvent.click(screen.getByRole('button', { name: 'Rearrange layout' }))
    expect(cytoscapeMock.layoutCalls).toHaveLength(layouts)
    expect(cytoscapeMock.lockedFor('harbor')).toBe(false)
  })

  it('recomputes positions with a fresh seed when rearranging', async () => {
    localStorage.clear()
    mockAtlas([view(2, null, [cluster('harbor', 'AI'), cluster('second', 'Projects')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toEqual(expect.arrayContaining(['harbor', 'second'])))
    const originalPositions = {
      harbor: cytoscapeMock.positionFor('harbor'),
      second: cytoscapeMock.positionFor('second'),
    }

    cytoscapeMock.node('harbor').position({ x: 480, y: -320 })
    cytoscapeMock.node('second').position({ x: -260, y: 190 })
    fireEvent.click(screen.getByRole('button', { name: 'Rearrange layout' }))

    const rearrangedPositions = {
      harbor: cytoscapeMock.positionFor('harbor'),
      second: cytoscapeMock.positionFor('second'),
    }
    expect((['harbor', 'second'] as const).some(id => {
      const before = originalPositions[id]
      const after = rearrangedPositions[id]
      if (!before || !after) return false
      return before.x !== after.x || before.y !== after.y
    })).toBe(true)
    expect(document.querySelector('[data-layout-revision="1"]')).toBeInTheDocument()
  })

  it.skip('re-anchors contours after Rearrange chart finishes', async () => {
    localStorage.removeItem('hlm:tide-atlas:positions:level-2')
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md'), cluster('two', 'Projects/Two.md')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toEqual(expect.arrayContaining(['one', 'two'])))
    fireEvent.click(screen.getByRole('button', { name: 'Rearrange layout' }))
    cytoscapeMock.node('one').position({ x: 220, y: 140 })
    cytoscapeMock.node('two').position({ x: -80, y: -60 })
    cytoscapeMock.runLastLayoutStop()
    await waitFor(() => expect(screen.getAllByTestId('coastal-island')[0]).toHaveAttribute('transform', expect.stringContaining('translate(220 140)')))
  })

  it('does not fit or clamp zoom during subsequent graph loads', async () => {
    mockAtlas([view(2, null)])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    await new Promise(resolve => setTimeout(resolve, 100))
    expect(cytoscapeMock.fitCalls).toBe(1)
    expect(cytoscapeMock.zoomCalls).toHaveLength(0)
  })

  it('keeps graph data stable until the much-farther LOD boundary', async () => {
    mockAtlas([view(2, null), view(0, null, [cluster('coast', 'AI')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('harbor'))
    const initialLayouts = cytoscapeMock.layoutCalls.length
    setMockZoom(.1)
    emitMockEvent('zoom')
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('coast'))
    expect(cytoscapeMock.layoutCalls).toHaveLength(initialLayouts)
  })
  it.skip('renders one bounded coastal island overlay for each folder group', async () => {
    mockAtlas([view(2, null, [cluster('ai', 'AI/One.md'), cluster('projects', 'Projects/One.md')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getAllByTestId('coastal-island')).toHaveLength(2))
  })

  it('marks a selected node neighborhood without relayout', async () => {
    mockAtlas([{
      ...view(2, null, [cluster('one', 'AI/One.md'), cluster('two', 'AI/Two.md')]),
      edges: [{ id: 'lane', source: 'one', target: 'two', weight: 1 }],
    }])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('one'))
    const layouts = cytoscapeMock.layoutCalls.length
    emitMockEvent('tap', { target: { id: () => 'one' } })
    expect(cytoscapeMock.layoutCalls).toHaveLength(layouts)
    expect(cytoscapeMock.classesFor('one')).toContain('is-neighbor')
    expect(cytoscapeMock.classesFor('two')).toContain('is-neighbor')
    expect(cytoscapeMock.classesFor('lane')).toContain('is-neighbor')
  })

  it('traces only the memory access target route', async () => {
    mockAtlas([{
      ...view(2, null, [cluster('one', 'AI/One.md'), cluster('two', 'AI/Two.md'), cluster('three', 'Projects/Three.md')]),
      edges: [{ id: 'lane', source: 'one', target: 'two', weight: 1 }, { id: 'far-lane', source: 'two', target: 'three', weight: 1 }],
    }])
    const rendered = render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toContain('one'))
    rendered.rerender(<TideAtlas events={[{ id: 8, event_type: 'memory_access', created_at: new Date().toISOString(), payload: { path: 'AI/One.md', action: 'explicit_read' } }]} />)
    await waitFor(() => expect(cytoscapeMock.classesFor('one')).toContain('activity-glow'))
    expect(cytoscapeMock.classesFor('two')).toContain('route-trace')
    expect(cytoscapeMock.classesFor('three')).not.toContain('route-trace')
    expect(cytoscapeMock.classesFor('far-lane')).not.toContain('route-trace')
    expect(cytoscapeMock.animations.some(animation => animation.ids.includes('far-lane'))).toBe(false)
  })

  it.skip('projects contour centers with Cytoscape pan and zoom only', async () => {
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md'), cluster('two', 'Projects/Two.md')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getAllByTestId('coastal-island')).toHaveLength(2))
    const before = screen.getAllByTestId('coastal-island').map(island => island.getAttribute('transform'))
    const core = cytoscapeMock.current as unknown as { pan: (point: { x: number; y: number }) => void; zoomValue: number }
    core.pan({ x: 30, y: -12 })
    core.zoomValue = 1.5
    emitMockEvent('pan')
    emitMockEvent('zoom')
    await waitFor(() => {
      const after = screen.getAllByTestId('coastal-island').map(island => island.getAttribute('transform'))
      const coordinates = (transform: string | null): [number, number] => {
        const values = transform?.match(/translate\((-?[\d.]+) (-?[\d.]+)\)/)?.slice(1).map(Number)
        return values && values.length === 2 ? [values[0], values[1]] : [0, 0]
      }
      expect(after.map(coordinates)).toEqual(before.map(coordinates).map(([x, y]) => [x * 1.5 + 30, y * 1.5 - 12]))
      expect(before).not.toEqual(after)
    })
  })

  it.skip('refreshes contour centers from final node positions after initial COSE', async () => {
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md'), cluster('two', 'Projects/Two.md')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(cytoscapeMock.nodeIds()).toEqual(expect.arrayContaining(['one', 'two'])))
    cytoscapeMock.node('one').position({ x: 260, y: 180 })
    cytoscapeMock.node('two').position({ x: -140, y: -100 })
    cytoscapeMock.runLastLayoutStop()
    await waitFor(() => expect(screen.getAllByTestId('coastal-island')[0]).toHaveAttribute('transform', expect.stringContaining('translate(260 180)')))
  })

  it.skip('keeps contours deterministic and bounded to three paths', async () => {
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md')])])
    const rendered = render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getByTestId('coastal-island')).toBeInTheDocument())
    const island = screen.getByTestId('coastal-island')
    const firstPaths = [...island.querySelectorAll('path')].map(path => path.getAttribute('d'))
    expect(firstPaths).toHaveLength(3)
    rendered.rerender(<TideAtlas events={[]} />)
    expect([...screen.getByTestId('coastal-island').querySelectorAll('path')].map(path => path.getAttribute('d'))).toEqual(firstPaths)
  })

  it.skip('keeps the topography layer pointer-transparent and reduced-motion aware', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('prefers-reduced-motion'), media: query, addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn() }))
    mockAtlas([view(2, null, [cluster('one', 'AI/One.md')])])
    render(<TideAtlas events={[]} />)
    await waitFor(() => expect(screen.getByTestId('atlas-topography')).toHaveAttribute('data-reduced-motion', 'true'))
  })
})
