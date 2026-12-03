import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { api, App, mergeActivityEvents, Settings, type TokenSummary } from '../main'

type MockResponse = { status?: number; body?: unknown }
type Call = { url: string; method: string; headers?: Record<string, string>; body?: string }

/* Keys are URL prefixes (any method) or 'METHOD /prefix' (one method only).
   The first matching key wins, so list method-specific keys before bare
   prefixes — otherwise a shared '/api/v1/tokens' mock would conflate the
   GET list and the POST create. */
function mockApi(responses: Record<string, MockResponse> = {}) {
  const calls: Call[] = []
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method ?? 'GET').toUpperCase()
    calls.push({ url, method, headers: init?.headers as Record<string, string> | undefined, body: init?.body as string | undefined })
    const entry = Object.entries(responses).find(([key]) => {
      const separator = key.indexOf(' ')
      const matchMethod = separator === -1 ? null : key.slice(0, separator)
      const prefix = separator === -1 ? key : key.slice(separator + 1)
      return (matchMethod === null || matchMethod === method) && url.startsWith(prefix)
    })?.[1]
    const { status = 200, body = {} } = entry ?? {}
    return { ok: status >= 200 && status < 300, status, text: async () => JSON.stringify(body), json: async () => body } as Response
  })
  vi.stubGlobal('fetch', fetchMock)
  return { fetchMock, calls }
}

/* jsdom has no EventSource. Record constructed instances so tests can assert
   on the stream URL (including ?token=) and which streams were closed. */
class MockEventSource {
  static instances: MockEventSource[] = []
  url: string
  closed = false
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  listeners: Record<string, EventListener> = {}
  constructor(url: string) {
    this.url = url
    MockEventSource.instances.push(this)
  }
  addEventListener(type: string, listener: EventListener) { this.listeners[type] = listener }
  removeEventListener(type: string) { delete this.listeners[type] }
  close() { this.closed = true }
}

const streamUrls = () => MockEventSource.instances.map(stream => stream.url)

/* App renders the Graph screen by default; these defaults keep its mount
   effects from crashing or triggering the settings-folder fallback. */
const appResponses = () => ({
  '/api/v1/ui-mode': { body: { public_graph_only: false } },
  '/api/v1/activity': { body: { events: [] } },
  '/api/v1/settings': { body: { folders: ['AI'] } },
  '/api/v1/graph/view': { body: { level: 2, scope: null, clusters: [], edges: [], generation: 'test' } },
})

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  localStorage.clear()
  sessionStorage.clear()
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
  MockEventSource.instances = []
})

