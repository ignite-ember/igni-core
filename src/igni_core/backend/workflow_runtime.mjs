// workflow_runtime.mjs
// ─────────────────────────────────────────────────────────────────
// Node bridge for executing .igni/workflows/*.mjs scripts.
//
// Provides the `phase / agent / tool / parallel / pipeline / log` globals
// (and, in a durable run, `ask / waitFor`) the script body calls (CC's Workflow() semantics), emits
// structured events on stdout, and bridges agent() calls back to
// the BE via JSON-RPC over stdin.
//
// CLI:
//   node workflow_runtime.mjs <workflow_path> \
//     --workflow-run-id <id> --session-id <sid> --args '<json>'
//
//   node workflow_runtime.mjs <workflow_path> --discovery
//
// ``--durable`` runs a workflow whose meta says ``durable: true``: the
// script and what an earlier process saved of the run come as the first
// stdin line, and workflow_durable.mjs makes the run repeatable.
//
// Stdout envelope (one JSON per line):
//   {"ts":<ms>,"run_id":"<wid>","seq":<n>,"type":"<event>","payload":{...}}
//
// Stdin envelope (BE → Node, agent call responses):
//   {"type":"agent_response","id":"<uuid>","ok":<bool>,"result":<any>,"error":<str>}
//   {"type":"cancel"}
//   {"type":"replay","script":<str>,"args":{...},"started_at":<ms>,"steps":[...]}  (--durable)
//
// Agent call requests are emitted on stdout as events of type
// "agent_request"; the BE resolves them and writes the response
// back via stdin.

import { createContext, runInContext, Script } from "node:vm"
import { readFileSync } from "node:fs"
import { argv, cwd, exit, stdout, stdin } from "node:process"

import { DurableRun } from "./workflow_durable.mjs"

// How long the runtime waits before it forces the process down, when
// something the script left behind keeps the event loop alive (a
// stray ``setInterval``, say). The events are already written by then.
const FORCE_EXIT_MS = 3000

// How many characters of a call's prompt the ``agent_started`` event
// carries for the window.
const PROMPT_PREVIEW_CHARS = 240

// How many characters of its answer the ``agent_completed`` event
// carries. Separate from the prompt's, so one can grow without the
// other.
const RESULT_PREVIEW_CHARS = 240

// ── CLI parsing ────────────────────────────────────────────────────

function parseArgs(raw) {
  const args = { _: [] }
  let i = 0
  while (i < raw.length) {
    const a = raw[i]
    if (a.startsWith("--")) {
      const key = a.slice(2)
      const next = raw[i + 1]
      if (next === undefined || next.startsWith("--")) {
        args[key] = true
        i += 1
      } else {
        args[key] = next
        i += 2
      }
    } else {
      args._.push(a)
      i += 1
    }
  }
  return args
}

const cli = parseArgs(argv.slice(2))
const workflowPath = cli._[0]
if (!workflowPath) {
  process.stderr.write("workflow_runtime: missing <workflow_path> argument\n")
  exit(2)
}

const runId = cli["workflow-run-id"] || "wf_local"
const sessionId = cli["session-id"] || ""
let workflowArgs = {}
if (cli.args) {
  try {
    workflowArgs = JSON.parse(cli.args)
  } catch (err) {
    process.stderr.write(`workflow_runtime: --args is not valid JSON: ${err.message}\n`)
    exit(2)
  }
  if (workflowArgs === null || typeof workflowArgs !== "object" || Array.isArray(workflowArgs)) {
    process.stderr.write("workflow_runtime: --args must be a JSON object\n")
    exit(2)
  }
}
const discovery = !!cli.discovery

// ── Event emission ──────────────────────────────────────────────────

let seq = 0
function emit(type, payload) {
  const event = {
    ts: Date.now(),
    run_id: runId,
    seq: seq++,
    type,
    payload,
  }
  stdout.write(JSON.stringify(event) + "\n")
}

/**
 * Emit an event a replay emits again. In a durable run it carries `key`,
 * by which igni knows one it already has.
 */
function emitOnce(type, key, payload) {
  emit(type, durable ? { ...payload, event_key: `${type}:${key}` } : payload)
}

// ── Discovery short-circuit ────────────────────────────────────────

