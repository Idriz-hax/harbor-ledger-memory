import { afterEach, vi } from 'vitest'
import { cleanup } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import { createMockCore, cytoscapeMock } from './cytoscape-mock'

vi.mock('cytoscape', () => ({
  default: Object.assign(
    (options: { elements?: Array<{ data: Record<string, unknown> }> }) => createMockCore(options),
    /* cytoscape.use registers extensions (e.g. fcose); the mock core ignores them. */
    { use: () => undefined },
  ),
}))

/* Node 22+ exposes a native `localStorage` global as a getter-only accessor that
   returns undefined unless --localstorage-file is set. vitest's jsdom environment
   shares globalThis with `window`, so that accessor shadows jsdom's real Storage and
   every `localStorage.getItem`/`setItem`/`clear` throws "Cannot read properties of
   undefined". Redefine both stores with in-memory implementations so the suite is
   hermetic and independent of the Node version. */
class MemoryStorage {
  private store = new Map<string, string>()
  get length(): number { return this.store.size }
  key(index: number): string | null { return [...this.store.keys()][index] ?? null }
  getItem(key: string): string | null { return this.store.get(key) ?? null }
  setItem(key: string, value: string): void { this.store.set(key, String(value)) }
  removeItem(key: string): void { this.store.delete(key) }
  clear(): void { this.store.clear() }
}

const localStorageStore = new MemoryStorage()
const sessionStorageStore = new MemoryStorage()
Object.defineProperty(globalThis, 'localStorage', { value: localStorageStore, configurable: true, writable: true })
Object.defineProperty(globalThis, 'sessionStorage', { value: sessionStorageStore, configurable: true, writable: true })

/* jsdom has no EventSource. main.tsx opens the activity stream unconditionally, so a
   full-app render crashes with "EventSource is not defined" unless it is stubbed. This
   inert default keeps those renders alive; tests that assert on streams stub their own
   via vi.stubGlobal (e.g. token-auth's MockEventSource), which takes precedence and is
   restored over this default by vi.unstubAllGlobals(). */
class DefaultEventSource {
  url: string
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  private listeners = new Map<string, EventListener[]>()
  constructor(url: string) { this.url = url }
  addEventListener(type: string, listener: EventListener): void {
    const list = this.listeners.get(type) ?? []
    list.push(listener)
    this.listeners.set(type, list)
  }
  removeEventListener(type: string, listener: EventListener): void {
    this.listeners.set(type, (this.listeners.get(type) ?? []).filter(l => l !== listener))
  }
  close(): void { /* inert */ }
}
Object.defineProperty(globalThis, 'EventSource', { value: DefaultEventSource, configurable: true, writable: true })

/* jsdom's HTMLCanvasElement.getContext logs a "Not implemented" error on every
   call. The motion layer probes for a 2d context when it mounts, so stub it to
   return null silently — headless renders have no canvas surface to draw on. */
HTMLCanvasElement.prototype.getContext = (() => null) as never

afterEach(() => {
  cleanup()
  cytoscapeMock.reset()
  vi.unstubAllGlobals()
  localStorageStore.clear()
  sessionStorageStore.clear()
})