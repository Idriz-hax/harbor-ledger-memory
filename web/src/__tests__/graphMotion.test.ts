import { describe, expect, it, vi } from 'vitest'
import { AMBIENT_ACTIVE_MS, AMBIENT_INTERVAL, GraphMotionLayer, IDLE_STOP_MS, MAX_PARTICLES, easeInOut, type ParticleSpawn } from '../graphMotion'

type StubCtx = {
  arcs: number
  clear: number
  setTransform: ReturnType<typeof vi.fn>
  clearRect: ReturnType<typeof vi.fn>
  createRadialGradient: ReturnType<typeof vi.fn>
  beginPath: ReturnType<typeof vi.fn>
  arc: ReturnType<typeof vi.fn>
  fill: ReturnType<typeof vi.fn>
  moveTo: ReturnType<typeof vi.fn>
  lineTo: ReturnType<typeof vi.fn>
  stroke: ReturnType<typeof vi.fn>
  globalAlpha: number
  globalCompositeOperation: string
  fillStyle: string
  strokeStyle: string
  lineWidth: number
  lineCap: string
}

const stubContext = (): StubCtx => ({
  arcs: 0,
  clear: 0,
  setTransform: vi.fn(),
  clearRect: vi.fn(),
  createRadialGradient: vi.fn(() => ({ addColorStop: vi.fn() })),
  beginPath: vi.fn(),
  arc: vi.fn(() => { /* recorded below */ }),
  fill: vi.fn(),
  moveTo: vi.fn(),
  lineTo: vi.fn(),
  stroke: vi.fn(),
  globalAlpha: 1,
  globalCompositeOperation: '',
  fillStyle: '',
  strokeStyle: '',
  lineWidth: 1,
  lineCap: 'butt',
})

const stubCanvas = (ctx: StubCtx | null = stubContext()) => ({
  clientWidth: 800,
  clientHeight: 600,
  width: 0,
  height: 0,
  getContext: () => ctx,
}) as unknown as HTMLCanvasElement

/* The activity listeners attach in start(); jsdom-free tests that start the
   loop need a canvas that accepts them. */
const interactiveCanvas = (ctx: StubCtx | null = stubContext()) => {
  const canvas = stubCanvas(ctx) as unknown as Record<string, unknown>
  canvas.addEventListener = () => undefined
  canvas.removeEventListener = () => undefined
  return canvas as unknown as HTMLCanvasElement
}

const point = (x: number, y: number) => ({
  position: () => ({ x, y }),
  data: (field: string) => (field === 'color' ? '#69d388' : undefined),
})

const stubCore = (edgeCount = 3) => ({
  pan: () => ({ x: 0, y: 0 }),
  zoom: () => 1,
  edges: () => Array.from({ length: edgeCount }, (_, index) => {
    const source = point(index * 10, 0)
    const target = point(index * 10 + 40, 30)
    return { source: () => source, target: () => target }
  }),
}) as never

describe('easeInOut', () => {
  it('maps the endpoints exactly and stays monotonic', () => {
    expect(easeInOut(0)).toBe(0)
    expect(easeInOut(1)).toBe(1)
    expect(easeInOut(0.5)).toBeCloseTo(0.5)
    let previous = -1
    for (let step = 0; step <= 20; step += 1) {
      const value = easeInOut(step / 20)
      expect(value).toBeGreaterThanOrEqual(previous)
      previous = value
    }
  })
})