if (discovery) {
  try {
    const raw = readFileSync(workflowPath, "utf8")
    // Strip ESM `export` keywords (vm.Script is CommonJS-shaped),
    // then run the whole file inside an async IIFE so the script
    // body can use top-level ``await``, ``phase(...)``, and a
    // trailing ``return <value>`` like the real CC workflow
    // contract.
    const code = raw
      .replace(
        /^\s*export\s+(const|let|var|function|async\s+function|class)\s+/gm,
        "$1 ",
      )
      // The workflow's contract is `export const meta = {...}`.
      // After stripping the `export`, also rebind to
      // ``module.exports.meta`` so the discovery path can read it
      // synchronously without awaiting the IIFE.
      .replace(
        /^\s*(const|let|var)\s+meta\s*=/m,
        "module.exports.meta =",
      )
    const wrapped = `(async () => { ${code}\n })()`
    const mod = { exports: {} }
    const ctx = createContext({ module: mod, exports: mod.exports })
    ctx.module.exports = ctx.exports
    // The IIFE returns a Promise but we don't need the value for
    // discovery — just need ``module.exports.meta`` to be set
    // synchronously by the script before any await. If the script
    // awaits before exporting, the meta is undefined; CC's
    // convention is that meta is set at the top of the file
    // (before any await), so the wait doesn't matter.
    runInContext(wrapped, ctx, { filename: workflowPath })
    const meta = ctx.module.exports?.meta || ctx.exports?.meta
    if (!meta) {
      process.stderr.write(`workflow_runtime: ${workflowPath} did not export 'meta'\n`)
      exit(3)
    }
    emit("workflow_meta", { meta, path: workflowPath })
    // The meta must reach the reader before the process goes down, and
    // the discovery ends here: the run path below is not taken.
    await flushStdout()
    exit(0)
  } catch (err) {
    process.stderr.write(`workflow_runtime: discovery failed: ${err.stack || err.message}\n`)
    exit(4)
  }
}

// ── Stdin reader (for agent responses + cancel) ────────────────────

const cancelRequested = { value: false }
// The run's names, order and clock when it is durable; null otherwise.
let durable = null
let replayArrived
const replay = new Promise((resolve) => {
  replayArrived = resolve
})
// The agent calls the script is still waiting for:
// id → { resolve, reject, label, started_at_ms }.
const pending = new Map()
let stdinBuf = ""

stdin.setEncoding("utf8")
stdin.on("data", (chunk) => {
  stdinBuf += chunk
  let nl
  while ((nl = stdinBuf.indexOf("\n")) >= 0) {
    const line = stdinBuf.slice(0, nl).trim()
    stdinBuf = stdinBuf.slice(nl + 1)
    if (!line) continue
    let msg
    try {
      msg = JSON.parse(line)
    } catch {
      continue
    }
    if (msg.type === "cancel") {
      cancelRequested.value = true
      for (const { reject } of [...pending.values()]) {
        reject(new Error("workflow cancelled"))
      }
      pending.clear()
      continue
    }
    if (msg.type === "replay") {
      replayArrived(msg)
      continue
    }
    if (msg.type === "agent_response" && pending.has(msg.id)) {
      if (durable) durable.arrived(msg)
      else settleCall(msg)
    }
  }
})

/** Hand the backend's reply to the call that waits for it. */
function settleCall(msg) {
  if (!pending.has(msg.id)) return
  const { resolve, reject } = pending.get(msg.id)
  pending.delete(msg.id)
  // Said anew once the script has gone on from this, whatever was said before.
  parkable = null
  noticeWaiting()
  if (msg.ok) {
    resolve(msg.result)
    return
  }
  const err = new Error(msg.error || "agent call failed")
  err.retryable = msg.retryable === true
  err.timedOut = msg.timed_out === true
  reject(err)
}

// What igni was last told of whether the run only waits; null when it must be told again.
let parkable = false
let noticing = false

/**
 * Tell igni whether every open call is a wait, once the script has done all
 * it can: such a run needs no process until something it waits for comes.
 */
function noticeWaiting() {
  if (!durable || noticing) return
  noticing = true
  setImmediate(() => {
    noticing = false
    const open = [...pending.values()]
    const now = !durable.halted && !durable.hasOutcomes && open.length > 0 && open.every((call) => call.waits)
    if (now === parkable) return
    parkable = now
    emit("parkable", { parkable })
  })
}

