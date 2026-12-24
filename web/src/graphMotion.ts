import type { Core } from 'cytoscape'

/* Ambient motion for the memory chart: glowing particles travel along links
   so the web reads as alive and "links being used" between live events.
   A single canvas overlay above the cytoscape surface — one requestAnimationFrame
   loop, capped particle pool, no cytoscape style churn. */

export type Particle = {
  sx: number
  sy: number
  tx: number
  ty: number
  color: string
  alpha: number
  width: number
  duration: number
  t: number
}

export type ParticleSpawn = {
  source: { x: number; y: number }
  target: { x: number; y: number }
  color: string
  alpha?: number
  width?: number
  duration?: number
}

export const MAX_PARTICLES = 64
export const AMBIENT_INTERVAL = 150
export const AMBIENT_ALPHA = 0.55
export const AMBIENT_WIDTH = 2
export const AMBIENT_DURATION_MIN = 900
export const AMBIENT_DURATION_JITTER = 700
export const TRAIL_FRACTION = 0.14
/* Ambient breathing only reads as "alive" while something is happening: it
   runs inside this window after the last interaction or traversal event, and
   once the pool drains past IDLE_STOP_MS the rAF loop halts entirely so an
   unattended tab costs no compositing. Real events and pointer activity
   restart it. */
export const AMBIENT_ACTIVE_MS = 20_000
export const IDLE_STOP_MS = 30_000

/* Smoothstep: particles accelerate out of and decelerate into a node, which
   reads as intent rather than a constant-velocity slide. */
export const easeInOut = (t: number) => t * t * (3 - 2 * t)

export class GraphMotionLayer {
  private particles: Particle[] = []
  private raf = 0
  private lastSpawn = 0
  private last = 0
  private running = false
  private reducedMotion = false
  /* Timestamp of the last interaction or traversal spawn: gates ambient
     breathing and the idle halt. canvasClean records whether the overlay is
     already blank so idle frames cost nothing. */
  private lastActivity = 0
  private canvasClean = false
  private detachActivity: (() => void) | null = null

  constructor(private readonly canvas: HTMLCanvasElement, private readonly getCy: () => Core | null) {}

  setReducedMotion(reducedMotion: boolean) {
    this.reducedMotion = reducedMotion
  }

  isRunning() {
    return this.running
  }

  start() {
    if (this.running || typeof window === 'undefined') return
    this.running = true
    this.last = 0
    this.lastActivity = performance.now()
    this.canvasClean = false
    this.attachActivity()
    const loop = (now: number) => {
      if (!this.running) return
      this.tick(now)
      /* tick may have idle-halted the loop: do not schedule another frame. */
      if (this.running) this.raf = window.requestAnimationFrame(loop)
    }
    this.raf = window.requestAnimationFrame(loop)
  }

  stop() {
    this.running = false
    if (typeof window !== 'undefined') window.cancelAnimationFrame(this.raf)
    this.particles = []
    this.canvasClean = false
    this.detachActivityListeners()
  }

  /** Pointer or wheel activity means someone is watching: keep the web alive. */
  noteActivity() {
    this.lastActivity = performance.now()
    this.start()
  }

  private attachActivity() {
    if (this.detachActivity || typeof window === 'undefined') return
    /* Stub canvases (tests) and exotic hosts may not accept listeners. */
    if (typeof this.canvas.addEventListener !== 'function') return
    const handler = () => this.noteActivity()
    const events = ['pointerdown', 'pointermove', 'wheel'] as const
    for (const name of events) this.canvas.addEventListener(name, handler)
    this.detachActivity = () => {
      for (const name of events) this.canvas.removeEventListener(name, handler)
    }
  }

  private detachActivityListeners() {
    this.detachActivity?.()
    this.detachActivity = null
  }

  particleCount() {
    return this.particles.length
  }

  spawn(p: ParticleSpawn) {
    /* A traversal burst is a real event: it counts as activity and revives a
       halted loop so the viewer sees exactly which link the activity rode. */
    this.lastActivity = performance.now()
    this.start()
    this.add(p)
  }

  /** Add to the pool without touching the activity clock. The ambient feed
      rides this: decorative breathing must never refresh the idle window, or
      the loop can never halt and an unattended tab keeps compositing. */
  private add(p: ParticleSpawn) {
    if (this.particles.length >= MAX_PARTICLES) return
    this.particles.push({
      sx: p.source.x,
      sy: p.source.y,
      tx: p.target.x,
      ty: p.target.y,
      color: p.color,
      alpha: p.alpha ?? 0.35,
      width: p.width ?? 1.6,
      duration: p.duration ?? 1400,
      t: 0,
    })
  }

