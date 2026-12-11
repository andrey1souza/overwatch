/** A deterministic host protocol for replaying model interleavings through production register. */
import type { EngineInterface, On } from 'claude-code'
import { register } from '../../hooks/register'
import { assert } from '../../hooks/assert'
import { PID_WRAPPER, SAMPLE_MS } from '../../hooks/activity'

type Event = Record<string, unknown>
type Handler = ($: EngineInterface, event: Event, next: (event: Event) => Promise<unknown>) => unknown
type Timer = { kind: 'read' | 'flush' | 'quiet' | 'deadline' | 'sample'; run: () => unknown; cancelled: boolean; dueAt: number }

const TIMEOUT_TICKS = 2
const TICK_SECONDS = 1
const MS_PER_SECOND = 1000
const TICK_MS = TICK_SECONDS * MS_PER_SECOND
const DEADLINE_MS = TIMEOUT_TICKS * TICK_MS
const WATCH_PID = 100
const COMPILER_PID = 101
const WORK_CPU_SECONDS = 1
const SECONDS_PER_MINUTE = 60

/** Settle bounded discovery and delivery promise chains without advancing any timers. */
async function settle() {
  for (let hop = 0; hop < 100; hop++) await Promise.resolve()
}

/** An explicitly controlled stream; returning it wakes any pending next() immediately. */
function outputStream() {
  type Piece = { stream: 'stdout' | 'stderr'; text: string }
  const chunks: Piece[] = [{ stream: 'stderr', text: `${WATCH_PID}\n` }]
  let reader: ((result: IteratorResult<Piece, { code: number; signal: null }>) => void) | undefined
  let stopped = false
  const stream = {
    [Symbol.asyncIterator]() { return this },
    next() {
      const piece = chunks.shift()
      if (piece !== undefined) return Promise.resolve({ done: false as const, value: piece })
      if (stopped) return Promise.resolve({ done: true as const, value: { code: 0, signal: null } })
      return new Promise<IteratorResult<Piece, { code: number; signal: null }>>(resolve => { reader = resolve })
    },
    return() {
      stopped = true
      const result = { done: true as const, value: { code: 0, signal: null } }
      reader?.(result)
      reader = undefined
      return Promise.resolve(result)
    },
  }
  assert(chunks.length === 1, 'model stream must start with only the wrapper\'s pid line buffered')
  assert(!stopped, 'model stream must start open')
  return {
    stream,
    isStopped: () => stopped,
    async write(text: string) {
      assert(!stopped, `cannot emit ${JSON.stringify(text)} into a stopped model watcher`)
      if (reader !== undefined) {
        const resolve = reader
        reader = undefined
        resolve({ done: false, value: { stream: 'stdout', text } })
      } else chunks.push({ stream: 'stdout', text })
      await settle()
    },
  }
}

/** The repository files and environment available to a single Zig watcher. */
type ModelOptions = { inherited?: 'allow' | 'block'; checks?: readonly string[]; multi?: boolean }

function projectIO(getCommit: () => string, options: ModelOptions) {
  const initial = getCommit()
  assert(/^[a-f0-9]{40}$/.test(initial), `model commit ${initial} must be a SHA-1 hex string`)
  const io = {
    env: { get: async (name: string) => name === 'PATH' ? '/usr/bin' : undefined },
    fs: {
      exists: async (path: string) => ['/repo/.git', '/repo/build.zig', ...(options.multi ? ['/usr/bin/zanity'] : [])].includes(path),
      read: async (path: string) => {
        if (path === '/repo/.git/HEAD') return getCommit()
        if (path === '/repo/.overwatch.json') {
          const timeout = TIMEOUT_TICKS * TICK_SECONDS
          return JSON.stringify({
            gate: { inherited: options.inherited ?? 'allow', protected_actions: [{ tool: 'Publish', checks: options.checks ?? [] }] },
            watchers: { zig: { timeout }, zanity: { timeout } },
          })
        }
        throw new Error(`model host has no file ${path}; add it to the fixture if required`)
      },
      stat: async (path: string) => ({ realPath: path }),
      list: async () => [],
    },
  }
  assert(getCommit() === initial, `constructing project I/O moved commit ${initial} to ${getCommit()}`)
  return io
}

/** Run one selected host timer, never a cancelled callback. */
async function runTimer(timers: Timer[], selected: Timer['kind']) {
  const timer = timers.findLast(each => each.kind === selected && !each.cancelled)
  if (timer === undefined) {
    assert(selected !== 'read', `model ${selected} requires a pending output timer`)
    return
  }
  timer.cancelled = true
  timer.run()
  await settle()
  assert(timer.cancelled, `model ${selected} callback became runnable again after being consumed`)
}