stdin.on("end", () => {
  for (const { reject } of [...pending.values()]) {
    reject(new Error("subprocess stdin closed"))
  }
  pending.clear()
})

// ── Ending the run ─────────────────────────────────────────────────

/**
 * End the run with `code`, letting the process exit on its own.
 *
 * ``process.exit()`` throws away whatever is still queued on a piped
 * stdout: the last events of a busy run were simply lost, and the run
 * card the window drew ended on whatever came before them. Setting the
 * exit code and letting the loop drain writes every event out first.
 *
 * The stdin reader is released (``pause`` + ``unref``): its ``data``
 * listener is a live handle, so the process would otherwise never
 * exit. A stray handle the script left behind would hang the run, so
 * an unref'd timer forces the process down if it is still alive after
 * a grace period.
 */
function shutdown(code) {
  process.exitCode = code
  stdin.pause()
  // A pipe is a socket and can be released; a terminal is not, and
  // there is nothing to release.
  if (typeof stdin.unref === "function") stdin.unref()
  const force = setTimeout(() => exit(code), FORCE_EXIT_MS)
  if (typeof force.unref === "function") force.unref()
}

/**
 * Settle every agent call the script is still waiting for.
 *
 * A run that ends while a call is open leaves the window showing that
 * call as running for ever: the call is never answered, so no
 * ``agent_completed`` ever arrives for it. Each open call is failed
 * here, so every call the window knows about reaches a terminal state.
 */
function settleOpenAgents(reason) {
  for (const timer of timers.values()) clearTimeout(timer)
  const open = [...pending.entries()]
  for (const [id, entry] of open) {
    pending.delete(id)
    entry.reject(new Error(reason))
  }
  return open.map(([id]) => id)
}

/**
 * Wait for what was written to reach the reader.
 *
 * A piped stdout is written asynchronously, so a process that goes
 * down straight after a write can lose it.
 */
function flushStdout() {
  return new Promise((resolve) => {
    stdout.write("", () => resolve())
  })
}

// ── Globals provided to the workflow script ────────────────────────

const phaseStack = []
let phaseCounter = 0
let parallelCounter = 0
let pipelineCounter = 0

function phase(title) {
  while (phaseStack.length > 0) {
    const prev = phaseStack.pop()
    const status = cancelRequested.value ? "cancelled" : "completed"
    emitOnce("phase_completed", `${prev.phase_id}:${prev.title}:${status}`, {
      phase_id: prev.phase_id,
      title: prev.title,
      status,
      duration_ms: Date.now() - prev.started_at_ms,
    })
  }
  // Monotonic counter so each phase has a unique id across the
  // whole run (the per-call Date.now() approach was racy at ms
  // granularity and produced colliding ids for phases that
  // started in the same millisecond).
  phaseCounter++
  const phase_id = durable ? `phase_${phaseCounter}` : `phase_${phaseCounter}_${Date.now().toString(36)}`
  phaseStack.push({ phase_id, title, started_at_ms: Date.now() })
  emitOnce("phase_started", `${phase_id}:${title}`, { phase_id, title })
}

function flushPhases(finalStatus) {
  while (phaseStack.length > 0) {
    const p = phaseStack.pop()
    emit("phase_completed", {
      phase_id: p.phase_id,
      title: p.title,
      status: finalStatus,
      duration_ms: Date.now() - p.started_at_ms,
    })
  }
}

/**
 * The ``result`` fields of a completed call's ``agent_completed`` event.
 *
 * A string result is shown as it is, anything else as its JSON. The
 * text is cut at ``RESULT_PREVIEW_CHARS``; ``result_length`` is the whole
 * text's length and ``result_truncated`` says whether it was cut.
 */
function resultPreview(result) {
  let text = ""
  if (typeof result === "string") {
    text = result
  } else if (result !== undefined && result !== null) {
    try {
      text = JSON.stringify(result) ?? ""
    } catch {
      text = String(result)
    }
  }
  return {
    result: text.slice(0, RESULT_PREVIEW_CHARS),
    result_length: text.length,
    result_truncated: text.length > RESULT_PREVIEW_CHARS,
  }
}

