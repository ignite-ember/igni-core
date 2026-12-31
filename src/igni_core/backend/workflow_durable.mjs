// workflow_durable.mjs
// ─────────────────────────────────────────────────────────────────
// What makes a durable run repeatable: names for its steps, the order
// their outcomes reach the script, and its own clock and chance.
//
// igni continues a run by running its script again from the top. Every
// step the run finished answers at once with what was saved, so the
// script takes the path it took, as long as nothing else it can observe
// differs. Three things could:
//
// - The order outcomes arrive in decides a Promise.race() and which lane
//   goes on first. Outcomes, saved and new alike, wait in one queue and
//   reach the script one at a time, the earliest saved first, each once
//   the script has done all it can with those before it.
// - The time. Date is the moment the last outcome was saved, not now.
// - Chance. Math.random() is seeded by the run and the lane.

import { AsyncLocalStorage } from "node:async_hooks"
import { createHash } from "node:crypto"
import { runInContext } from "node:vm"

const MAX_KEY_CHARS = 200

const sha256 = (text) => createHash("sha256").update(text).digest("hex")

/** `value` as JSON whose object keys are sorted, so equal inputs read alike. */
function canonical(value) {
  const sorted = (v) => {
    if (Array.isArray(v)) return v.map(sorted)
    if (v === null || typeof v !== "object") return v
    return Object.fromEntries(Object.keys(v).sort().map((k) => [k, sorted(v[k])]))
  }
  const json = JSON.stringify(value)
  return json === undefined ? "null" : JSON.stringify(sorted(JSON.parse(json)))
}

/** One line of the script's execution: the script itself, or one lane of a parallel(). */
class Lane {
  constructor(name, seed) {
    this.name = name
    this.position = 0
    this.timers = 0
    this.lines = 0
    // Steps named by their position that are still open.
    this.open = 0
    this.chance = Number.parseInt(sha256(`${seed}:${name}`).slice(0, 8), 16)
  }