describe('GraphMotionLayer', () => {
  it('caps the particle pool', () => {
    const layer = new GraphMotionLayer(stubCanvas(), () => stubCore())
    const spawn: ParticleSpawn = { source: { x: 0, y: 0 }, target: { x: 100, y: 0 }, color: '#69d388' }
    for (let index = 0; index < MAX_PARTICLES + 10; index += 1) layer.spawn(spawn)
    expect(layer.particleCount()).toBe(MAX_PARTICLES)
    layer.stop()
  })

  it('ambient flow spawns particles along random links', () => {
    const layer = new GraphMotionLayer(stubCanvas(), () => stubCore(5))
    layer.ambientSpawn(AMBIENT_INTERVAL)
    expect(layer.particleCount()).toBe(1)
    /* The interval gate suppresses a second spawn inside the window. */
    layer.ambientSpawn(AMBIENT_INTERVAL + 10)
    expect(layer.particleCount()).toBe(1)
    layer.ambientSpawn(AMBIENT_INTERVAL * 2)
    expect(layer.particleCount()).toBe(2)
    layer.stop()
  })

  it('reduced motion silences the ambient flow', () => {
    const layer = new GraphMotionLayer(stubCanvas(), () => stubCore())
    layer.setReducedMotion(true)
    layer.ambientSpawn(AMBIENT_INTERVAL)
    expect(layer.particleCount()).toBe(0)
    layer.stop()
  })

  it('draws glowing particles that follow the viewport transform', () => {
    const ctx = stubContext()
    const layer = new GraphMotionLayer(stubCanvas(ctx), () => ({
      pan: () => ({ x: 12, y: -8 }),
      zoom: () => 2,
      edges: () => [],
    }) as never)
    layer.spawn({ source: { x: 0, y: 0 }, target: { x: 100, y: 0 }, color: '#69d388', duration: 100 })
    /* First tick advances the particle by one frame (16ms of a 100ms life). */
    layer.tick(10)
    expect(ctx.clearRect).toHaveBeenCalledTimes(1)
    expect(ctx.arc).toHaveBeenCalledTimes(1)
    /* The streak trail is stroked behind the head glow. */
    expect(ctx.stroke).toHaveBeenCalledTimes(1)
    const eased = easeInOut(0.16)
    const [x, y] = (ctx.arc as unknown as { mock: { calls: number[][] } }).mock.calls[0]
    expect(x).toBeCloseTo(100 * eased * 2 + 12)
    expect(y).toBeCloseTo(0 * 2 + -8)
    /* A frame past the lifetime expires the particle. */
    layer.tick(500)
    expect(layer.particleCount()).toBe(0)
    layer.stop()
  })

  it('stop empties the pool', () => {
    const layer = new GraphMotionLayer(stubCanvas(), () => stubCore())
    layer.spawn({ source: { x: 0, y: 0 }, target: { x: 10, y: 0 }, color: '#69d388' })
    expect(layer.particleCount()).toBe(1)
    layer.stop()
    expect(layer.particleCount()).toBe(0)
  })

  it('pauses ambient breathing outside the activity window', () => {
    const layer = new GraphMotionLayer(stubCanvas(), () => stubCore(3))
    layer.ambientSpawn(AMBIENT_INTERVAL)
    expect(layer.particleCount()).toBe(1)
    /* Past the window the loop is heading for its idle halt: no feed. */
    layer.ambientSpawn(AMBIENT_ACTIVE_MS + AMBIENT_INTERVAL)
    expect(layer.particleCount()).toBe(1)
    layer.stop()
  })

  it('halts the loop once the pool drains past the idle window and revives on activity', () => {
    vi.stubGlobal('window', {
      requestAnimationFrame: vi.fn(() => 1),
      cancelAnimationFrame: vi.fn(),
      devicePixelRatio: 1,
    })
    try {
      const ctx = stubContext()
      const layer = new GraphMotionLayer(interactiveCanvas(ctx), () => stubCore(0))
      layer.start()
      expect(layer.isRunning()).toBe(true)
      const base = performance.now()
      layer.spawn({ source: { x: 0, y: 0 }, target: { x: 100, y: 0 }, color: '#69d388', duration: 100 })
      layer.tick(base + 1000)
      expect(layer.isRunning()).toBe(true)
      expect(ctx.clearRect).toHaveBeenCalled()
      /* The particle expires and the idle window passes: the loop halts. */
      layer.tick(base + IDLE_STOP_MS + 2000)
      expect(layer.particleCount()).toBe(0)
      expect(layer.isRunning()).toBe(false)
      /* Pointer activity revives it for the next viewer. */
      layer.noteActivity()
      expect(layer.isRunning()).toBe(true)
      layer.stop()
    } finally {
      vi.unstubAllGlobals()
    }
  })
})