/**
 * One ``agent()`` call, tried again up to ``retries`` times when it failed
 * or timed out. A call that was refused (an approval declined, the run
 * gate shut, a bad request) or cancelled is not tried again.
 */
function agent(prompt, opts = {}) {
  const retries = Number.isInteger(opts.retries) && opts.retries > 0 ? Math.min(opts.retries, 5) : 0
  const call = durable ? durable.claim("agent()", opts.key) : null
  const attemptOnce = (attempt) =>
    agentOnce(
      prompt,
      attempt === 0 ? opts : { ...opts, label: `${opts.label || "agent"} (retry ${attempt})` },
      call && DurableRun.retryName(call.name, attempt),
    )
  const tryFrom = (attempt) =>
    attemptOnce(attempt).catch((err) => {
      if (attempt >= retries || !err.retryable || cancelRequested.value) throw err
      return tryFrom(attempt + 1)
    })
  let promise
  try {
    promise = tryFrom(0)
  } catch (err) {
    call?.release()
    throw err
  }
  // Before the script hears of it: its next call may be in the same lane.
  if (call) promise.then(call.release, call.release)
  promise.catch(() => {})
  return promise
}

/** A promise nothing ever settles: what a call of a halted run waits on. */
const never = () => new Promise(() => {})

function agentOnce(prompt, opts = {}, stepName = null) {
  const {
    label = "agent",
    phase: agentPhase = null,
    schema = null,
    timeoutSeconds = 600,
    agent: agentName = null,
    context = null,
  } = opts
  const step = durable
    ? durable.step(stepName, "agent", { prompt, agent: agentName, schema, context }, { label, onInterrupted: opts.onInterrupted })
    : null
  if (durable && step === null) return never()
  const id = step ? step.id : `req_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`
  const started_at_ms = Date.now()
  const duration = () => step?.duration ?? Date.now() - started_at_ms
  const promise = new Promise((resolve, reject) => {
    emitOnce("agent_started", id, {
      id,
      label,
      phase: agentPhase,
      phase_id: phaseStack.length > 0 ? phaseStack[phaseStack.length - 1].phase_id : null,
      agent: agentName,
      prompt_preview: typeof prompt === "string" ? prompt.slice(0, PROMPT_PREVIEW_CHARS) : "",
      schema_keys: schema && typeof schema === "object" ? Object.keys(schema) : null,
    })
    // The backend keeps the call's time limit: only it knows when a
    // person is being asked, which does not count towards it.
    pending.set(id, {
      label,
      started_at_ms,
      resolve: (result) => {
        pending.delete(id)
        emitOnce("agent_completed", `${id}:completed`, {
          id,
          label,
          status: "completed",
          duration_ms: duration(),
          ...resultPreview(result),
        })
        resolve(result)
      },
      reject: (err) => {
        pending.delete(id)
        if (err.timedOut) err.message = `agent '${label}' timed out after ${timeoutSeconds}s`
        if (step) durable.failed(step.name, err)
        emitOnce("agent_completed", `${id}:failed`, {
          id,
          label,
          status: err.timedOut ? "timeout" : "failed",
          duration_ms: duration(),
          error: err.timedOut ? `agent timed out after ${timeoutSeconds}s` : err.message,
        })
        reject(err)
      },
    })
    if (step?.done) return
    noticeWaiting()
    emit("agent_request", {
      id,
      prompt,
      label,
      phase: agentPhase,
      timeout_seconds: timeoutSeconds,
      agent: agentName,
      schema,
      context,
      ...(step ? { step: step.record } : {}),
    })
  })
  // A call the script does not await must not take the runtime down
  // when it is settled: the rejection is still there for the script
  // that does await it, but the runtime has a handler of its own.
  promise.catch(() => {})
  return promise
}

/**
 * One tool, called directly, without a model turn: an MCP tool by the name
 * an agent sees it under (``mcp_<server>_<tool>``), or ``fetch_url``,
 * ``fetch_json`` or ``read_document``. It is decided as an agent's call
 * would be, by the run's approvals policy; a refused call rejects.
 */