describe('Settings · API tokens', () => {
  it('binds a principal at creation and displays immutable existing bindings', async () => {
    const user = userEvent.setup()
    const { calls } = mockApi({
      'POST /api/v1/tokens': { body: { token: 'secret' } },
      'GET /api/v1/tokens': { body: [{ name: 'bound', rules: [], admin: false, approve_own_proposals: false, created_at: '', agent_principal: 'agent-one' }] },
    })
    render(<Settings />)
    expect(screen.getByText(/private-memory access also depends on server configuration and folder ACLs/i)).toBeInTheDocument()
    expect(await screen.findByText(/Principal: agent-one/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /edit token bound/i }))
    expect(screen.getByLabelText('Agent principal')).toHaveAttribute('readonly')
    await user.click(screen.getByRole('button', { name: /close editor/i }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: /generate token/i }))
    await user.type(await screen.findByLabelText('Agent principal'), 'agent-two')
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Generate token' }))
    await waitFor(() => expect(JSON.parse(calls.find(c => c.method === 'POST' && c.url === '/api/v1/tokens')!.body!).agent_principal).toBe('agent-two'))
  })

  it('shows grouped activity history without query payloads', async () => {
    mockApi({ 'GET /api/v1/activity': { body: { events: [
      { id: 1, event_type: 'token_created', created_at: '2026-11-18T12:00:00Z', payload: { actor: { source: 'token', name: 'owner-token', agent_principal: 'owner-agent' }, target: { name: 'agent', agent_principal: 'alpha' }, secret: 'never-show' } },
      { id: 2, event_type: 'query', created_at: '2026-11-18T13:00:00Z', payload: { query: 'private-query' } },
      { id: 3, event_type: 'vault.mutation.applied', created_at: '2026-11-17T12:00:00Z', payload: { path: 'safe.md', status: 'applied' } },
    ] } } })
    vi.stubGlobal('EventSource', MockEventSource)
    render(<App />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: /Activity history/ }))
    expect(screen.getByRole('dialog', { name: /activity history/i })).toBeInTheDocument()
    expect(await screen.findByText(/Token created/)).toBeInTheDocument()
    expect(screen.getByText(/owner-token/)).toBeInTheDocument()
    expect(screen.getByText(/safe.md/)).toBeInTheDocument()
    expect(screen.getByText(/actor unavailable/i)).toBeInTheDocument()
    expect(screen.queryByText(/never-show|private-query/)).not.toBeInTheDocument()
  })
  it('shows the compact trust summary from additive status fields', async () => {
    mockApi({ 'GET /api/v1/status': { body: { last_scan_completed_at: '2026-09-25T10:00:00Z', indexed_notes: 12, scan_runs: 4, diagnostics: 3, broken_links: 1, ambiguous_links: 0 } } })
    const user = userEvent.setup()
    render(<Settings />)
    await user.click(screen.getByRole('button', { name: 'Health' }))
    expect(await screen.findByRole('heading', { name: 'Trust summary' })).toBeInTheDocument()
    expect(screen.getByText('12')).toBeInTheDocument()
    expect(screen.getByText('3')).toBeInTheDocument()
    expect(screen.getByText('4')).toBeInTheDocument()
    expect(screen.getByText('1')).toBeInTheDocument()
  })

  it('shows own memory state and clears it without leaving Settings', async () => {
    const user = userEvent.setup()
    const { calls } = mockApi({
      'GET /api/v1/marks/status': { body: { counts: { pins: 2, feedback: 1 }, nearest_expiry: '2026-10-01T12:00:00Z', marks: [{ kind: 'pin' }, { kind: 'pin' }, { kind: 'feedback' }] } },
      'POST /api/v1/marks/reset': { body: {} },
    })
    render(<Settings />)
    await user.click(screen.getByRole('button', { name: 'Memory' }))

    expect(await screen.findByRole('heading', { name: 'Recall state', level: 3 })).toBeInTheDocument()
    expect(screen.getByText('Only explicit pins affect recall.')).toBeInTheDocument()
    expect(screen.getByText(/active pins/)).toHaveTextContent('2')
    expect(screen.getByText(/feedback marks/)).toHaveTextContent('1')
    expect(screen.getByRole('button', { name: 'Clear memory state' })).toBeInTheDocument()

    const clear = screen.getByRole('button', { name: 'Clear memory state' })
    expect(clear).toHaveClass('MuiButton-root')
    expect(getComputedStyle(clear).minHeight).toBe('44px')
    await user.click(clear)
    expect(screen.getByRole('dialog', { name: 'Clear memory state?' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Clear memory state' }))
    await waitFor(() => expect(calls.some(call => call.method === 'POST' && call.url === '/api/v1/marks/reset')).toBe(true))
    expect(within(document.querySelector('.memory-state-surface') as HTMLElement).getByText(/active pins/)).toHaveTextContent('0')
  })

  it('uses a compact unavailable state when memory state cannot be loaded', async () => {
    const { calls } = mockApi({ 'GET /api/v1/marks/status': { status: 503, body: { detail: 'not ready' } } })
    const user = userEvent.setup()
    render(<Settings />)
    await user.click(screen.getByRole('button', { name: 'Memory' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Memory state unavailable')
    const retry = screen.getByRole('button', { name: 'Retry memory state' })
    expect(retry).toHaveTextContent('Retry')
    expect(retry).toHaveClass('MuiButton-root')
    expect(getComputedStyle(retry).minHeight).toBe('44px')
    await user.click(retry)
    expect(calls.filter(call => call.method === 'GET' && call.url === '/api/v1/marks/status')).toHaveLength(2)
  })

  it('opens one accessible token modal from the compact management surface', async () => {
    mockApi({
      'GET /api/v1/tokens': { body: [{ name: 'agent', rules: [], admin: true, created_at: '2026-01-02T00:00:00Z' }] },
    })
    render(<Settings />)
    expect(screen.getByRole('heading', { name: 'Tokens' })).toBeInTheDocument()
    expect(screen.getByText(/Web UI uses its own authenticated session/i)).toBeInTheDocument()
    const generate = screen.getByRole('button', { name: /^generate token$/i })
    expect(generate).toHaveAttribute('title', 'Generate token')
    expect(generate.querySelector('svg')).toHaveAttribute('aria-hidden', 'true')
    expect(generate.closest('.tokens-intro')).toBeTruthy()
    expect(generate.closest('.token-existing')).toBeTruthy()
    expect(generate.closest('[role="toolbar"]')?.previousElementSibling?.tagName).toBe('H2')
    expect(document.querySelectorAll('.token-zone')).toHaveLength(1)
    expect(getComputedStyle(generate).minWidth).toBe('44px')
    expect(getComputedStyle(generate).minHeight).toBe('44px')
    expect(screen.queryByText('Generate token')).toBeNull()
    expect(screen.queryByRole('textbox', { name: /token name/i })).toBeNull()
    expect(screen.getByRole('heading', { name: 'Tokens' })).toBeInTheDocument()
    await userEvent.setup().click(screen.getByRole('button', { name: /generate token/i }))
    const dialog = screen.getByRole('dialog', { name: /generate token/i })
    expect(within(dialog).getByRole('textbox', { name: /token name/i })).toHaveAttribute('autocomplete', 'off')
    expect(within(dialog).getByRole('checkbox', { name: /admin/i })).toBeInTheDocument()
    expect(within(dialog).getByRole('checkbox', { name: /approve own proposals/i })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: /token ready to copy/i })).toBeNull()
    expect(document.querySelector('.tokens-layout')).toHaveAttribute('data-layout', 'single-column')
    await userEvent.setup().keyboard('{Escape}')
    expect(document.activeElement).toBe(generate)
  })

  it('generates a token: POSTs only token rules and reveals the plaintext once', async () => {
    const user = userEvent.setup()
    const writeText = vi.fn(async () => {})
    Object.defineProperty(window.navigator, 'clipboard', { value: { writeText }, configurable: true })
    const { calls } = mockApi({
      'GET /api/v1/settings': { status: 200, body: { folders: ['AI'], folder_rules: [] } },
      'POST /api/v1/tokens': { status: 201, body: { token: 'hlm_new', name: 'opencode', rules: [], admin: false, created_at: '2026-01-02T00:00:00Z' } },
      '/api/v1/tokens': { status: 200, body: [] },
    })
    render(<Settings />)
    await user.click(screen.getByRole('button', { name: /generate token/i }))
    const dialog = screen.getByRole('dialog', { name: /generate token/i })
    await user.type(within(dialog).getByRole('textbox', { name: /token name/i }), 'opencode')
    await user.selectOptions(within(dialog).getByRole('combobox', { name: 'Permission for AI' }), 'propose-write')
    await user.click(within(dialog).getByRole('button', { name: /generate token/i }))
    await waitFor(() => expect(within(dialog).getByText(/shown only once/)).toBeInTheDocument())
    /* Masked until revealed — the plaintext is never visible by default. */
    expect(screen.queryByText('hlm_new')).toBeNull()
    await user.click(within(dialog).getByRole('button', { name: /^reveal token$/i }))
    expect(within(dialog).getByText('hlm_new')).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: /^copy token$/i }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('hlm_new'))
    const post = calls.find(call => call.method === 'POST' && call.url === '/api/v1/tokens')
    expect(calls.some(call => call.method === 'PUT' && call.url === '/api/v1/settings')).toBe(false)
    expect(post?.headers?.['Content-Type']).toBe('application/json')
    expect(JSON.parse(post?.body ?? '{}')).toEqual({ name: 'opencode', rules: [{ path: 'AI', access: 'propose-write' }], admin: false, approve_own_proposals: false })
  })

  it('falls back to a suggested name and sends admin when the checkbox is set', async () => {
    const user = userEvent.setup()
    const { calls } = mockApi({
      'POST /api/v1/tokens': { status: 201, body: { token: 'hlm_admin', name: 'agent-x', rules: [], admin: true, created_at: '2026-01-02T00:00:00Z' } },
      '/api/v1/tokens': { status: 200, body: [] },
    })
    render(<Settings />)
    await user.click(screen.getByRole('button', { name: /generate token/i }))
    const dialog = screen.getByRole('dialog', { name: /generate token/i })
    await user.click(within(dialog).getByRole('checkbox', { name: /admin/i }))
    const suggested = `agent-${new Date().toISOString().slice(0, 10)}`
    await user.click(within(dialog).getByRole('button', { name: /generate token/i }))
    await waitFor(() => expect(within(dialog).getByText(/shown only once/)).toBeInTheDocument())
    const post = calls.find(call => call.method === 'POST' && call.url === '/api/v1/tokens')
    expect(JSON.parse(post?.body ?? '{}')).toEqual({ name: suggested, rules: [], admin: true, approve_own_proposals: false })
  })

  it('leaves own-proposal approval unchecked and sends it only after selection', async () => {
    const user = userEvent.setup()
    const { calls } = mockApi({
      'POST /api/v1/tokens': { status: 201, body: { token: 'hlm_proposer', name: 'agent', rules: [], admin: false } },
      '/api/v1/tokens': { body: [] },
    })
    render(<Settings />)
    await user.click(screen.getByRole('button', { name: /generate token/i }))
    const dialog = screen.getByRole('dialog', { name: /generate token/i })
    const checkbox = within(dialog).getByRole('checkbox', { name: /approve own proposals/i })
    expect(checkbox).not.toBeChecked()
    fireEvent.click(checkbox)
    expect(checkbox).toBeChecked()
    await user.click(within(dialog).getByRole('button', { name: /generate token/i }))
    await waitFor(() => expect(within(dialog).getByText(/shown only once/)).toBeInTheDocument())
    const post = calls.find(call => call.method === 'POST' && call.url === '/api/v1/tokens')
    expect(JSON.parse(post?.body ?? '{}').approve_own_proposals).toBe(true)
  })

  it('revokes only after the two-step confirm, with a DELETE by token name', async () => {
    const user = userEvent.setup()
    const { calls } = mockApi({
      'DELETE /api/v1/tokens': { status: 200, body: {} },
      '/api/v1/tokens': { status: 200, body: [{ name: 'opencode', rules: [], admin: false, created_at: '2026-01-01T00:00:00Z' }] },
    })
    render(<Settings />)
    await user.click(await screen.findByRole('button', { name: /revoke token opencode/i }))
    expect(screen.getByRole('button', { name: /confirm revoke token opencode/i })).toHaveClass('MuiButton-root')
    expect(getComputedStyle(screen.getByRole('button', { name: /confirm revoke token opencode/i })).minHeight).toBe('44px')
    /* Armed: the button asks for confirmation and no DELETE has left the browser. */
    expect(calls.filter(call => call.method === 'DELETE')).toHaveLength(0)
    expect(screen.getByRole('button', { name: /confirm revoke token opencode/i })).toHaveClass('armed')
    await user.click(await screen.findByRole('button', { name: /confirm revoke token opencode/i }))
    const revoke = calls.find(call => call.method === 'DELETE')
    expect(revoke?.url).toBe('/api/v1/tokens/opencode')
    /* The row summarizes its rules instead of a raw scope list. */
    expect(await screen.findByText(/read-only · created/)).toBeInTheDocument()
  })

  it('edits an active token in place and applies the returned record without exposing a secret', async () => {
    const user = userEvent.setup()
    const { calls } = mockApi({
      'GET /api/v1/settings': { body: { folders: ['AI'], folder_rules: [] } },
      'PATCH /api/v1/tokens/agent': { body: { name: 'agent', rules: [{ path: 'AI', access: 'auto-write' }], admin: false, approve_own_proposals: true, created_at: '2026-01-02T00:00:00Z' } },
      '/api/v1/tokens': { body: [{ name: 'agent', rules: [], admin: true, approve_own_proposals: false, created_at: '2026-01-02T00:00:00Z' }] },
    })
    render(<Settings />)

    await user.click(await screen.findByRole('button', { name: /edit token agent/i }))
    const dialog = screen.getByRole('dialog', { name: /edit token agent/i })
    await user.selectOptions(within(dialog).getByRole('combobox', { name: 'Permission for AI' }), 'auto-write')
    await user.click(within(dialog).getByRole('checkbox', { name: /admin/i }))
    await user.click(within(dialog).getByRole('checkbox', { name: /approve own proposals/i }))
    await user.click(within(dialog).getByRole('button', { name: /save token agent/i }))

    await waitFor(() => expect(calls.some(call => call.method === 'PATCH')).toBe(true))
    const patch = calls.find(call => call.method === 'PATCH')
    expect(patch?.url).toBe('/api/v1/tokens/agent')
    expect(JSON.parse(patch?.body ?? '{}')).toEqual({ rules: [{ path: 'AI', access: 'auto-write' }], admin: false, approve_own_proposals: true })
    expect(screen.getByText(/updated just now/i)).toBeInTheDocument()
    expect(screen.queryByText('hlm_secret')).toBeNull()
  })

  it('shows deepest inherited permissions and preserves an explicit read override', async () => {
    const user = userEvent.setup()
    const { calls } = mockApi({
      'GET /api/v1/settings': { body: { folders: ['AI', 'AI/Private'], folder_rules: [] } },
      'PATCH /api/v1/tokens/agent': { body: { name: 'agent', rules: [], admin: false, approve_own_proposals: false, created_at: '2026-01-02T00:00:00Z' } },
      '/api/v1/tokens': { body: [{ name: 'agent', rules: [{ path: '.', access: 'auto-write' }, { path: 'AI', access: 'propose-write' }], admin: false, approve_own_proposals: false, created_at: '2026-01-02T00:00:00Z' }] },
    })
    render(<Settings />)
    await user.click(await screen.findByRole('button', { name: /edit token agent/i }))
    const dialog = screen.getByRole('dialog', { name: /edit token agent/i })
    expect(within(dialog).getByRole('combobox', { name: 'Permission for vault root' })).toHaveValue('auto-write')
    expect(within(dialog).getByRole('combobox', { name: 'Permission for AI' })).toHaveValue('propose-write')
    expect(within(dialog).getByRole('button', { name: 'Expand AI' })).toHaveClass('MuiIconButton-root')
    await user.click(within(dialog).getByRole('button', { name: 'Expand AI' }))
    expect(within(dialog).getByRole('combobox', { name: 'Permission for AI/Private' })).toHaveValue('propose-write')
    expect(within(dialog).getByText('inherited from AI')).toBeInTheDocument()
    await user.selectOptions(within(dialog).getByRole('combobox', { name: 'Permission for AI' }), 'read')
    await user.click(within(dialog).getByRole('button', { name: /save token agent/i }))
    await waitFor(() => expect(calls.some(call => call.method === 'PATCH')).toBe(true))
    expect(JSON.parse(calls.find(call => call.method === 'PATCH')?.body ?? '{}').rules).toEqual([
      { path: '.', access: 'auto-write' },
      { path: 'AI', access: 'read' },
    ])
  })

  it('refreshes folders when opening an existing token editor', async () => {
    const user = userEvent.setup()
    let settingsCalls = 0
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/v1/settings') {
        settingsCalls += 1
        const folders = settingsCalls === 1 ? ['AI'] : ['AI', 'AI/NewFolder']
        return { ok: true, status: 200, json: async () => ({ folders, folder_rules: [] }), text: async () => '' } as Response
      }
      if (String(input) === '/api/v1/tokens') return { ok: true, status: 200, json: async () => [{ name: 'agent', rules: [{ path: 'AI', access: 'propose-write' }], admin: false, approve_own_proposals: false, created_at: '2026-01-02T00:00:00Z' }] } as Response
      return { ok: true, status: 200, json: async () => ({}), text: async () => '' } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<Settings />)

    await user.click(await screen.findByRole('button', { name: /edit token agent/i }))
    const dialog = screen.getByRole('dialog', { name: /edit token agent/i })
    await user.click(within(dialog).getByRole('button', { name: 'Expand AI' }))
    expect(await within(dialog).findByRole('combobox', { name: 'Permission for AI/NewFolder' })).toHaveValue('propose-write')
    expect(within(dialog).getByText('inherited from AI')).toBeInTheDocument()
    expect(settingsCalls).toBe(2)
  })

  it('closes the shared modal from the token row and clears edit state', async () => {
    const user = userEvent.setup()
    mockApi({ '/api/v1/tokens': { body: [{ name: 'agent', rules: [], admin: false, approve_own_proposals: false, created_at: '2026-01-02T00:00:00Z' }] } })
    render(<Settings />)
    await user.click(await screen.findByRole('button', { name: /edit token agent/i }))
    expect(screen.getByRole('dialog', { name: /edit token agent/i })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /close editor for agent/i }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(screen.getByRole('button', { name: /edit token agent/i })).toBeInTheDocument()
  })

  it('shows an update error and leaves the editor open', async () => {
    const user = userEvent.setup()
    mockApi({
      'GET /api/v1/settings': { body: { folders: ['AI'], folder_rules: [] } },
      'PATCH /api/v1/tokens/agent': { status: 400, body: { detail: 'invalid token rules' } },
      '/api/v1/tokens': { body: [{ name: 'agent', rules: [], admin: false, approve_own_proposals: false, created_at: '2026-01-02T00:00:00Z' }] },
    })
    render(<Settings />)
    await user.click(await screen.findByRole('button', { name: /edit token agent/i }))
    const dialog = screen.getByRole('dialog', { name: /edit token agent/i })
    await user.click(within(dialog).getByRole('button', { name: /save token agent/i }))
    expect(await screen.findByRole('alert')).toHaveTextContent('invalid token rules')
    expect(within(dialog).getByRole('button', { name: /save token agent/i })).toBeEnabled()
  })

  it('does not offer editing for revoked tokens', async () => {
    mockApi({
      'GET /api/v1/tokens': { body: [{ name: 'old-agent', rules: [], admin: false, approve_own_proposals: false, revoked_at: '2026-01-03T00:00:00Z', created_at: '2026-01-02T00:00:00Z' }] },
    })
    render(<Settings />)
    expect(await screen.findByText('old-agent')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /edit token old-agent/i })).toBeNull()
  })

  it('does not keep a revoked token editor actionable after the list changes', async () => {
    const user = userEvent.setup()
    let listed: TokenSummary[] = [{ name: 'agent', rules: [], admin: false, approve_own_proposals: false, created_at: '2026-01-02T00:00:00Z' }]
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/v1/tokens' && (init?.method ?? 'GET') === 'GET') return { ok: true, status: 200, json: async () => listed } as Response
      if (url === '/api/v1/tokens/agent' && init?.method === 'DELETE') { listed = [{ ...listed[0], revoked_at: '2026-01-03T00:00:00Z' }]; return { ok: true, status: 200, json: async () => ({}) } as Response }
      return { ok: true, status: 200, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<Settings />)
    await user.click(await screen.findByRole('button', { name: /edit token agent/i }))
    await user.click(screen.getByRole('button', { name: /close editor for agent/i }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await user.click(screen.getByRole('button', { name: /revoke token agent/i }))
    await user.click(screen.getByRole('button', { name: /confirm revoke token agent/i }))
    await waitFor(() => expect(screen.queryByRole('dialog', { name: /edit token agent/i })).toBeNull())
    expect(screen.queryByRole('button', { name: /save token agent/i })).toBeNull()
  })

  it('shows a masked note instead of the generator when the token is not admin (403)', async () => {
    mockApi({ 'GET /api/v1/tokens': { status: 403, body: { detail: 'admin token required' } } })
    render(<Settings />)
    expect(await screen.findByText(/cannot manage external tokens/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /generate token/i })).toBeNull()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })

})