function fakeClock() {
  const timers: Timer[] = []
  let kind: Timer['kind'] = 'flush'
  let now = 0
  return {
    timers,
    now: () => now,
    tick() { now += TICK_MS },
    async under<Result>(selected: Timer['kind'], work: () => Promise<Result>): Promise<Result> {
      kind = selected
      try {
        return await work()
      } finally {
        kind = 'flush'
      }
    },
    clock: {
      now: async () => now,
      after: (ms: number, run: () => unknown) => {
        const timer: Timer = { kind: ms === DEADLINE_MS ? 'deadline' : ms === SAMPLE_MS ? 'sample' : kind, run, cancelled: false, dueAt: now + ms }
        timers.push(timer)
        return { cancel: () => { timer.cancelled = true } }
      },
    },
  }
}

async function runDeadline(timers: Timer[], now: number) {
  const deadline = timers.findLast(each => each.kind === 'deadline' && !each.cancelled)
  assert(deadline !== undefined, `model Timeout at ${now}ms found no pending deadline among ${timers.length} timers`)
  assert(deadline.dueAt === now, `model Timeout at ${now}ms, but the deadline is due at ${deadline.dueAt}ms`)
  await runTimer(timers, 'deadline')
}

type Streams = Record<'zig' | 'zanity', ReturnType<typeof outputStream>>

/** The process calls of a watch command: spawning it through the pid wrapper, and reading the table of its compiler's CPU. */
function watchProcess(streams: Streams, cpuSeconds: () => number) {
  return {
    spawn: ({ argv }: { argv: string[] }) => {
      assert(PID_WRAPPER.every((word, index) => argv[index] === word), `model host spawned ${argv} without the pid wrapper; spawn a watch command through wrapped()`)
      const key = argv[PID_WRAPPER.length] === 'zanity' ? 'zanity' : 'zig'
      if (streams[key].isStopped()) streams[key] = outputStream()
      return streams[key].stream
    },
    run: async (argv: string[]) => {
      assert(argv[0] === 'ps', `model host ran ${argv}; only the process table is available`)
      const minutes = Math.floor(cpuSeconds() / SECONDS_PER_MINUTE)
      const seconds = (cpuSeconds() % SECONDS_PER_MINUTE).toFixed(2).padStart(5, '0')
      return { exitCode: 0, stdout: `1 0 0:00.00\n${WATCH_PID} 1 0:00.00\n${COMPILER_PID} ${WATCH_PID} ${minutes}:${seconds}\n`, stderr: '' }
    },
  }
}

/** Replace only host I/O and clocks; all transitions run the production register function. */
export function modelHost(options: ModelOptions = {}) {
  const handlers = new Map<string, Handler>()
  const fake = fakeClock()
  const messages: string[] = []
  const prompts: string[] = []
  let status = ''
  let commit = 'a'.repeat(40)
  let moves = 0
  let cpuSeconds = 0
  let publications = 0
  let completions = 0
  const streams = { zig: outputStream(), zanity: outputStream() }
  // Unsupported I/O cannot fall back to the real machine.
  const host = {
    ...projectIO(() => commit, options),
    clock: fake.clock,
    process: watchProcess(streams, () => cpuSeconds),
    ui: { status: (text?: string) => { status = text ?? '' }, log: () => {}, toast: () => {} },
    session: { append: async (event: { message: unknown }) => { messages.push(JSON.stringify(event.message)) } },
    prompt: { submit: async ({ text }: { text: string }) => { prompts.push(text) } },
  }
  const engine = host as unknown as EngineInterface
  register(((name: string, handler: Handler) => { handlers.set(name, handler) }) as unknown as On)
  assert(handlers.has('session.start') && handlers.has('tool.call'), 'register must install session.start and tool.call for replay')
  assert(fake.timers.length === 0 && handlers.size > 0, `register scheduled ${fake.timers.length} timers with ${handlers.size} handlers before session.start`)
  const work = async () => {
    await runTimer(fake.timers, 'sample')
    cpuSeconds += WORK_CPU_SECONDS
    await runTimer(fake.timers, 'sample')
    assert(cpuSeconds > 0, `the model host did work but its compiler used ${cpuSeconds}s of CPU; add to cpuSeconds`)
  }
  return {
    async fire(name: string, event: Event, timers: Timer['kind'] = 'flush') {
      const handler = handlers.get(name)
      assert(handler !== undefined, `model event ${name} has no registered production handler`)
      return fake.under(timers, async () => {
        const result = await handler(engine, event, async input => {
          if (name === 'tool.call' && input.tool === 'Publish') publications++
          if (name === 'turn.complete') completions++
          return input
        })
        await settle()
        return result
      })
    },
    async emit(text: string, checker: 'zig' | 'zanity' = 'zig') {
      await fake.under('read', () => streams[checker].write(text))
    },
    timer: (selected: Timer['kind']) => runTimer(fake.timers, selected),
    work,
    hasDeadline: () => fake.timers.some(each => each.kind === 'deadline' && !each.cancelled),
    tick: fake.tick,
    async timeout() {
      await fake.under('read', () => runDeadline(fake.timers, fake.now()))
    },
    move() { moves++; commit = moves.toString(16).padStart(40, 'b') },
    snapshot() { return { status, publications, completions, messages: [...messages], prompts: [...prompts] } },
  }
}
