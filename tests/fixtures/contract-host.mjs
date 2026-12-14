/** Real command-hook processes and native callbacks for the integration contract. */
import assert from 'node:assert/strict'
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, readdirSync, existsSync, rmSync, symlinkSync, realpathSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { join } from 'node:path'
import { execFileSync } from 'node:child_process'
import { setTimeout as delay } from 'node:timers/promises'
import { daemonCheck, serialChecker } from '../../engine/check.js'
import { piHost, v1Host, v2Host, buildOutput, replaceFile } from './integration-model-host.mjs'
import { stopDaemons } from './daemons.mjs'
import { claudeHost } from './claude-host.mjs'

/** What `zanity check . --watch --json` prints for a run with one warning, and for a clean run. */
const ZANITY_WARNING = '{"findings":[{"path":"build.zig","line":1,"column":1,"severity":"warning","rule":"dead-symbol","message":"Nothing refers to this.","id":"0000000000000000000000000000000000000000000000000000000000000000"}],"totals":{"errors":0,"warnings":1,"files":1,"flagged":1,"skipped":0,"elapsed_ms":1}}\n'
const ZANITY_CLEAN = '{"findings":[],"totals":{"errors":0,"warnings":0,"files":1,"flagged":0,"skipped":0,"elapsed_ms":1}}\n'

const NAMES = { primary: 'zig', secondary: 'zanity' }

function shellPath(path) {
  assert(typeof path === 'string' && !path.includes('\0'), `invalid fixture path ${path}`)
  const quoted = "'" + path.replaceAll("'", "'\\''") + "'"
  assert(quoted.startsWith("'") && quoted.endsWith("'"), `fixture path ${path} lost shell quotes`)
  return quoted
}

/**
 * How long a request the contract says is ready may take to answer. A held check is released only by the test, so a
 * request wrongly waiting behind it never answers and any bound catches it; this one leaves room for a loaded machine
 * starting a dozen daemons at once, and a ready request still answers as soon as it can.
 */
const READY_MS = 10_000

async function bounded(promise, label) {
  assert(typeof label === 'string' && label !== '', `bounded was given label ${label}; name the request`)
  assert(typeof promise?.then === 'function', `${label} gave bounded ${typeof promise}, not the pending request`)
  let timer
  try {
    const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`${label} waited ${READY_MS}ms behind a held check`)), READY_MS) })
    return await Promise.race([promise, timeout])
  } finally { clearTimeout(timer) }
}

async function started(path) {
  for (let attempt = 0; attempt < 300; attempt++) {
    if (existsSync(path)) return
    await delay(10)
  }
  throw new Error(`check never acquired its session lock: no ${path}`)
}

function contractFiles(t, trace) {
  // The engine's checks go through the watcher daemon, whose Unix socket in the data directory needs a short path.
  const root = mkdtempSync(join('/tmp', 'overwatch-contract-'))
  let dispose = async () => {}
  const project = join(root, 'project'), bin = join(root, 'bin'), data = join(root, 'data')
  t.after(async () => { await dispose(); await stopDaemons(data); rmSync(root, { recursive: true, force: true }) })
  mkdirSync(project); mkdirSync(bin)
  execFileSync('git', ['init', '-q', project])
  writeFileSync(join(project, 'build.zig'), 'initial')
  const checkNames = trace.selected.map(name => NAMES[name])
  writeFileSync(join(project, '.overwatch.json'), JSON.stringify({ baseline: ['zig', 'full'], settle: 0.05, watchers: { git: { enabled: false }, zanity: { settle: 0.05 } }, gate: {
    inherited: trace.inherited, protected_actions: [{ tool: 'Publish', checks: checkNames }],
  } }))
  const python = execFileSync('python3', ['-c', 'import sys; print(sys.executable)'], { encoding: 'utf8' }).trim()
  symlinkSync(python, join(bin, 'python3'))
  const held = shellPath(join(root, 'hold')), released = shellPath(join(root, 'release')), began = shellPath(join(root, 'started'))
  writeFileSync(join(bin, 'zig'), `#!/bin/sh\nif [ -e ${held} ]; then touch ${began}; i=0; while [ ! -e ${released} ] && [ "$i" -lt 500 ]; do sleep 0.01; i=$((i+1)); done; fi\ncat ${shellPath(join(root, 'primary'))}\n`, { mode: 0o755 })
  writeFileSync(join(bin, 'zanity'), `#!/bin/sh\ncat ${shellPath(join(root, 'secondary'))}\n`, { mode: 0o755 })
  // Each contract's commands and daemon get its fakes and data directory by injection, never this process's, so contracts run side by side.
  const env = { ...process.env, PATH: `${bin}:/usr/bin:/bin`, PLUGIN_DATA: data }
  let version = 0
  assert(project !== data, `contract state ${data} must be outside project ${project}`)
  return {
    root, project, data, env, cleanup(fn) { dispose = fn },
    set(reports) {
      replaceFile(join(root, 'primary'), buildOutput(reports.primary))
      replaceFile(join(root, 'secondary'), reports.secondary.length ? ZANITY_WARNING : ZANITY_CLEAN)
      writeFileSync(join(project, 'build.zig'), `version ${++version}`)
    },
    hold() { rmSync(join(root, 'release'), { force: true }); rmSync(join(root, 'started'), { force: true }); writeFileSync(join(root, 'hold'), '') },
    release() { writeFileSync(join(root, 'release'), ''); rmSync(join(root, 'hold'), { force: true }) },
    waiting: () => started(join(root, 'started')),
    failures(id) {
      const file = createHash('sha256').update(`${id}\0${realpathSync(project)}`).digest('hex') + '.json'
      assert(file, `no contract session state under ${data}`)
      const reports = JSON.parse(readFileSync(join(data, file), 'utf8')).state.reports
      return Object.keys(NAMES).filter(key => reports.some(report => report.name === NAMES[key] && report.failed))
    },
  }
}