  /** mulberry32: small, and the same everywhere. */
  random() {
    this.chance = (this.chance + 0x6d2b79f5) | 0
    let t = Math.imul(this.chance ^ (this.chance >>> 15), 1 | this.chance)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

export class DurableRun {
  /**
   * `replay` is what igni sent of the run: its start and its saved steps.
   * `deliver(id, outcome)` hands one outcome to the call waiting for it;
   * `halt(detail)` tells igni the run cannot go on.
   */
  constructor({ runId, replay, deliver, halt }) {
    this.clock = replay.started_at
    this.saved = new Map(replay.steps.map((step) => [step.name, step]))
    this.halted = false
    this._seed = runId
    this._deliver = deliver
    this._halt = halt
    this._used = new Set()
    this._ready = new Map()
    this._scheduled = false
    this._failures = new WeakMap()
    this._lastFailure = ""
    this._root = new Lane("root", runId)
    this._lanes = new AsyncLocalStorage()
  }

  get lane() {
    return this._lanes.getStore() ?? this._root
  }

  inLane(name, work) {
    return this._lanes.run(new Lane(name, this._seed), work)
  }

  /** `work` in the lane that is current now, whenever it is called. */
  keepingLane(work) {
    const lane = this.lane
    return (...args) => this._lanes.run(lane, () => work(...args))
  }

  // ── Names ──────────────────────────────────────────────────────

  /**
   * The name of a call made here: its `key`, or its place in its lane.
   * `release` is to be called once the call has settled.
   */
  claim(what, key) {
    if (key !== undefined && key !== null) {
      if (typeof key !== "string" || key === "" || key.length > MAX_KEY_CHARS) {
        throw new TypeError(`${what}: key must be text of 1 to ${MAX_KEY_CHARS} characters`)
      }
      return { name: key, release: () => {} }
    }
    const lane = this.lane
    if (lane.open > 0) {
      throw new Error(
        `${what} was called while another call without a key is still open. In a durable ` +
          "workflow give each a key, or run them with parallel()",
      )
    }
    lane.open += 1
    let held = true
    return {
      name: `${lane.name}/${lane.position++}`,
      release: () => {
        if (held) lane.open -= 1
        held = false
      },
    }
  }

  timerName() {
    const lane = this.lane
    return `${lane.name}/timer${lane.timers++}`
  }

  /** The name a retry of the call `name` is saved under. */
  static retryName(name, retry) {
    return retry === 0 ? name : `${name}~${retry}`
  }

  take(name) {
    if (this._used.has(name)) {
      throw new Error(`this durable workflow already has a step named '${name}': keys are unique in a run`)
    }
    this._used.add(name)
  }

  // ── Steps ──────────────────────────────────────────────────────

  /**
   * Step `name`, with its saved outcome queued when it has one. `null` when
   * the run was halted because the step is not the one that was saved.
   */
  step(name, kind, input, { label = "", onInterrupted = "ask" } = {}) {
    if (onInterrupted !== "ask" && onInterrupted !== "rerun") {
      throw new TypeError("onInterrupted is 'ask' or 'rerun'")
    }
    this.take(name)
    if (this.halted) return null
    const fingerprint = sha256(canonical([kind, input]))
    const saved = this.saved.get(name)
    if (saved && saved.fingerprint !== fingerprint) {
      this.halted = true
      this._halt({
        step: name,
        reason:
          `step '${name}' asks for something else than it did when the run first reached it, ` +
          "so what was saved cannot be used",
      })
      return null
    }
    const done = saved?.outcome ?? null
    // A wait still open is the same try: nothing was being done.
    const attempt = saved ? saved.attempt + (done || saved.waiting ? 0 : 1) : 1
    const id = attempt === 1 ? name : `${name}#${attempt}`
    if (done) this.arrived({ ...done, id })
    return {
      id,
      name,
      done: done !== null,
      duration: done ? done.at - saved.started_at : null,
      // What igni saves before the work begins.
      record: { name, kind, fingerprint, label, on_interrupted: onInterrupted },
    }
  }

  /** An outcome, saved or new, joins the queue. */
  arrived(outcome) {
    this._ready.set(outcome.id, outcome)
    this._schedule()
  }

  /** Whether an outcome is on its way to the script. */
  get hasOutcomes() {
    return this._ready.size > 0
  }

  /** The call `id` no longer waits: its outcome, if there is one, reaches nobody. */
  forget(id) {
    this._ready.delete(id)
  }

  _schedule() {
    if (this._scheduled || this.halted || this._ready.size === 0) return
    this._scheduled = true
    // An immediate runs after every promise reaction there is, so the script
    // has asked for all it can before the next outcome is picked.
    setImmediate(() => {
      this._scheduled = false
      if (this.halted || this._ready.size === 0) return
      let next = null
      for (const outcome of this._ready.values()) {
        if (next === null || outcome.order < next.order) next = outcome
      }
      this._ready.delete(next.id)
      this.clock = next.at
      this._deliver(next)
      this._schedule()
    })
  }

  // ── Failures ───────────────────────────────────────────────────

  /** `err` is how step `name` failed. */
  failed(name, err) {
    this._failures.set(err, name)
    this._lastFailure = name
  }

  /** The step behind the error that ended the script, "" when no step failed. */
  failureBehind(err) {
    for (let e = err, depth = 0; e !== null && typeof e === "object" && depth < 10; e = e.cause, depth++) {
      const name = this._failures.get(e)
      if (name !== undefined) return name
    }
    return this._lastFailure
  }

  // ── Events ─────────────────────────────────────────────────────

  /** The key of a log line: the same line of a replay has the same one. */
  lineKey(text) {
    const lane = this.lane
    return `log:${lane.name}/${lane.lines++}:${sha256(text).slice(0, 12)}`
  }

  // ── Time and chance ────────────────────────────────────────────

  /** Give the script's context the run's clock and chance in place of the machine's. */
  govern(context) {
    const install = runInContext(
      `((now, random) => {
        const Real = Date
        const Durable = new Proxy(Real, {
          construct: (target, args, newTarget) =>
            Reflect.construct(target, args.length === 0 ? [now()] : args, newTarget === Durable ? target : newTarget),
          apply: () => new Real(now()).toString(),
          get: (target, key, receiver) => (key === "now" ? now : Reflect.get(target, key, receiver)),
        })
        Real.prototype.constructor = Durable
        globalThis.Date = Durable
        Math.random = random
        if (typeof Temporal === "object") {
          Object.defineProperty(Temporal, "Now", {
            get() { throw new Error("Temporal.Now is not available in a durable workflow: use Date") },
          })
        }
      })`,
      context,
    )
    install(
      () => this.clock,
      () => this.lane.random(),
    )
  }
}