  /** Pick one random link per interval so the web keeps breathing between events. */
  ambientSpawn(now: number) {
    if (this.reducedMotion || now - this.lastSpawn < AMBIENT_INTERVAL) return
    /* Breathing is for viewers: outside the activity window the loop is
       heading for its idle halt anyway, so stop feeding it particles. */
    if (now - this.lastActivity > AMBIENT_ACTIVE_MS) return
    this.lastSpawn = now
    const cy = this.getCy()
    if (!cy) return
    const edges = cy.edges()
    if (!edges.length) return
    const edge = edges[Math.floor(Math.random() * edges.length)]
    const source = edge.source()
    const target = edge.target()
    this.add({
      source: source.position(),
      target: target.position(),
      color: String(source.data('color') ?? '#f4f1e8'),
      alpha: AMBIENT_ALPHA,
      width: AMBIENT_WIDTH,
      duration: AMBIENT_DURATION_MIN + Math.random() * AMBIENT_DURATION_JITTER,
    })
  }

  tick(now: number) {
    const dt = this.last === 0 ? 16 : Math.min(now - this.last, 100)
    this.last = now
    this.ambientSpawn(now)
    /* An empty pool has nothing to composite: blank the overlay at most once
       and halt the loop outright once the idle window has passed, so an
       unattended tab stops paying for frames entirely. */
    if (!this.particles.length) {
      if (now - this.lastActivity > IDLE_STOP_MS) {
        this.settle()
        this.running = false
        return
      }
      if (!this.canvasClean) this.settle()
      return
    }
    const ctx = this.canvas.getContext('2d')
    if (!ctx) return
    const dpr = Math.min(window.devicePixelRatio || 1, 2)
    const width = this.canvas.clientWidth || 0
    const height = this.canvas.clientHeight || 0
    if (this.canvas.width !== Math.round(width * dpr) || this.canvas.height !== Math.round(height * dpr)) {
      this.canvas.width = Math.round(width * dpr)
      this.canvas.height = Math.round(height * dpr)
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    ctx.clearRect(0, 0, width, height)
    this.canvasClean = false
    if (!width || !height) return
    const cy = this.getCy()
    const pan = cy?.pan() ?? { x: 0, y: 0 }
    const zoom = cy?.zoom() ?? 1
    ctx.globalCompositeOperation = 'lighter'
    this.particles = this.particles.filter(particle => {
      particle.t += dt / particle.duration
      if (particle.t >= 1) return false
      const eased = easeInOut(particle.t)
      const x = (particle.sx + (particle.tx - particle.sx) * eased) * zoom + pan.x
      const y = (particle.sy + (particle.ty - particle.sy) * eased) * zoom + pan.y
      /* Fade in and out so particles appear at the source node and dissolve
         at the target instead of blinking at the endpoints. */
      const fade = Math.sin(Math.min(particle.t, 1) * Math.PI)
      const radius = particle.width * 2.2
      /* A short trail behind a bright head: a lone dot is a speck at full-graph
         zoom, a streak reads as movement along the link. */
      const trail = Math.max(particle.t - TRAIL_FRACTION, 0)
      const easedTrail = easeInOut(trail)
      const tx = (particle.sx + (particle.tx - particle.sx) * easedTrail) * zoom + pan.x
      const ty = (particle.sy + (particle.ty - particle.sy) * easedTrail) * zoom + pan.y
      ctx.globalAlpha = particle.alpha * fade * 0.5
      ctx.strokeStyle = particle.color
      ctx.lineWidth = particle.width
      ctx.lineCap = 'round'
      ctx.beginPath()
      ctx.moveTo(tx, ty)
      ctx.lineTo(x, y)
      ctx.stroke()
      const gradient = ctx.createRadialGradient(x, y, 0, x, y, radius)
      gradient.addColorStop(0, particle.color)
      gradient.addColorStop(1, 'rgba(0,0,0,0)')
      ctx.globalAlpha = particle.alpha * fade
      ctx.fillStyle = gradient
      ctx.beginPath()
      ctx.arc(x, y, radius, 0, Math.PI * 2)
      ctx.fill()
      return true
    })
    ctx.globalAlpha = 1
    ctx.globalCompositeOperation = 'source-over'
    /* The pool can drain mid-frame: halt on the frame the last particle
       expires rather than deferring to a frame that composites nothing. */
    if (!this.particles.length && now - this.lastActivity > IDLE_STOP_MS) {
      this.settle()
      this.running = false
    }
  }

  /** Blank the overlay once so idle frames leave the compositor alone. */
  private settle() {
    const ctx = this.canvas.getContext('2d')
    if (!ctx) return
    const dpr = Math.min(window.devicePixelRatio || 1, 2)
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    ctx.clearRect(0, 0, this.canvas.clientWidth || 0, this.canvas.clientHeight || 0)
    this.canvasClean = true
  }
}