import { describe, expect, it, vi } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { App, Approvals, Settings } from '../main'
import type { WriteProposal } from '../main'
import { ToastProvider } from '../ToastProvider'

vi.mock('../TideAtlas', () => ({ TideAtlas: () => null }))

const SETTINGS_BODY = {
  vault_path: '/tmp/hlm-test-vault',
  index_root: '/tmp/hlm-test-vault',
  config_path: '/tmp/hlm-test-config.json',
  memory_capacity: 50,
  embedding_model: null,
  folder_rules: [{ path: 'AI', access: 'propose-write' }],
  folders: ['AI', 'Projects', 'Projects/Client', 'Projects/Private'],
}

const minutesAgo = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString()

const pendingProposal: WriteProposal = {
  id: 7,
  path: 'AI/new.md',
  content: '# New note\n\nSome body text',
  operation: 'create',
  status: 'pending',
  rule_access: 'propose-write',
  requested_at: minutesAgo(4),
  resolved_at: null,
  failure_reason: null,
  diff: '--- a/AI/new.md\n+++ b/AI/new.md\n@@\n+# New note',
  base_hash: 'abc123',
  base_status: 'current',
}

type FetchCall = { url: string; method: string }
type Failure = { status: number; text: string }

/* This workspace has no @types/node: a non-literal import specifier skips tsc's
   module resolution (intentionally untyped; vitest runs on Node). */
declare const process: { cwd(): string }
const fsSpecifier: string = 'node:fs'
const { readFileSync } = (await import(fsSpecifier)) as { readFileSync: (path: string, encoding: 'utf8') => string }

/* vitest runs with the package root as cwd; read the real stylesheet (a ?raw
   import is stubbed to '' because vitest disables CSS processing by default). */
const css = readFileSync(`${process.cwd()}/src/styles.css`, 'utf8')
const normalizedCss = css.replace(/\s+/g, ' ')

/* Queue of GET /api/v1/writes bodies; the last entry repeats for later calls. */
function mockWrites(lists: unknown[], options: { getWrites?: Failure; getActivity?: Failure; postWrites?: Failure; postFailures?: Record<number, Failure>; events?: unknown[] } = {}) {
  let listCalls = 0
  const calls: FetchCall[] = []
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = (init?.method ?? 'GET').toUpperCase()
    calls.push({ url, method })
    const fail = (f: Failure) => ({ ok: f.status >= 200 && f.status < 300, status: f.status, text: async () => f.text } as Response)
    const postMatch = url.match(/\/api\/v1\/writes\/(\d+)\/(approve|reject)$/)
    if (postMatch) {
      const id = Number(postMatch[1])
      if (options.postFailures?.[id]) return fail(options.postFailures[id])
      if (options.postWrites) return fail(options.postWrites)
      /* Mirror the backend: a successful POST returns the resolved proposal. */
      const status = postMatch[2] === 'approve' ? 'applied' : 'rejected'
      const source = (lists[0] as { proposals?: WriteProposal[] })?.proposals?.find(w => w.id === id) ?? ({} as WriteProposal)
      return { ok: true, json: async () => ({ ...source, status, resolved_at: new Date().toISOString() }) } as Response
    }
    if (url === '/api/v1/writes' && method === 'POST') {
      if (options.postWrites) return fail(options.postWrites)
      const body = JSON.parse(String(init?.body ?? '{}')) as { path?: string; content?: string; operation?: string }
      const response = (lists[1] as { proposals?: WriteProposal[] })?.proposals?.[0]
      return { ok: true, json: async () => response ?? { ...pendingProposal, path: body.path ?? '', content: body.content ?? '', operation: body.operation ?? '' } } as Response
    }
    if (options.getWrites && method === 'GET' && /^\/api\/v1\/writes$/.test(url)) return fail(options.getWrites)
    if (url.startsWith('/api/v1/activity')) return options.getActivity ? fail(options.getActivity) : { ok: true, json: async () => ({ events: options.events ?? [] }) } as Response
    if (url.includes('/api/v1/settings')) return { ok: true, json: async () => SETTINGS_BODY } as Response
    if (method === 'GET' && /^\/api\/v1\/writes$/.test(url)) {
      const body = listCalls < lists.length ? lists[listCalls++] : lists[lists.length - 1]
      return { ok: true, json: async () => body } as Response
    }
    return { ok: true, json: async () => ({}) } as Response
  })
  vi.stubGlobal('fetch', fetchMock)
  return { fetchMock, calls }
}

const writesGets = (calls: FetchCall[]) => calls.filter(c => c.url === '/api/v1/writes' && c.method === 'GET')