function codexHost(project, check, session) {
  const contexts = []
  let closed = false
  const event = async (kind, tool = '') => {
    const output = await check({ hook_event_name: kind, session_id: session.id, cwd: project, tool_name: tool, tool_input: {} })
    const text = output.hookSpecificOutput?.additionalContext
    if (!closed && text) contexts.push(text)
    return output
  }
  assert(typeof check === 'function', `Codex checker is ${typeof check}`)
  assert(contexts.length === 0, 'Codex context must start empty')
  return {
    start: () => event('SessionStart'), read: () => event('PostToolUse', 'Edit'), readOnPrompt: () => event('UserPromptSubmit'),
    inspect: () => event('PreToolUse', 'Read'), repair: () => event('PreToolUse', 'Edit'),
    publish: async () => (await event('PreToolUse', 'Publish')).hookSpecificOutput?.permissionDecision === 'deny',
    complete: async () => (await event('Stop')).decision === 'block',
    progress: () => event('PostToolUse', 'Read'), context: () => {}, close: () => { closed = true }, observation: () => ({ contexts: [...contexts], warnings: 0, corrections: 0 }),
  }
}

/** Native host setup is independent of the input program and its expected observations. */
async function nativeContractHost({ trace, files, check, outputs, session }) {
  if (trace.host === 'claude') return claudeHost(files.project, session, files.env)
  if (trace.host === 'codex') return codexHost(files.project, check, session)
  if (trace.host === 'pi') return piHost(files.project, check, session)
  if (trace.host === 'opencode1') return v1Host(files.project, check, outputs, session)
  return v2Host(files.project, check, outputs, session)
}

class ContractRunner {
  constructor({ trace, files, check, outputs, session, host }) {
    Object.assign(this, { trace, files, check, outputs, session, host })
    this.history = []
    this.ready = false
    this.response = 'none'
    this.stopped = false
  }

  /** Starts a check on the next snapshot: read after the session's edit, or noticed at a hook no edit precedes when another process made the change. */
  async begin(outside = false) {
    this.outside = outside
    this.files.hold()
    this.files.set(this.trace.reports)
    this.running = outside ? this.host.readOnPrompt() : this.host.read()
    await this.files.waiting()
  }

  /** Reads the latest snapshot again through the hook that saw its change: the session's edit, or another process's. */
  reread() {
    assert(typeof this.host.read === 'function', `the ${this.trace.host} driver has no read`)
    return this.outside ? this.host.readOnPrompt() : this.host.read()
  }

  request(event) {
    this.ready = false; this.response = 'none'
    const kind = event.slice('Request'.length).toLowerCase()
    this.pending = Promise.resolve().then(async () => {
      if (kind === 'inspect' || kind === 'repair') {
        const value = await this.host[kind]()
        return value?.block || value?.hookSpecificOutput?.permissionDecision === 'deny' ? 'deny' : 'allow'
      }
      if (kind === 'publish') return await this.host.publish() ? 'deny' : 'allow'
      const denied = await this.host.complete()
      return denied ? ({ claude: 'block', codex: 'block', pi: 'continue', opencode1: 'warn', opencode2: 'queue' }[this.trace.host]) : 'allow'
    }).then(value => { if (!this.stopped) { this.ready = true; this.response = value } }).catch(error => { if (!this.stopped) throw error })
  }

  async respond(event, expected) {
    if (expected.ready) await bounded(this.pending, `${this.trace.host} ${this.trace.name}`)
    else await delay(80)
    assert.equal(this.ready, expected.ready, `${event} readiness while check held`)
    if (this.ready) assert.equal(this.response, expected.decision, `${event} decision`)
  }

  async restart() {
    this.history.push(this.host.observation())
    this.stopped = false
    this.session.id = 'restarted'
    this.host = await nativeContractHost({ trace: this.trace, files: this.files, check: this.check, outputs: this.outputs, session: this.session })
    await this.host.start()
  }