function tool(name, args = {}, opts = {}) {
  const label = opts.label || name
  const call = durable ? durable.claim("tool()", opts.key) : null
  let step = null
  try {
    if (call) step = durable.step(call.name, "tool", { name, args }, { label, onInterrupted: opts.onInterrupted })
  } catch (err) {
    call.release()
    throw err
  }
  if (call && step === null) return never()
  const id = step ? step.id : `tool_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`
  const started_at_ms = Date.now()
  const promise = new Promise((resolve, reject) => {
    emitOnce("tool_started", id, {
      id,
      label,
      name,
      phase_id: phaseStack.length > 0 ? phaseStack[phaseStack.length - 1].phase_id : null,
    })
    const settle = (status, extra) =>
      emitOnce("tool_completed", `${id}:${status}`, {
        id,
        label,
        name,
        status,
        duration_ms: step?.duration ?? Date.now() - started_at_ms,
        ...extra,
      })
    pending.set(id, {
      label,
      started_at_ms,
      resolve: (result) => {
        pending.delete(id)
        settle("completed", resultPreview(result))
        resolve(result)
      },
      reject: (err) => {
        pending.delete(id)
        if (step) durable.failed(step.name, err)
        settle("failed", { error: err.message })
        reject(err)
      },
    })
    if (step?.done) return
    noticeWaiting()
    emit("tool_request", { id, name, args, label, ...(step ? { step: step.record } : {}) })
  })
  if (call) promise.then(call.release, call.release)
  promise.catch(() => {})
  return promise
}

function parallel(thunks, opts = {}) {
  const group = durable ? durable.claim("parallel()", opts.key) : null
  if (group) durable.take(group.name)
  const group_id = group ? `par_${group.name}` : `par_${++parallelCounter}_${Date.now().toString(36)}`
  const started_at_ms = Date.now()
  emitOnce("parallel_started", group_id, {
    group_id,
    phase_id: phaseStack.length > 0 ? phaseStack[phaseStack.length - 1].phase_id : null,
    lane_count: thunks.length,
  })
  // The lanes of this group and whether each has reported. A lane that
  // is still open when the group fails is reported here: the group
  // fails fast, so a lane that is still working is abandoned, and a
  // lane the window never hears from stays RUNNING for ever.
  const lanes = new Map()
  const settleLane = (lane_id, payload) => {
    const lane = lanes.get(lane_id)
    if (!lane || lane.settled) return
    lane.settled = true
    emitOnce("parallel_lane_completed", `${lane_id}:${payload.status}`, payload)
  }
  const settled = Promise.all(
    thunks.map((thunk, idx) => {
      const lane_id = `${group_id}_lane_${idx}`
      lanes.set(lane_id, { index: idx, settled: false })
      emitOnce("parallel_lane_started", lane_id, { group_id, lane_id, index: idx })
      return Promise.resolve()
        .then(() => (group ? durable.inLane(`${group.name}.lane${idx}`, thunk) : thunk()))
        .then(
          (result) => {
            settleLane(lane_id, {
              group_id,
              lane_id,
              index: idx,
              status: "completed",
            })
            return result
          },
          (err) => {
            settleLane(lane_id, {
              group_id,
              lane_id,
              index: idx,
              status: "failed",
              error: err.message,
            })
            throw err
          },
        )
    }),
  )
    .then((results) => {
      emitOnce("parallel_completed", `${group_id}:completed`, {
        group_id,
        status: "completed",
        duration_ms: Date.now() - started_at_ms,
      })
      return results
    })
    .catch((err) => {
      // The lanes that were still running are abandoned with the group.
      for (const [lane_id, lane] of lanes) {
        settleLane(lane_id, {
          group_id,
          lane_id,
          index: lane.index,
          status: "cancelled",
          error: `the parallel group failed: ${err.message}`,
        })
      }
      emitOnce("parallel_completed", `${group_id}:failed`, {
        group_id,
        status: "failed",
        duration_ms: Date.now() - started_at_ms,
        error: err.message,
      })
      throw err
    })
  if (group) settled.then(group.release, group.release)
  return settled
}

