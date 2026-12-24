import type { Core } from 'cytoscape'

/* Motion for the memory chart: a traversal burst sends a bright particle down
   the exact link an event rode, so the viewer sees which connection was used.
   A single canvas overlay above the cytoscape surface — one requestAnimationFrame
   loop, capped particle pool, no cytoscape style churn. Motion is strictly
   event-driven: nothing animates on its own, and an idle tab halts the loop. */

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
export const TRAIL_FRACTION = 0.14
/* Bursts are short-lived, but the loop must not linger after them: once the
   pool drains past IDLE_STOP_MS the rAF loop halts entirely so an unattended
   tab costs no compositing. The next burst restarts it. */
export const IDLE_STOP_MS = 30_000

/* Smoothstep: particles accelerate out of and decelerate into a node, which
   reads as intent rather than a constant-velocity slide. */
export const easeInOut = (t: number) => t * t * (3 - 2 * t)

export class GraphMotionLayer {
  private particles: Particle[] = []
  private raf = 0
  private last = 0
  private running = false
  private reducedMotion = false
  /* Timestamp of the last traversal burst: gates the idle halt. canvasClean
     records whether the overlay is already blank so idle frames cost nothing. */
  private lastActivity = 0
  private canvasClean = false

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
  }

  particleCount() {
    return this.particles.length
  }

  spawn(p: ParticleSpawn) {
    /* Reduced motion silences the burst entirely: no particle, no clock
       stamp, no loop revival. */
    if (this.reducedMotion) return
    /* A traversal burst is a real event: it counts as activity and revives a
       halted loop so the viewer sees exactly which link the activity rode. */
    this.lastActivity = performance.now()
    this.start()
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

  tick(now: number) {
    const dt = this.last === 0 ? 16 : Math.min(now - this.last, 100)
    this.last = now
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