  observe(event, expected) {
    const current = this.host.observation()
    const all = [...this.history, current]
    if (event === 'Report' && !this.stopped) assert.deepEqual(this.files.failures(this.session.id), expected.failures)
    if (event === 'Deliver' || event === 'Report') {
      const count = all.flatMap(value => value.contexts).filter(text => text.includes('failed after the latest change')).length
      if (expected.delivery === 'event' || event === 'Deliver') assert.equal(count, expected.contexts, 'failure contexts')
      if (expected.persistentStatus && !this.stopped) {
        for (const key of Object.keys(NAMES)) {
          const part = current.status?.split(' · ').find(part => part.includes(NAMES[key]))
          assert(part, `no persistent status for ${key}: ${current.status}`)
          assert.equal(part.includes('✗'), expected.failures.includes(key))
        }
      }
    }
    if (event === 'Stop' && expected.persistentStatus) assert.equal(current.status, undefined, 'shutdown must clear status')
    assert.equal(all.reduce((sum, value) => sum + value.corrections, 0), expected.corrections, 'queued corrections')
    assert.equal(all.reduce((sum, value) => sum + value.warnings, 0), expected.warnings, 'idle warnings')
    // OpenCode 2 wakes the agent with its corrections; Claude Code with a prompt of its own; the rest never wake it.
    const wakes = this.trace.host === 'opencode2' ? all.reduce((sum, value) => sum + value.corrections, 0) : all.reduce((sum, value) => sum + (value.wakes ?? 0), 0)
    assert.equal(wakes, expected.wakes, 'idle wakeups')
  }

  /** Releases the held check with the trace's next snapshot and waits for its result. */
  async finish() {
    this.files.set(this.trace.next)
    this.files.release()
    await this.running
    this.running = undefined
  }

  /** Closes the session, cancelling any reply still outstanding. */
  async stop() {
    this.stopped = true
    this.ready = true
    this.response = 'cancelled'
    await this.host.close()
  }

  async step(event, expected) {
    // Trace event names, as scripts/integration_traces.py writes them, to the host steps that replay them.
    const actions = new Map([
      ['Respond', () => this.respond(event, expected)], ['Poll', () => this.respond(event, expected)],
      ['Work', () => this.host.progress()],
      ['Begin', () => this.begin(false)], ['OutsideBegin', () => this.begin(true)],
      ['Finish', () => this.finish()], ['OutsideFinish', () => this.finish()], ['LateFinish', () => this.finish()],
      ['Report', () => (this.stopped || this.running ? undefined : this.reread())],
      ['StartReport', () => (this.stopped || this.running ? undefined : this.host.start())],
      ['Deliver', () => (this.stopped ? undefined : this.host.context())],
      ['Stop', () => this.stop()], ['Restart', () => this.restart()],
      // Only a host that tracks the agent's turns has a driver for them; the others ignore the turn events.
      ['Turn', () => this.host.turn?.()], ['CorrectionTurn', () => this.host.correctionTurn?.()], ['StartTurn', () => this.host.startTurn?.()],
    ])
    if (event.startsWith('Request')) this.request(event)
    await actions.get(event)?.()
    this.observe(event, expected)
  }
}

/** Each response is observed through its real host channel; no model decision is supplied to the checker. */
export async function contractHost(t, trace) {
  const files = contractFiles(t, trace), backend = serialChecker(daemonCheck({ data: files.data, env: files.env })), outputs = [], session = { id: 'contract' }
  // Every check still in flight when the test ends is waited for before its project and data directory are removed.
  const inFlight = new Set()
  const check = async input => {
    const answer = backend(input)
    inFlight.add(answer)
    try { const output = await answer; outputs.push(output); return output } finally { inFlight.delete(answer) }
  }
  const payload = kind => ({ hook_event_name: kind, session_id: session.id, cwd: files.project, tool_name: 'Publish', tool_input: {},
    ...(trace.host === 'codex' ? {} : { integration: trace.host }) })
  files.set(trace.baseline)
  // The Claude client tells the engine its session started as it connects, so its own start reads the baseline.
  const early = trace.host === 'claude' ? await nativeContractHost({ trace, files, check, outputs, session }) : undefined
  if (early) {
    await early.start()
    // Claude Code tells the session when the agent's turn starts, so a trace that runs in one starts it.
    if (trace.inTurn) await early.startTurn()
    // The turn's prompt is answered against the baseline, before the trace's reports replace it.
    await early.settled()
  } else await check(payload('SessionStart'))
  files.set(trace.reports)
  await check(payload('PreToolUse'))
  const host = early ?? await nativeContractHost({ trace, files, check, outputs, session })
  const runner = new ContractRunner({ trace, files, check, outputs, session, host })
  files.cleanup(async () => {
    files.release()
    if (runner.running) await runner.running
    await runner.host.close()
    await Promise.allSettled([...inFlight])
    assert.equal(inFlight.size, 0, `${trace.host} ${trace.name} still has checks in flight as its files are removed`)
  })
  if (trace.busy) await runner.begin()
  assert(outputs.length >= (early ? 1 : 2), `contract setup produced ${outputs.length} outputs; establish baseline and current report`)
  return runner
}