function pipeline(steps) {
  const group_id = durable ? `pipe_${++pipelineCounter}` : `pipe_${++pipelineCounter}_${Date.now().toString(36)}`
  const started_at_ms = Date.now()
  emitOnce("pipeline_started", group_id, {
    group_id,
    phase_id: phaseStack.length > 0 ? phaseStack[phaseStack.length - 1].phase_id : null,
    step_count: steps.length,
  })
  return steps
    .reduce(
      async (accP, step, idx) => {
        const acc = await accP
        const result = await step(acc)
        emitOnce("pipeline_step_completed", `${group_id}:${idx}`, { group_id, index: idx })
        return result
      },
      Promise.resolve(undefined),
    )
    .then(
      (result) => {
        emitOnce("pipeline_completed", `${group_id}:completed`, {
          group_id,
          status: "completed",
          duration_ms: Date.now() - started_at_ms,
        })
        return result
      },
      (err) => {
        emitOnce("pipeline_completed", `${group_id}:failed`, {
          group_id,
          status: "failed",
          duration_ms: Date.now() - started_at_ms,
          error: err.message,
        })
        throw err
      },
    )
}

function log(text) {
  const line = String(text)
  emit("log", {
    phase_id: phaseStack.length > 0 ? phaseStack[phaseStack.length - 1].phase_id : null,
    text: line,
    ...(durable ? { event_key: durable.lineKey(line) } : {}),
  })
}

// ── Timers of a durable run ────────────────────────────────────────

// The machine's timers behind the script's, by call id.
const timers = new Map()

/**
 * ``setTimeout`` in a durable run: its firing is a step, so a replay fires
 * it at the same place among the other outcomes, without the wait.
 */
function durableTimeout(work, ms = 0, ...args) {
  const step = durable.step(durable.timerName(), "timer", { ms: Number(ms) || 0 }, { onInterrupted: "rerun" })
  if (step === null) return null
  const { id } = step
  const fire = durable.keepingLane(() => work(...args))
  pending.set(id, { label: "timer", started_at_ms: Date.now(), resolve: fire, reject: () => {} })
  noticeWaiting()
  if (!step.done) {
    timers.set(
      id,
      setTimeout(() => {
        timers.delete(id)
        emit("timer_request", { id, step: step.record })
      }, ms),
    )
  }
  return id
}

function clearDurableTimeout(id) {
  clearTimeout(timers.get(id))
  timers.delete(id)
  pending.delete(id)
  durable.forget(id)
  noticeWaiting()
}

function noInterval() {
  throw new Error("setInterval is not available in a durable workflow: use setTimeout")
}

// ── Waiting for a person or a time ─────────────────────────────────

const DEFAULT_ASK_SECONDS = 24 * 60 * 60
const MAX_WAIT_SECONDS = 10 * 365 * 24 * 60 * 60
const LAST_TIME = Date.UTC(9999, 0)
const MAX_TITLE_CHARS = 500
const MAX_BODY_CHARS = 256 * 1024
const MAX_OPTIONS = 6
const MAX_OPTION_CHARS = 100

/** `options` as an object with no key but `known`; one of `later` is not there yet. */
function checkedOptions(what, options, known, later) {
  if (options === null || typeof options !== "object") throw new TypeError(`${what} takes an object`)
  for (const name of Object.keys(options)) {
    if (later.includes(name)) throw new Error(`${what}: '${name}' is not available in this version of igni`)
    if (!known.includes(name)) throw new TypeError(`${what}: there is no option '${name}'`)
  }
  return options
}

function checkedText(what, name, value, max, { empty = false } = {}) {
  if (typeof value !== "string" || (!empty && value.trim() === "")) {
    throw new TypeError(`${what}: ${name} must be text`)
  }
  if (value.length > max) throw new RangeError(`${what}: ${name} is longer than ${max} characters`)
  return value
}

function checkedSeconds(what, value) {
  if (typeof value !== "number" || !(value > 0) || value > MAX_WAIT_SECONDS) {
    throw new RangeError(`${what}: timeoutSeconds must be more than 0 and at most ${MAX_WAIT_SECONDS}`)
  }
  return value
}

/** The author decides what silence means: there is no default. */
function checkedExpiry(what, value) {
  if (value !== "return" && value !== "fail") {
    throw new TypeError(`${what}: onExpire must be 'return' or 'fail': say what happens when nothing comes in time`)
  }
  return value
}