describe('Browser session API protection', () => {
  afterEach(() => {
    document.cookie = 'hlm_ui_csrf=; Max-Age=0; path=/'
  })

  it('sends the readable CSRF cookie on unsafe same-origin requests only', async () => {
    const { calls } = mockApi({ '/api/v1/settings': { body: {} } })
    document.cookie = 'hlm_ui_csrf=csrf%2Bvalue; path=/'

    await api('/api/v1/settings', { method: 'PATCH', headers: { 'Content-Type': 'application/json' } })
    await api('/api/v1/settings')

    const mutation = calls.find(call => call.method === 'PATCH')
    const read = calls.find(call => call.method === 'GET')
    expect(mutation?.headers?.['X-HLM-CSRF']).toBe('csrf+value')
    expect(mutation?.headers?.Authorization).toBeUndefined()
    expect(mutation?.url).not.toContain('?token=')
    expect(read?.headers?.['X-HLM-CSRF']).toBeUndefined()
  })
})

describe('App shell semantics', () => {
  it('keeps the shell protected until ui-mode confirms authenticated mode', async () => {
    vi.stubGlobal('EventSource', MockEventSource)
    let resolveMode: (value: Response) => void = () => undefined
    const fetchMock = vi.fn((input: RequestInfo | URL) => String(input) === '/api/v1/ui-mode'
      ? new Promise<Response>(resolve => { resolveMode = resolve })
      : Promise.resolve({ ok: true, status: 200, json: async () => ({}) } as Response))
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    expect(screen.getByRole('status')).toHaveTextContent(/loading/i)
    expect(screen.queryByRole('navigation', { name: 'Utility pages' })).toBeNull()
    expect(fetchMock.mock.calls.map(([input]) => String(input))).toEqual(['/api/v1/ui-mode'])
    await act(async () => resolveMode({ ok: true, status: 200, json: async () => ({ public_graph_only: false }) } as Response))
    expect(screen.getByRole('navigation', { name: 'Utility pages' }).querySelectorAll('li')).toHaveLength(3)
  })

  it('keeps protected controls hidden after ui-mode failure until retry confirms a mode', async () => {
    vi.stubGlobal('EventSource', MockEventSource)
    let retryMode: (value: Response) => void = () => undefined
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/v1/ui-mode') {
        if (fetchMock.mock.calls.length === 1) return { ok: false, status: 503, text: async () => 'offline' } as Response
        return new Promise<Response>(resolve => { retryMode = resolve })
      }
      return { ok: true, status: 200, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    expect(await screen.findByRole('alert')).toHaveTextContent('offline')
    expect(screen.queryByRole('navigation', { name: 'Utility pages' })).toBeNull()
    expect(fetchMock.mock.calls.map(([input]) => String(input))).toEqual(['/api/v1/ui-mode'])
    await userEvent.setup().click(screen.getByRole('button', { name: /Retry/ }))
    expect(screen.getByRole('status')).toHaveTextContent(/loading/i)
    expect(fetchMock.mock.calls.map(([input]) => String(input))).toEqual(['/api/v1/ui-mode', '/api/v1/ui-mode'])
    await act(async () => retryMode({ ok: true, status: 200, json: async () => ({ public_graph_only: false }) } as Response))
    expect(screen.getByRole('navigation', { name: 'Utility pages' }).querySelectorAll('li')).toHaveLength(3)
  })

  it('limits a public graph shell to the anonymous graph view', async () => {
    vi.stubGlobal('EventSource', MockEventSource)
    const { calls } = mockApi({ 'GET /api/v1/ui-mode': { body: { public_graph_only: true } }, ...appResponses() })
    render(<App />)
    expect(await screen.findByRole('heading', { level: 1, name: 'Memory Chart' })).toBeInTheDocument()
    expect(screen.queryByRole('navigation', { name: 'Utility pages' })).toBeNull()
    expect(screen.queryByRole('button', { name: /approvals|settings|login/i })).toBeNull()
    await waitFor(() => expect(calls.some(call => call.url.startsWith('/api/v1/graph/view'))).toBe(true))
    expect(calls.map(call => call.url)).toEqual(expect.arrayContaining(['/api/v1/ui-mode']))
    expect(calls.every(call => call.url.startsWith('/api/v1/ui-mode') || call.url.startsWith('/api/v1/graph/view'))).toBe(true)
    expect(streamUrls()).toEqual([])
  })

  it('uses a page-level h1 and three utility destinations', async () => {
    const user = userEvent.setup()
    vi.stubGlobal('EventSource', MockEventSource)
    mockApi(appResponses())
    render(<App />)
    expect(await screen.findByRole('heading', { level: 1, name: 'Memory Chart' })).toBeInTheDocument()
    const navigation = screen.getByRole('navigation', { name: 'Utility pages' })
    expect(navigation.querySelectorAll('li')).toHaveLength(3)
    const levels = [...document.querySelectorAll('h1, h2, h3, h4, h5, h6')].map(node => Number(node.tagName.slice(1)))
    expect(levels.every((level, index) => index === 0 || level <= levels[index - 1] + 1)).toBe(true)
    await user.click(screen.getByRole('button', { name: /settings/i }))
    await screen.findByRole('heading', { name: 'Tokens' })
    const settingsLevels = [...document.querySelectorAll('h1, h2, h3, h4, h5, h6')].map(node => Number(node.tagName.slice(1)))
    expect(settingsLevels.every((level, index) => index === 0 || level <= settingsLevels[index - 1] + 1)).toBe(true)
  })

  it('keeps activity connection status internal and out of the shell', async () => {
    vi.stubGlobal('EventSource', MockEventSource)
    mockApi(appResponses())
    render(<App />)
    await screen.findByRole('region', { name: 'Memory chart workspace' })
    expect(screen.queryByText('reconnecting')).not.toBeInTheDocument()
    expect(screen.getByRole('status', { name: 'Reconnecting to activity stream' })).toBeInTheDocument()
    await waitFor(() => expect(MockEventSource.instances.length).toBeGreaterThan(0))
    act(() => MockEventSource.instances[MockEventSource.instances.length - 1]?.onopen?.())
    expect(screen.queryByText('activity connected')).not.toBeInTheDocument()
    expect(screen.getByRole('status', { name: 'Activity stream connected' })).toBeInTheDocument()
  })
})