describe('Settings · vault writes', () => {
  it('keeps settings load failures visible and retries settings', async () => {
    let settingsCalls = 0
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/api/v1/settings') return ++settingsCalls === 1
        ? { ok: false, status: 503, text: async () => 'settings offline' } as Response
        : { ok: false, status: 503, text: async () => 'settings offline' } as Response
      return { ok: true, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<Settings />)
    expect(await screen.findByRole('alert')).toHaveTextContent('settings offline')
    await userEvent.setup().click(screen.getByRole('button', { name: 'Retry settings' }))
    await waitFor(() => expect(settingsCalls).toBe(2))
    expect(screen.getByRole('alert')).toHaveTextContent('settings offline')
  })

  it('derives token permission folders from the legacy graph snapshot', async () => {
    const user = userEvent.setup()
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/api/v1/settings') return { ok: true, json: async () => ({ folders: [] }) } as Response
      if (url === '/api/v1/graph') return { ok: true, json: async () => ({ nodes: [{ path: 'AI/Research/Notes.md' }, { path: 'AI/Overview.md' }] }) } as Response
      if (url === '/api/v1/tokens') return { ok: true, json: async () => [] } as Response
      return { ok: true, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<Settings />)
    await user.click(await screen.findByRole('button', { name: /generate token/i }))
    expect(await screen.findByRole('combobox', { name: 'Permission for AI' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Expand AI' }))
    expect(screen.getByRole('combobox', { name: 'Permission for AI/Research' })).toBeInTheDocument()
    expect(screen.queryByRole('combobox', { name: 'Permission for AI/Research/Notes.md' })).toBeNull()
  })

  it('keeps a graph fallback failure visible when settings have no folders', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/api/v1/settings') return { ok: true, json: async () => ({ folders: [] }) } as Response
      if (url === '/api/v1/graph') return { ok: false, status: 503, text: async () => 'graph offline' } as Response
      return { ok: true, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<Settings />)
    expect(await screen.findByRole('alert')).toHaveTextContent('graph offline')
    expect(screen.getByRole('button', { name: 'Retry settings' })).toBeInTheDocument()
    expect(screen.getByRole('alert')).toBeVisible()
  })

  it('shows a retryable trust status error instead of loading forever', async () => {
    let calls = 0
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/v1/status') {
        calls += 1
        return { ok: false, status: 503, text: async () => 'status offline' } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()
    render(<Settings />)
    await user.click(screen.getByRole('button', { name: 'Health' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('status offline')
    await user.click(screen.getByRole('button', { name: 'Retry trust status' }))
    await waitFor(() => expect(calls).toBe(2))
    expect(screen.queryByText('Loading trust status…')).toBeNull()
  })

  it('does not duplicate the folder policy editor on Settings', async () => {
    mockWrites([{ proposals: [] }])
    render(<Settings />)
    expect(screen.queryByLabelText(/Permission for/)).toBeNull()
    expect(screen.queryByRole('button', { name: /save folder settings/i })).toBeNull()
  })

  it('keeps the folder proposal action visibly labeled and keyboard reachable', async () => {
    mockWrites([{ proposals: [] }])
    render(<Settings />)
    const createFolder = await screen.findByRole('button', { name: 'Create folder proposal' })
    const user = userEvent.setup()
    for (let i = 0; i < 20 && document.activeElement !== createFolder; i++) await user.tab()
    expect(createFolder).toHaveFocus()
    expect(createFolder).toHaveTextContent('Create folder')
    expect(getComputedStyle(createFolder).minHeight).toBe('44px')
  })

  it('keeps the selected request and decision controls prominent with metadata available on demand', async () => {
    mockWrites([{ proposals: [pendingProposal] }])
    render(<Approvals />)
    const card = await screen.findByRole('article', { name: 'write proposal for AI/new.md' })
    expect(within(card).getByText(/create · requested/)).toBeTruthy()
    expect(within(card).getByRole('region', { name: 'Proposal diff for AI/new.md' })).toHaveTextContent('+++ b/AI/new.md')
    const requestDetails = within(card).getByText('Request details').closest('details')
    expect(requestDetails).not.toHaveAttribute('open')
    await userEvent.setup().click(within(card).getByText('Request details'))
    expect(within(card).getByText('Access: propose-write')).toBeTruthy()
    expect(within(card).getByText('Base hash: abc123')).toBeTruthy()
    expect(within(card).getByText('Base hash: abc123')).toBeTruthy()
    expect(within(card).getByText('Base status: current')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Approve AI/new.md' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Deny AI/new.md' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Approve AI/new.md' })).toHaveClass('write-btn', 'MuiButton-root')
    expect(screen.getByRole('button', { name: 'Deny AI/new.md' })).toHaveClass('write-btn', 'MuiButton-root')
    expect(getComputedStyle(screen.getByRole('button', { name: 'Approve AI/new.md' })).minHeight).toBe('44px')
    expect(getComputedStyle(screen.getByRole('button', { name: 'Deny AI/new.md' })).minHeight).toBe('44px')
    expect(screen.getByRole('toolbar', { name: 'Proposal actions for AI/new.md' })).toBeInTheDocument()
  })

  it('selects a proposal in the queue and shows its matching diff and actions', async () => {
    mockWrites([{ proposals: [pendingProposal, { ...pendingProposal, id: 8, path: 'AI/other.md', diff: '+++ b/AI/other.md' }] }])
    render(<Approvals />)
    const approvals = screen.getByRole('region', { name: 'Pending requests' })
    const otherRequest = await within(approvals).findByRole('button', { name: /AI\/other\.md/ })
    await userEvent.setup().click(otherRequest)
    expect(otherRequest).toHaveAttribute('aria-current', 'true')
    expect(await screen.findByRole('region', { name: 'Proposal diff for AI/other.md' })).toHaveTextContent('+++ b/AI/other.md')
    expect(screen.getByRole('button', { name: 'Approve AI/other.md' })).toBeInTheDocument()
    expect(within(document.querySelector('.approvals-intro') as HTMLElement).getByRole('button', { name: 'Approve all (2)' })).toBeInTheDocument()
  })

  it('approves a pending proposal, then refreshes pending and audit lists', async () => {
    const applied: WriteProposal = { ...pendingProposal, status: 'applied', resolved_at: minutesAgo(1) }
    const { calls } = mockWrites([{ proposals: [pendingProposal] }, { proposals: [applied] }])
    render(<Approvals />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Approve AI/new.md' }))
    await waitFor(() => expect(calls.some(c => c.url === '/api/v1/writes/7/approve' && c.method === 'POST')).toBe(true))
    await screen.findByText('All caught up. Nothing needs review.')
    expect(screen.queryByRole('button', { name: 'Approve AI/new.md' })).toBeNull()
    expect(screen.getByText('All caught up. Nothing needs review.')).toBeTruthy()
    await waitFor(() => expect(writesGets(calls).length).toBe(2))
  })

  it('rejects a pending proposal, then refreshes pending and audit lists', async () => {
    const rejected: WriteProposal = { ...pendingProposal, status: 'rejected', resolved_at: minutesAgo(1) }
    const { calls } = mockWrites([{ proposals: [pendingProposal] }, { proposals: [rejected] }])
    render(<Approvals />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Deny AI/new.md' }))
    await waitFor(() => expect(calls.some(c => c.url === '/api/v1/writes/7/reject' && c.method === 'POST')).toBe(true))
    await screen.findByText('All caught up. Nothing needs review.')
    expect(screen.queryByRole('button', { name: 'Deny AI/new.md' })).toBeNull()
    await waitFor(() => expect(writesGets(calls).length).toBe(2))
  })

  it('renders safe mutation activity and omits arbitrary payloads', async () => {
    mockWrites([{ proposals: [] }], { events: [{ id: 8, event_type: 'vault.mutation.failed', created_at: minutesAgo(12), payload: { path: 'AI/failed.md', status: 'failed', failure_reason: 'secret failure' } }, { id: 9, event_type: 'query', created_at: minutesAgo(1), payload: { query: 'secret query' } }] })
    render(<Settings history />)
    expect(await screen.findByText(/AI\/failed.md/)).toBeTruthy()
    expect(screen.getByText(/Actor unavailable/)).toBeTruthy()
    expect(screen.getByText(/secret failure/)).toBeTruthy()
    expect(screen.queryByText(/secret query/)).toBeNull()
  })

  it('announces activity loading, retries errors, and shows an empty state', async () => {
    let resolveActivity!: (response: Response) => void
    let requests = 0
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      if (String(input).startsWith('/api/v1/activity')) {
        requests++
        if (requests === 1) return new Promise<Response>(resolve => { resolveActivity = resolve })
        return Promise.resolve({ ok: true, json: async () => ({ events: [] }) } as Response)
      }
      return Promise.resolve({ ok: true, json: async () => ({}) } as Response)
    }))
    const user = userEvent.setup()
    render(<Settings history />)
    expect(screen.getByText('Loading activity…')).toHaveAttribute('role', 'status')
    resolveActivity({ ok: false, status: 503, text: async () => 'offline' } as Response)
    expect(await screen.findByText(/Activity unavailable/)).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Retry activity' }))
    expect(await screen.findByText('No activity yet.')).toBeTruthy()
    expect(requests).toBe(2)
  })

  it('uses neutral audit wording when a folder proposal is rejected', async () => {
    mockWrites([{ proposals: [] }], { events: [{ id: 10, event_type: 'vault.mutation.rejected', created_at: minutesAgo(3), payload: { path: 'AI/Rejected', status: 'rejected' } }] })
    render(<Settings history />)

    expect(await screen.findByText(/AI\/Rejected/)).toBeTruthy()
    expect(screen.getByText('Write rejected')).toBeTruthy()
    expect(screen.queryByText('folder created')).toBeNull()
  })

  it('shows empty states when there are no writes', async () => {
    mockWrites([{ proposals: [] }])
    render(<Approvals />)
    expect(await screen.findByText('All caught up. Nothing needs review.')).toBeTruthy()
  })

  it('submits an accessible folder proposal and renders its pending state', async () => {
    const { calls, fetchMock } = mockWrites([{ proposals: [] }, { proposals: [{
      ...pendingProposal, path: 'AI/Inbox', content: '', operation: 'mkdir',
    }] }])
    render(<Settings />)
    const user = userEvent.setup()

    await user.type(await screen.findByLabelText('New folder path'), 'AI/Inbox')
    await user.click(screen.getByRole('button', { name: 'Create folder proposal' }))

    await waitFor(() => expect(calls).toContainEqual({ url: '/api/v1/writes', method: 'POST' }))
    expect(JSON.parse(String(fetchMock.mock.calls.find(([, init]) => init?.method === 'POST' && String(init.body).includes('mkdir'))?.[1]?.body))).toEqual({ path: 'AI/Inbox', content: '', operation: 'mkdir' })
    expect(screen.queryByText('mkdir')).toBeNull()
  })

  it('exposes a folder proposal error and re-enables the form after a forbidden response', async () => {
    mockWrites([{ proposals: [] }], { postWrites: { status: 403, text: 'folder proposals are not allowed' } })
    render(<Settings />)
    const user = userEvent.setup()
    const input = await screen.findByLabelText('New folder path')
    await user.type(input, 'AI/Private')
    await user.click(screen.getByRole('button', { name: 'Create folder proposal' }))

    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('folder proposals are not allowed')
    expect(screen.getByRole('button', { name: 'Create folder proposal' })).toBeEnabled()
  })

  it('shows an error state with retry when the writes API fails', async () => {
    const { calls } = mockWrites([{ proposals: [pendingProposal] }], { getWrites: { status: 500, text: 'vault is unavailable' } })
    render(<Approvals />)
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('vault is unavailable')
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Retry pending changes' }))
    await waitFor(() => expect(writesGets(calls).length).toBe(2))
  })

  it('surfaces a per-proposal action error and re-enables the controls', async () => {
    mockWrites([{ proposals: [pendingProposal] }], { postWrites: { status: 400, text: 'proposal 7 is already applied, not pending' } })
    render(<Approvals />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Approve AI/new.md' }))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('already applied')
    const approve = screen.getByRole('button', { name: 'Approve AI/new.md' }) as HTMLButtonElement
    const reject = screen.getByRole('button', { name: 'Deny AI/new.md' }) as HTMLButtonElement
    expect(approve.disabled).toBe(false)
    expect(reject.disabled).toBe(false)
  })

  it('announces proposal mutation failures without hiding the inline recovery detail', async () => {
    mockWrites([{ proposals: [pendingProposal] }], { postWrites: { status: 400, text: 'proposal 7 is no longer pending' } })
    render(<ToastProvider><Approvals /></ToastProvider>)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Deny AI/new.md' }))
    expect(await screen.findByText('Proposal denial failed')).toBeTruthy()
    expect(await screen.findByText(/no longer pending/)).toBeTruthy()
  })

  it('triggers approve from the keyboard', async () => {
    const { calls } = mockWrites([{ proposals: [pendingProposal] }])
    render(<Approvals />)
    const user = userEvent.setup()
    const approve = await screen.findByRole('button', { name: 'Approve AI/new.md' })
    approve.focus()
    await user.keyboard('{Enter}')
    await waitFor(() => expect(calls.some(c => c.url === '/api/v1/writes/7/approve' && c.method === 'POST')).toBe(true))
  })

  it('does not expose proposal content when the server provides no diff', async () => {
    mockWrites([{ proposals: [{ ...pendingProposal, diff: null, base_hash: null, base_status: null }] }])
    render(<Approvals />)
    const card = await screen.findByRole('article', { name: 'write proposal for AI/new.md' })
    expect(within(card).getByText('Diff unavailable for this proposal.')).toBeInTheDocument()
    expect(within(card).queryByText('Some body text')).toBeNull()
  })

  it('moves the proposal to the audit before the post-success refresh settles', async () => {
    const applied: WriteProposal = { ...pendingProposal, status: 'applied', resolved_at: minutesAgo(1) }
    let refreshGets = 0
    let resolveRefresh: (value: Response) => void = () => undefined
    const calls: FetchCall[] = []
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      calls.push({ url, method })
      if (url.includes('/api/v1/settings')) return { ok: true, json: async () => SETTINGS_BODY } as Response
      if (/\/api\/v1\/writes\/\d+\/approve$/.test(url)) {
        return { ok: true, json: async () => applied } as Response
      }
      if (method === 'GET' && /^\/api\/v1\/writes$/.test(url)) {
        refreshGets += 1
        if (refreshGets === 1) return { ok: true, json: async () => ({ proposals: [pendingProposal] }) } as Response
        return new Promise<Response>(resolve => { resolveRefresh = resolve })
      }
      return { ok: true, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<Approvals />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Approve AI/new.md' }))
    await waitFor(() => expect(calls.some(c => c.url === '/api/v1/writes/7/approve' && c.method === 'POST')).toBe(true))
    await waitFor(() => expect(refreshGets).toBe(2))
    /* While the refresh is in flight the POST response must already have moved the
       proposal into the audit: no stale action, resolved state clear. */
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Approve AI/new.md' })).toBeNull())
    expect(await screen.findByText('All caught up. Nothing needs review.')).toBeTruthy()
    resolveRefresh({ ok: true, json: async () => ({ proposals: [applied] }) } as Response)
    /* The settled refresh must not duplicate the audit entry. */
    await waitFor(() => expect(screen.queryByText('applied')).toBeNull())
  })

  it('keeps a resolved proposal non-actionable when the post-success refresh fails', async () => {
    const applied: WriteProposal = { ...pendingProposal, status: 'applied', resolved_at: minutesAgo(1) }
    let refreshGets = 0
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      if (url.includes('/api/v1/settings')) return { ok: true, json: async () => SETTINGS_BODY } as Response
      if (/\/api\/v1\/writes\/\d+\/approve$/.test(url)) {
        return { ok: true, json: async () => applied } as Response
      }
      if (method === 'GET' && /^\/api\/v1\/writes$/.test(url)) {
        refreshGets += 1
        if (refreshGets === 1) return { ok: true, json: async () => ({ proposals: [pendingProposal] }) } as Response
        if (refreshGets === 2) return { ok: false, status: 500, text: async () => 'vault is unavailable' } as Response
        /* The retry lands on a stale snapshot that still lists the proposal as pending. */
        return { ok: true, json: async () => ({ proposals: [pendingProposal] }) } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<Approvals />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Approve AI/new.md' }))
    const stale = await screen.findByText(/live update failed/)
    const bar = stale.closest('.writes-stale')
    expect(bar).toBeTruthy()
    /* The POST response moved the proposal into the audit: no stale action can
       fire again, and the resolved state is clear. */
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Approve AI/new.md' })).toBeNull())
    expect(screen.queryByRole('button', { name: 'Deny AI/new.md' })).toBeNull()
    expect(screen.getByText('All caught up. Nothing needs review.')).toBeTruthy()
    /* The stale note's retry re-fetches the list… */
    await user.click(within(bar as HTMLElement).getByRole('button', { name: 'Retry pending changes' }))
    await waitFor(() => expect(refreshGets).toBe(3))
    /* …and a stale snapshot must not reintroduce the pending card or duplicate UI. */
    await waitFor(() => expect(screen.queryByText(/live update failed/)).toBeNull())
    expect(screen.queryByRole('button', { name: 'Approve AI/new.md' })).toBeNull()
    expect(screen.queryByText('applied')).toBeNull()
  })

  it('renders the proposal queue with decision controls and no audit controls', async () => {
    mockWrites([{ proposals: [pendingProposal] }])
    const { container } = render(<Approvals />)
    await screen.findByRole('article', { name: 'write proposal for AI/new.md' })
    expect(screen.queryByLabelText('New folder path')).toBeNull()
    const section = container.querySelector('.writes-section')
    expect(section).toBeTruthy()
    expect(section?.querySelectorAll('.writes-panel').length).toBe(1)
    expect(container.querySelector('.audit-region')).toBeNull()
    const card = container.querySelector('.write-card')
    expect(card?.querySelector('.write-card-head')?.textContent).toContain('requested')
    expect(card?.querySelectorAll('.write-actions button').length).toBe(2)
  })

  it('keeps activity history in its own view instead of Settings', async () => {
    const audit = Array.from({ length: 11 }, (_, index) => ({
      id: 100 + index,
      event_type: 'vault.mutation.applied',
      payload: { path: `AI/audit-${index}.md` },
      created_at: minutesAgo(index + 1),
    }))
    const { calls } = mockWrites([{ proposals: [] }], { events: audit })
    render(<Settings />)
    const navigation = screen.getByRole('group', { name: 'Settings sections' })
    expect(within(navigation).getAllByRole('button').map(button => button.textContent)).toEqual(['Access', 'Memory', 'Health'])
    expect(screen.queryByRole('button', { name: 'Activity' })).not.toBeInTheDocument()
    expect(calls.some(call => call.url.startsWith('/api/v1/activity'))).toBe(false)
  })

  it('collapses the writes layout and stacks card actions at narrow widths', () => {
    const media700 = normalizedCss.slice(normalizedCss.indexOf('@media (max-width: 700px)'), normalizedCss.indexOf('@media (prefers-reduced-motion'))
    expect(media700).toContain('.write-card-foot, .activity-history-heading { align-items: flex-start; flex-direction: column')
    expect(media700).toContain('.write-actions .write-btn { flex: 1; min-height: 44px; }')
    expect(media700).toContain('.write-actions .write-action-error { width: 100%; }')
  })

  it('keeps utility navigation overlayed on compact screens and keyboard-visible', () => {
    const compact = normalizedCss.slice(normalizedCss.indexOf('@media (max-width: 700px)'))
    expect(compact).toContain('.app-primary-nav { top: 8px; left: 50%; right: auto;')
    expect(compact).toContain('.atlas-controls { top: 70px !important; right: 8px !important;')
    expect(compact).toContain('.atlas-readout { top: 122px; right: 8px; bottom: auto; transform: none; max-width: calc(54vw - 24px);')
    expect(compact).toContain('@media (max-width: 360px) { .atlas-readout { top: calc(122px + 30vh + 8px);')
    expect(compact).toContain('.atlas-feature-browser { left: 8px; top: 122px;')
    expect(compact).toContain('.app-primary-nav .app-nav-link { width: 44px; min-height: 44px; padding: 0; }')
    expect(css).toContain('.MuiButtonBase-root:focus-visible')
    expect(css).toContain('outline: 3px solid')
  })

  it('gives native permission selects explicit programmatic names', () => {
    expect(css).toContain('select:focus-visible')
  })

  it('renders one Tokens section heading on standalone Settings', async () => {
    mockWrites([{ proposals: [] }])
    render(<Settings />)
    await screen.findByText('Tokens')
    expect(screen.getAllByRole('heading', { name: 'Tokens' })).toHaveLength(1)
    expect(screen.getByRole('heading', { name: 'Access & safety' })).toBeTruthy()
  })

  it('shows one Settings section at a time without refetching when navigating', async () => {
    const { calls } = mockWrites([{ proposals: [] }], { events: [
      { id: 1, event_type: 'vault.mutation.applied', created_at: minutesAgo(1), payload: { path: 'AI/example.md' } },
    ] })
    const user = userEvent.setup()
    const { container } = render(<Settings />)
    await screen.findByText('Tokens')
    const navigation = screen.getByRole('group', { name: 'Settings sections' })
    expect(within(navigation).getByRole('button', { name: 'Access' })).toHaveAttribute('aria-pressed', 'true')
    expect(container.querySelector('.access-settings-panel')).not.toHaveAttribute('hidden')
    expect(screen.queryByRole('heading', { name: 'Memory state' })).not.toBeInTheDocument()
    await user.type(screen.getByRole('textbox', { name: 'New folder path' }), 'AI/inbox')
    const initialFetchCount = calls.length

    await user.click(within(navigation).getByRole('button', { name: 'Memory' }))
    const memoryPanel = container.querySelector('.memory-settings-panel') as HTMLElement
    expect(await within(memoryPanel).findByRole('heading', { name: 'Recall state' })).toBeInTheDocument()
    expect(container.querySelector('.memory-settings-panel')).not.toHaveAttribute('hidden')
    expect(container.querySelector('.access-settings-panel')).toHaveAttribute('hidden')

    await user.click(within(navigation).getByRole('button', { name: 'Health' }))
    expect(await screen.findByRole('heading', { name: 'Trust summary' })).toBeInTheDocument()
    await user.click(within(navigation).getByRole('button', { name: 'Access' }))
    expect(screen.getByRole('textbox', { name: 'New folder path' })).toHaveValue('AI/inbox')
    expect(within(navigation).queryByRole('button', { name: 'Activity' })).toBeNull()
    expect(calls).toHaveLength(initialFetchCount)
  })

  it('renders the shared page heading through the App shell', async () => {
    mockWrites([{ proposals: [] }])
    vi.stubGlobal('EventSource', class { close() {} addEventListener() {} removeEventListener() {} })
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: /Settings/ }))
    expect(screen.getByRole('heading', { name: 'Settings', level: 1 })).toBeTruthy()
    expect(screen.getAllByRole('heading', { name: 'Tokens' })).toHaveLength(1)
    expect(screen.getByRole('dialog')).toHaveClass('utility-modal')
    expect(screen.getByRole('dialog').querySelector('.MuiDialogTitle-root')).toBeInTheDocument()
    expect(screen.getByRole('dialog').querySelector('.MuiDialogContent-root')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Settings', level: 1 })).toHaveClass('utility-modal-title')
    expect(normalizedCss).toContain('.utility-modal .MuiDialogActions-root')
  })

  it('switches an open utility dialog to fullscreen when the viewport becomes narrow', async () => {
    vi.stubGlobal('EventSource', class { close() {} addEventListener() {} removeEventListener() {} })
    let matches = false
    let onChange: ((event: MediaQueryListEvent) => void) | undefined
    vi.stubGlobal('matchMedia', vi.fn(() => ({
      get matches() { return matches },
      media: '(max-width:700px)',
      addEventListener: (_type: string, listener: (event: MediaQueryListEvent) => void) => { onChange = listener },
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })))
    mockWrites([{ proposals: [] }])
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: /Settings/ }))
    expect(screen.getByRole('dialog')).not.toHaveClass('MuiDialog-paperFullScreen')

    matches = true
    act(() => onChange?.({ matches, media: '(max-width:700px)' } as MediaQueryListEvent))
    expect(screen.getByRole('dialog')).toHaveClass('MuiDialog-paperFullScreen')
  })

  it('keeps write review controls out of Settings', async () => {
    mockWrites([{ proposals: [pendingProposal] }])
    render(<Settings />)
    await screen.findByText('Tokens')
    expect(screen.queryByRole('button', { name: 'Approve AI/new.md' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Deny AI/new.md' })).toBeNull()
  })

  it('shows redacted activity without token details', async () => {
    mockWrites([{ proposals: [] }], { events: [
      { id: 1, event_type: 'token_created', created_at: '2026-11-18T12:00:00Z', payload: { redacted: true, actor: { name: 'private-actor' }, target: { name: 'private-token' }, path: 'private-path', status: 'private-status' } },
    ] })
    render(<Settings history />)
    expect(await screen.findByText(/Details visible to admin tokens only/)).toBeTruthy()
    expect(screen.queryByText(/private-(actor|token|path|status)/)).toBeNull()
    expect(screen.queryByText(/Actor unavailable/)).toBeNull()
  })

  it('opens grouped activity as a directly navigable page', async () => {
    mockWrites([{ proposals: [] }], { events: [
      { id: 1, event_type: 'token_created', created_at: '2026-11-18T12:00:00Z', payload: { actor: { source: 'Web UI' }, target: { name: 'agent' } } },
      { id: 2, event_type: 'vault.mutation.rejected', created_at: '2026-11-17T12:00:00Z', payload: { path: 'AI/rejected.md' } },
    ] })
    vi.stubGlobal('EventSource', class { close() {} addEventListener() {} removeEventListener() {} })
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: /Settings/ }))
    await user.click(screen.getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await user.click(screen.getByRole('button', { name: /Activity history/ }))
    expect(screen.getByRole('dialog', { name: 'Activity history' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Recorded changes', level: 2 })).toBeInTheDocument()
    expect(screen.getByRole('list', { name: 'Dated activity' })).toHaveClass('MuiStack-root')
    expect(normalizedCss).not.toMatch(/\.activity-history-screen \.history-masthead\s*\{[^}]*display\s*:\s*none/i)
    expect(normalizedCss).toMatch(/\.utility-modal \.history-masthead\s*\{[^}]*display:\s*block/i)
    expect(screen.getByText('CAPTAIN’S LOG / EVENT REGISTER')).toBeVisible()
    expect(screen.getByRole('dialog', { name: 'Activity history' })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: 'Tokens' })).toBeNull()
    expect(await screen.findByText(/AI\/rejected.md/)).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Activity history', level: 1 })).toBeInTheDocument()
    expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(2)
    await user.click(screen.getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await user.click(screen.getByRole('button', { name: /Settings/ }))
    expect(await screen.findByRole('heading', { name: 'Tokens' })).toBeTruthy()
  })

  it('shows three utility destinations and a pending approvals badge', async () => {
    mockWrites([{ proposals: [pendingProposal] }])
    vi.stubGlobal('EventSource', class { close() {} addEventListener() {} removeEventListener() {} })
    render(<App />)
    const navigation = await screen.findByRole('navigation', { name: 'Utility pages' })
    expect(navigation.querySelectorAll('li')).toHaveLength(3)
    expect(screen.getByRole('button', { name: /Approvals/ })).toBeTruthy()
    expect(screen.getByRole('button', { name: /Settings/ })).toBeTruthy()
    expect(screen.getByRole('button', { name: /Activity history/ })).toBeTruthy()
    expect(await screen.findByText('1')).toBeTruthy()
    await userEvent.setup().click(screen.getByRole('button', { name: /Approvals/ }))
    expect(await screen.findByRole('article', { name: 'write proposal for AI/new.md' })).toBeTruthy()
  })

  it('navigates directly between Activity and Settings', async () => {
    mockWrites([{ proposals: [] }])
    vi.stubGlobal('EventSource', class { close() {} addEventListener() {} removeEventListener() {} })
    const user = userEvent.setup()
    render(<App />)
    await user.click(await screen.findByRole('button', { name: /Activity history/ }))
    expect(screen.getByRole('dialog', { name: 'Activity history' })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await user.click(screen.getByRole('button', { name: /Settings/ }))
    expect(screen.getByRole('dialog', { name: 'Settings' })).toBeTruthy()
  })

  it('requires closing a utility dialog before opening another from the main toolbar', async () => {
    mockWrites([{ proposals: [] }], { events: [
      { id: 1, event_type: 'vault.mutation.applied', created_at: '2026-12-02T12:00:00Z', payload: { path: 'AI/harbor.md' } },
    ] })
    vi.stubGlobal('EventSource', class { close() {} addEventListener() {} removeEventListener() {} })
    const user = userEvent.setup()
    render(<App />)

    await user.click(await screen.findByRole('button', { name: /Settings/ }))
    const dialog = screen.getByRole('dialog', { name: 'Settings' })
    expect(within(dialog).queryByRole('navigation', { name: 'Harbor stations' })).toBeNull()
    expect(within(dialog).queryByRole('button', { name: /^Activity history/ })).toBeNull()
    expect(within(dialog).queryByRole('button', { name: /^Approvals/ })).toBeNull()
    await user.click(within(dialog).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await user.click(screen.getByRole('button', { name: /Approvals/ }))
    expect(await screen.findByRole('dialog', { name: 'Approvals' })).not.toBe(dialog)
  })

  it('requires confirmation before denying every pending proposal', async () => {
    const second: WriteProposal = { ...pendingProposal, id: 8, path: 'AI/second.md' }
    const { calls } = mockWrites([{ proposals: [pendingProposal, second] }])
    render(<Approvals />)
    const user = userEvent.setup()

    await user.click(await screen.findByRole('button', { name: /Deny all/ }))
    expect(screen.getByText('Deny all 2 pending requests? The vault will not be modified.')).toBeInTheDocument()
    expect(calls.filter(call => call.method === 'POST')).toHaveLength(0)

    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(calls.filter(call => call.method === 'POST')).toHaveLength(0)

    await user.click(screen.getByRole('button', { name: /Deny all/ }))
    await user.click(screen.getByRole('button', { name: 'Confirm deny all' }))
    await screen.findByText('All caught up. Nothing needs review.')
    expect(calls).toContainEqual({ url: '/api/v1/writes/7/reject', method: 'POST' })
    expect(calls).toContainEqual({ url: '/api/v1/writes/8/reject', method: 'POST' })
    expect(document.querySelector('.writes-bulk-status')).toHaveTextContent('2 of 2 denied')
  })

  it('shows full activity in the Activity History view', async () => {
    mockWrites([{ proposals: [] }], { events: [
      ...Array.from({ length: 7 }, (_, index) => ({ id: index + 1, event_type: 'vault.mutation.applied', created_at: `2026-11-${String(20 - index).padStart(2, '0')}T12:00:00Z`, payload: { path: `AI/${index}.md` } })),
    ] })
    render(<Settings history />)
    expect(await screen.findByText(/AI\/0\.md/)).toBeInTheDocument()
    expect(screen.getByText(/AI\/6\.md/)).toBeInTheDocument()
    expect(document.querySelectorAll('.audit-row')).toHaveLength(7)
  })

  it('uses the approved empty approvals message', async () => {
    mockWrites([{ proposals: [] }])
    render(<Approvals />)
    expect(await screen.findByText('All caught up. Nothing needs review.')).toBeTruthy()
  })

  it('does not fetch Settings-only data in Approvals mode', async () => {
    const { calls } = mockWrites([{ proposals: [] }])
    render(<Approvals />)
    await screen.findByText('All caught up. Nothing needs review.')
    expect(calls.some(call => /\/api\/v1\/(settings|graph|tokens|activity)/.test(call.url))).toBe(false)
  })

  it('uses full workspace width for the approvals view', async () => {
    mockWrites([{ proposals: [pendingProposal] }])
    const { container } = render(<Approvals />)
    await screen.findByRole('article', { name: 'write proposal for AI/new.md' })
    const workspace = container.querySelector('.settings-workspace-layout')
    /* Approvals-only modifier: the Settings split grid must not leave a dead column. */
    expect(workspace).toHaveAttribute('data-layout', 'approvals-full')
    expect(workspace?.querySelector('.writes-section')).toHaveClass('MuiGrid-root')
    expect(workspace?.querySelector('.approval-context')).toBeNull()
    expect(screen.queryByText(/Recent activity/)).toBeNull()
    expect(screen.getByRole('navigation', { name: 'Pending proposal queue' })).toBeInTheDocument()
    expect(workspace?.querySelector('.write-card')).toHaveClass('MuiCard-root')
    expect(workspace?.querySelector('.write-card .MuiCardContent-root')).toBeInTheDocument()
  })

  it('approves every current pending proposal through the per-proposal route', async () => {
    const second: WriteProposal = { ...pendingProposal, id: 8, path: 'AI/second.md' }
    const applied7: WriteProposal = { ...pendingProposal, status: 'applied', resolved_at: minutesAgo(1) }
    const applied8: WriteProposal = { ...second, status: 'applied', resolved_at: minutesAgo(1) }
    const { calls } = mockWrites(
      [{ proposals: [pendingProposal, second] }, { proposals: [applied7, applied8] }],
    )
    const { container } = render(<Approvals />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: /Approve all/ }))
    await screen.findByText('All caught up. Nothing needs review.')
    /* Each proposal goes through its own route — no bulk endpoint. */
    expect(calls).toContainEqual({ url: '/api/v1/writes/7/approve', method: 'POST' })
    expect(calls).toContainEqual({ url: '/api/v1/writes/8/approve', method: 'POST' })
    expect(container.querySelector('.writes-bulk-status')?.textContent).toContain('2 of 2 approved')
    expect(screen.queryByRole('button', { name: 'Approve AI/new.md' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Approve AI/second.md' })).toBeNull()
  })

  it('reports approve-all partial failures and keeps the failed card actionable', async () => {
    const second: WriteProposal = { ...pendingProposal, id: 8, path: 'AI/second.md' }
    const applied7: WriteProposal = { ...pendingProposal, status: 'applied', resolved_at: minutesAgo(1) }
    mockWrites(
      [{ proposals: [pendingProposal, second] }, { proposals: [applied7, second] }],
      { postFailures: { 8: { status: 400, text: 'proposal 8 is already applied, not pending' } } },
    )
    const { container } = render(<Approvals />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: /Approve all/ }))
    /* The failure is announced per card and in the summary — never silent. */
    expect(await screen.findByRole('alert')).toHaveTextContent('already applied')
    const status = container.querySelector('.writes-bulk-status')
    expect(status?.textContent).toContain('1 of 2 approved')
    expect(status?.textContent).toContain('AI/second.md')
    /* The failed proposal stays pending and actionable — not marked successful. */
    expect(screen.getByRole('button', { name: 'Approve AI/second.md' })).toBeEnabled()
  })

  it('issues approve-all requests sequentially — the second is not sent until the first resolves', async () => {
    const second: WriteProposal = { ...pendingProposal, id: 8, path: 'AI/second.md' }
    const applied7: WriteProposal = { ...pendingProposal, status: 'applied', resolved_at: minutesAgo(1) }
    const applied8: WriteProposal = { ...second, status: 'applied', resolved_at: minutesAgo(1) }

    /* Hold the first approval in flight; a concurrent (Promise.all) fan-out
       would fire the second POST before this resolves and fail the check below. */
    let resolveFirst: (value: Response) => void = () => undefined
    const firstApproval = new Promise<Response>(resolve => { resolveFirst = resolve })
    let listCalls = 0
    const calls: FetchCall[] = []
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      calls.push({ url, method })
      if (url === '/api/v1/writes/7/approve') return firstApproval
      if (url === '/api/v1/writes/8/approve') return { ok: true, json: async () => applied8 } as Response
      if (method === 'GET' && /^\/api\/v1\/writes$/.test(url)) {
        listCalls += 1
        const list = listCalls === 1 ? [pendingProposal, second]
          : listCalls === 2 ? [applied7, second]
          : [applied7, applied8]
        return { ok: true, json: async () => ({ proposals: list }) } as Response
      }
      return { ok: true, json: async () => ({}) } as Response
    })
    vi.stubGlobal('fetch', fetchMock)

    const { container } = render(<Approvals />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: /Approve all/ }))
    await waitFor(() => expect(calls).toContainEqual({ url: '/api/v1/writes/7/approve', method: 'POST' }))
    /* The first request is still in flight: the second must not have started. */
    expect(calls.some(c => c.url === '/api/v1/writes/8/approve')).toBe(false)

    resolveFirst({ ok: true, json: async () => applied7 } as Response)
    await waitFor(() => expect(calls).toContainEqual({ url: '/api/v1/writes/8/approve', method: 'POST' }))
    await screen.findByText('All caught up. Nothing needs review.')
    expect(container.querySelector('.writes-bulk-status')?.textContent).toContain('2 of 2 approved')
  })

  it('hides approve-all when there are no pending proposals', async () => {
    mockWrites([{ proposals: [] }])
    render(<Approvals />)
    expect(await screen.findByText('All caught up. Nothing needs review.')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Approve all/ })).toBeNull()
  })
})