/** An instant in Unix milliseconds, from a Date or an ISO time that names its offset. */
function checkedTime(what, value) {
  const text = typeof value?.toISOString === "function" ? value.toISOString() : value
  const at = typeof text === "string" && /T.*(Z|[+-]\d\d:?\d\d)$/i.test(text) ? Date.parse(text) : NaN
  if (!(at < LAST_TIME)) {
    throw new TypeError(`${what}: until must be an ISO time with an offset, such as 2027-01-31T09:00:00+01:00`)
  }
  return at
}

/** Wait, as step `key`, for what `request` says: igni keeps it, also while no process runs. */
function waitStep(what, key, request) {
  if (key === undefined || key === null) throw new TypeError(`${what}: key is required`)
  const { name } = durable.claim(what, key)
  const step = durable.step(name, request.kind, request, { label: request.title || name, onInterrupted: "rerun" })
  if (step === null) return never()
  const { id } = step
  const promise = new Promise((resolve, reject) => {
    const settled = (payload) =>
      emitOnce("workflow_wait_resolved", id, { id, key: name, kind: request.kind, ...payload })
    pending.set(id, {
      label: name,
      waits: true,
      started_at_ms: Date.now(),
      resolve: (result) => {
        pending.delete(id)
        settled({ ...result, ...(result.comment ? { comment: result.comment.slice(0, RESULT_PREVIEW_CHARS) } : {}) })
        resolve(result)
      },
      reject: (err) => {
        pending.delete(id)
        durable.failed(name, err)
        settled({ status: err.timedOut ? "expired" : "cancelled" })
        reject(err)
      },
    })
    noticeWaiting()
    if (!step.done) emit("wait_request", { id, step: step.record, request })
  })
  promise.catch(() => {})
  return promise
}

/** Put a question to a person and wait for the answer, for days if need be. */
function ask(options = {}) {
  if (!durable) throw new Error("ask() needs meta.durable: true")
  const {
    key,
    title,
    body = "",
    options: answers = ["approve", "reject"],
    timeoutSeconds = DEFAULT_ASK_SECONDS,
    onExpire,
  } = checkedOptions(
    "ask()",
    options,
    ["key", "title", "body", "options", "timeoutSeconds", "onExpire"],
    ["to", "about", "remindAfterSeconds"],
  )
  if (!Array.isArray(answers) || answers.length < 1 || answers.length > MAX_OPTIONS) {
    throw new TypeError(`ask(): options must be 1 to ${MAX_OPTIONS} answers`)
  }
  for (const answer of answers) checkedText("ask()", "each of options", answer, MAX_OPTION_CHARS)
  if (new Set(answers).size !== answers.length) throw new TypeError("ask(): options must differ")
  return waitStep("ask()", key, {
    kind: "ask",
    title: checkedText("ask()", "title", title, MAX_TITLE_CHARS),
    body: checkedText("ask()", "body", body, MAX_BODY_CHARS, { empty: true }),
    options: [...answers],
    timeout_seconds: checkedSeconds("ask()", timeoutSeconds),
    on_expire: checkedExpiry("ask()", onExpire),
  })
}

/** Wait until the first of `any` is true; `until` alone is short for one condition. */
function waitFor(options = {}) {
  if (!durable) throw new Error("waitFor() needs meta.durable: true")
  const { key, any, until, timeoutSeconds, onExpire } = checkedOptions(
    "waitFor()",
    options,
    ["key", "any", "until", "timeoutSeconds", "onExpire"],
    ["document", "state", "event", "match"],
  )
  if ((any === undefined) === (until === undefined)) throw new TypeError("waitFor() takes either any or until")
  const conditions = any === undefined ? [{ until }] : any
  if (!Array.isArray(conditions) || conditions.length === 0) {
    throw new TypeError("waitFor(): any must be a list of conditions")
  }
  const times = conditions.map((condition) =>
    checkedTime(
      "waitFor()",
      checkedOptions("waitFor()", condition, ["until"], ["document", "state", "event", "match"]).until,
    ),
  )
  const first = Math.min(...times)
  return waitStep("waitFor()", key, {
    kind: "wait",
    until: first,
    until_index: times.indexOf(first),
    ...(timeoutSeconds === undefined && onExpire === undefined
      ? {}
      : {
          timeout_seconds: checkedSeconds("waitFor()", timeoutSeconds),
          on_expire: checkedExpiry("waitFor()", onExpire),
        }),
  })
}