describe('App · automatic local UI session', () => {
  it('loads normally without a fragment or browser token and uses cookie authentication', async () => {
    vi.stubGlobal('EventSource', MockEventSource)
    localStorage.setItem('hlm_api_token', 'hlm_external_only')
    const { calls } = mockApi(appResponses())
    render(<App />)
    await waitFor(() => expect(calls.some(call => call.url === '/api/v1/ui-mode')).toBe(true))
    expect(window.location.hash).toBe('')
    await waitFor(() => expect(calls.some(call => call.url === '/api/v1/status')).toBe(true))
    await waitFor(() => expect(calls.some(call => call.url === '/api/v1/activity?limit=40')).toBe(true))
    await waitFor(() => expect(calls.some(call => call.url.startsWith('/api/v1/graph/view'))).toBe(true))
    await waitFor(() => expect(streamUrls()).toContain('/api/v1/activity/stream'))
    expect(calls.some(call => call.headers?.Authorization)).toBe(false)
    expect(streamUrls().some(url => url.includes('?token='))).toBe(false)
    expect(screen.queryByText(/API token|required|paste/i)).toBeNull()
  })

  it('preserves an activity event received before the history request resolves', async () => {
    const history = [{ id: 1, event_type: 'history.event', created_at: '2026-01-01T00:00:00Z', payload: {} }]
    const stream = [{ id: 9, event_type: 'stream.event', created_at: '2026-01-01T00:00:01Z', payload: {} }]

    expect(mergeActivityEvents(history, stream)).toEqual([...history, ...stream])
  })

  it('keeps API-token management available for external integrations', async () => {
    const user = userEvent.setup()
    vi.stubGlobal('EventSource', MockEventSource)
    const { calls } = mockApi({
      'POST /api/v1/tokens': { status: 201, body: { token: 'hlm_new', name: 'external', rules: [], admin: false, created_at: '2026-01-02T00:00:00Z' } },
      '/api/v1/tokens': { body: [] },
      ...appResponses(),
    })
    render(<App />)
    await waitFor(() => expect(screen.getByRole('button', { name: /settings/i })).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: /settings/i }))
    await user.click(screen.getByRole('button', { name: /generate token/i }))
    const dialog = screen.getByRole('dialog', { name: /generate token/i })
    await user.type(within(dialog).getByRole('textbox', { name: /token name/i }), 'external')
    await user.click(within(dialog).getByRole('button', { name: /generate token/i }))
    await waitFor(() => expect(within(dialog).getByText(/shown only once/)).toBeInTheDocument())
    await user.click(within(dialog).getByRole('button', { name: /^reveal token$/i }))
    expect(within(dialog).getByText('hlm_new')).toBeInTheDocument()
    const create = calls.find(call => call.method === 'POST' && call.url === '/api/v1/tokens')
    expect(create?.headers?.Authorization).toBeUndefined()
  })

  it('renews the visible cookie session before its idle expiry without a bearer header', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('EventSource', MockEventSource)
    const { calls } = mockApi(appResponses())
    render(<App />)
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve() })

    await act(async () => { await vi.advanceTimersByTimeAsync(25 * 60 * 1000) })

    const statusCalls = calls.filter(call => call.url === '/api/v1/status')
    expect(statusCalls).toHaveLength(2)
    expect(statusCalls[1]?.headers?.Authorization).toBeUndefined()
    vi.useRealTimers()
  })

  it('stops renewal while hidden and validates immediately when visible', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('EventSource', MockEventSource)
    const { calls } = mockApi(appResponses())
    render(<App />)
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
    act(() => document.dispatchEvent(new Event('visibilitychange')))
    await act(async () => { await vi.advanceTimersByTimeAsync(30 * 60 * 1000) })
    expect(calls.filter(call => call.url === '/api/v1/status')).toHaveLength(1)

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
    act(() => document.dispatchEvent(new Event('visibilitychange')))
    expect(calls.filter(call => call.url === '/api/v1/status')).toHaveLength(2)
    vi.useRealTimers()
  })

  it('remembers Approvals for return when cookie authentication receives 401', async () => {
    vi.stubGlobal('EventSource', MockEventSource)
    const { fetchMock } = mockApi(appResponses())
    const view = render(<App />)
    await screen.findByRole('navigation', { name: 'Utility pages' })
    await userEvent.setup().click(screen.getByRole('button', { name: /approvals/i }))
    fetchMock.mockResolvedValueOnce({ ok: false, status: 401, statusText: 'Unauthorized', text: async () => JSON.stringify({ detail: 'expired' }) } as Response)
    vi.spyOn(console, 'error').mockImplementation(() => undefined)
    await api('/api/v1/status').catch(() => undefined)
    expect(sessionStorage.getItem('hlm_ui_return_screen')).toBe('approvals')
    view.unmount()
    render(<App />)
    expect(await screen.findByRole('heading', { name: 'Approvals', level: 1 })).toBeInTheDocument()
  })

  it('shows a 403 renewal error without leaving the visible Approvals view', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('EventSource', MockEventSource)
    sessionStorage.setItem('hlm_ui_return_screen', 'approvals')
    const { fetchMock } = mockApi()
    let statusCalls = 0
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const forbidden = String(input) === '/api/v1/status' && ++statusCalls > 1
      const body = forbidden ? { detail: 'authorization required' } : {}
      return { ok: !forbidden, status: forbidden ? 403 : 200, statusText: forbidden ? 'Forbidden' : 'OK', text: async () => JSON.stringify(body), json: async () => body } as Response
    })
    render(<App />)
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve() })

    await act(async () => { await vi.advanceTimersByTimeAsync(25 * 60 * 1000) })

    expect(screen.getByRole('heading', { name: 'Approvals', level: 1 })).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent('authorization required')
    expect(sessionStorage.getItem('hlm_ui_return_screen')).toBeNull()
  })

  it('does not redirect on 403 authorization errors', async () => {
    vi.stubGlobal('EventSource', MockEventSource)
    const { fetchMock } = mockApi(appResponses())
    render(<App />)
    fetchMock.mockResolvedValueOnce({ ok: false, status: 403, statusText: 'Forbidden', text: async () => JSON.stringify({ detail: 'forbidden' }) } as Response)
    await api('/api/v1/status').catch(() => undefined)
    expect(sessionStorage.getItem('hlm_ui_return_screen')).toBeNull()
  })
})
