import { act, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ToastProvider, useToast } from '../ToastProvider'

function Harness() {
  const { notify } = useToast()
  return <><button onClick={() => notify({ message: 'Saved', severity: 'success' })}>success</button>
    <button onClick={() => notify({ message: 'Action failed', severity: 'error' })}>error</button>
    <button onClick={() => notify({ message: 'Next notice', severity: 'success' })}>next</button></>
}

const renderHarness = () => render(<ToastProvider><Harness /></ToastProvider>)

afterEach(() => vi.useRealTimers())

describe('ToastProvider', () => {
  it('announces success politely and errors assertively', async () => {
    const user = userEvent.setup()
    renderHarness()
    await user.click(screen.getByRole('button', { name: 'success' }))
    expect(screen.getByRole('status')).toHaveTextContent('Saved')
    await user.click(screen.getByRole('button', { name: 'error' }))
    await user.click(screen.getByRole('button', { name: 'Close notification' }))
    expect(screen.getByRole('alert')).toHaveTextContent('Action failed')
  })

  it('dismisses explicitly and displays queued notices in order', async () => {
    const user = userEvent.setup()
    renderHarness()
    await user.click(screen.getByRole('button', { name: 'success' }))
    await user.click(screen.getByRole('button', { name: 'next' }))
    expect(screen.getByRole('status')).toHaveTextContent('Saved')
    await user.click(screen.getByRole('button', { name: 'Close notification' }))
    expect(screen.getByRole('status')).toHaveTextContent('Next notice')
  })

  it('auto-dismisses and clears its timer on unmount', async () => {
    vi.useFakeTimers()
    const { unmount } = renderHarness()
    const setTimeoutSpy = vi.spyOn(globalThis, 'setTimeout')
    const clearTimeoutSpy = vi.spyOn(globalThis, 'clearTimeout')
    act(() => screen.getByRole('button', { name: 'success' }).click())
    expect(screen.getByRole('status')).toHaveTextContent('Saved')
    const toastTimer = setTimeoutSpy.mock.calls.find(([, delay]) => delay === 5000)
    const toastTimerId = toastTimer && setTimeoutSpy.mock.results[setTimeoutSpy.mock.calls.indexOf(toastTimer)]?.value
    expect(toastTimerId).toBeDefined()
    unmount()
    expect(clearTimeoutSpy.mock.calls.some(([id]) => id === toastTimerId)).toBe(true)

    const { unmount: unmountAutoDismiss } = renderHarness()
    act(() => screen.getByRole('button', { name: 'success' }).click())
    act(() => vi.advanceTimersByTime(5000))
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    unmountAutoDismiss()
  })

  it('renders only supplied short copy, never raw payloads or secrets', async () => {
    const { notify } = (() => { let value: ReturnType<typeof useToast> | undefined; function Capture() { value = useToast(); return null }; render(<ToastProvider><Capture /></ToastProvider>); return { get notify() { return value!.notify } } })()
    act(() => notify({ message: 'Token created', severity: 'success' }))
    expect(screen.getByRole('status')).toHaveTextContent('Token created')
    expect(screen.queryByText(/secret|payload|token-value/i)).not.toBeInTheDocument()
  })
})