// ── Load + execute the workflow file ───────────────────────────────

let scriptCode
if (cli.durable) {
  // The script as it was when the run started, not the file as it is now.
  const saved = await replay
  scriptCode = saved.script
  workflowArgs = saved.args
  durable = new DurableRun({
    runId,
    replay: saved,
    deliver: settleCall,
    halt: (detail) => emit("workflow_halted", detail),
  })
} else {
  scriptCode = readFileSync(workflowPath, "utf8")
}
// Strip ESM `export` keywords so vm.Script can run the file in a
// plain context. The workflow's contract is `export const meta = …`
// (used by the discovery path) and the body is plain JS — neither
// uses ESM features that this strip would break.
scriptCode = scriptCode.replace(/^\s*export\s+(const|let|var|function|async\s+function|class)\s+/gm, "$1 ")
const started_at_ms = Date.now()
emitOnce("workflow_started", runId, {
  name: cli.name || null,
  session_id: sessionId,
  args: workflowArgs,
  cwd: cwd(),
  retry_of: cli["retry-of"] || null,
  // The names of the only secrets the run's shell commands get (never a value), when it declared any.
  ...(cli.secrets ? { secrets: JSON.parse(cli.secrets) } : {}),
  ...(durable ? { durable: true } : {}),
})

const ctx = createContext({
  args: workflowArgs,
  phase,
  agent,
  tool,
  ask,
  waitFor,
  parallel,
  pipeline,
  log,
  console: {
    log: (...parts) =>
      log(
        parts.map((p) => (typeof p === "string" ? p : JSON.stringify(p))).join(" "),
      ),
  },
  // Useful standard-library bindings a workflow might want. The
  // sandbox intentionally excludes Node-only APIs (fs, process,
  // etc.) — those are bridged through the BE, not the runtime.
  setTimeout: durable ? durableTimeout : setTimeout,
  clearTimeout: durable ? clearDurableTimeout : clearTimeout,
  setInterval: durable ? noInterval : setInterval,
  clearInterval,
  URL,
  URLSearchParams,
  TextEncoder,
  TextDecoder,
})
if (durable) durable.govern(ctx)

// Always wrap the script in an async IIFE — workflow files use
// top-level `return` (CC convention for the result value) and
// top-level `await`. vm.Script doesn't support either, but a
// thin async arrow-function body does.
const wrapper = `(async () => { ${scriptCode}\n })()`

runInContext(wrapper, ctx, { filename: workflowPath })
  .then(async (result) => {
    if (cancelRequested.value) {
      settleOpenAgents("the workflow was cancelled")
      flushPhases("cancelled")
      emit("workflow_completed", {
        status: "cancelled",
        duration_ms: Date.now() - started_at_ms,
      })
      shutdown(0)
      return
    }
    // A call the script left open is settled before the run ends, so
    // the window does not keep it at RUNNING under a finished card.
    settleOpenAgents("the workflow ended before this agent call finished")
    flushPhases("completed")
    emit("workflow_completed", {
      status: "completed",
      duration_ms: Date.now() - started_at_ms,
      result: result === undefined ? null : result,
    })
    shutdown(0)
  })
  .catch((err) => {
    if (cancelRequested.value) {
      // The cancel itself rejected the script's pending agent() call;
      // that is how a cancelled run ends, not a failure of the script.
      settleOpenAgents("the workflow was cancelled")
      flushPhases("cancelled")
      emit("workflow_completed", {
        status: "cancelled",
        duration_ms: Date.now() - started_at_ms,
      })
      shutdown(0)
      return
    }
    // Read first: settling the open calls below fails them too.
    const failedStep = durable ? durable.failureBehind(err) : ""
    // The lanes the failed group abandoned are settled too: a call
    // nobody answers is a call the window shows as running for ever.
    settleOpenAgents("the workflow ended before this agent call finished")
    flushPhases("failed")
    emit("workflow_failed", {
      ...(durable ? { step: failedStep } : {}),
      error: err.message,
      stack: err.stack,
      duration_ms: Date.now() - started_at_ms,
    })
    shutdown(1)
  })
