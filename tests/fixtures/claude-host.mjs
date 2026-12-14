/**
 * The production Claude Code client, hooks/register.ts, run under Node for the integration contract: its hooks are
 * fired as Claude Code fires them, and its $ reaches the real daemon, connecting with python3 daemon.py connect and
 * asking over the daemon's Unix socket. Follow requests are held unanswered, so each result reaches the session
 * through the hook events the contract names; engine/daemon.py's and the client's own tests cover following.
 */
import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { request } from 'node:http'
import { fileURLToPath } from 'node:url'
import { setImmediate as turn } from 'node:timers/promises'
import './ts-modules.mjs'

const { register } = await import('../../hooks/register.ts')
const ROOT = fileURLToPath(new URL('../..', import.meta.url)).replace(/\/$/, '')
const SETTLED_TURNS = 5

/** argv run to its end in env, as $.process.run runs it; argv[0] is found on env's PATH. */
function run(argv, init, env) {
  assert(argv.length > 0, `process.run was given the command ${JSON.stringify(argv)}; name a program`)
  assert(typeof env?.PATH === 'string', `process.run of ${argv[0]} was given an environment with no PATH to find it on`)
  return new Promise(resolve => execFile(argv[0], argv.slice(1), { encoding: 'utf8', timeout: init?.timeoutMs, env }, (error, stdout, stderr) =>
    resolve({ exitCode: error ? (typeof error.code === 'number' ? error.code : 1) : 0, stdout, stderr, isStdoutTruncated: false, isStderrTruncated: false })))
}

/** An HTTP request over a Unix socket, as $.http.fetch makes one with socketPath. */
function fetchOver(url, init) {
  assert(init?.socketPath, `fetch of ${url} names no socket; the client asks only its daemon`)
  return new Promise((resolve, reject) => {
    const sent = request({ socketPath: init.socketPath, path: new URL(url).pathname, method: init.method, timeout: init.timeoutMs,
      headers: { ...init.headers, 'content-length': Buffer.byteLength(init.body) } }, response => {
      let text = ''
      response.setEncoding('utf8')
      response.on('data', chunk => { text += chunk })
      response.on('end', () => resolve({ status: response.statusCode, ok: response.statusCode < 300, headers: response.headers, text }))
    })
    sent.on('error', reject)
    sent.on('timeout', () => sent.destroy(new Error(`the daemon at ${init.socketPath} did not answer in ${init.timeoutMs}ms`)))
    sent.end(init.body)
  })
}

/** What the plugin's hooks fall through to: Claude Code's own handling of each event, recorded. */
function claudeCode(seen) {
  assert(Array.isArray(seen.tools) && typeof seen.completions === 'number', `claudeCode records into tools ${seen.tools} and completions ${seen.completions}`)
  return {
    'session.start': e => ({ cwd: e.cwd }),
    'tool.call': e => { seen.tools.push(e.tool); return { result: 'ok' } },
    'turn.start': e => ({ turnId: e.turnId }),
    'turn.complete': e => { seen.completions += 1; return { text: e.answer } },
    'session.end': e => ({ sessionId: e.sessionId }),
  }
}

/** The $ a session of the plugin's sees: real processes and the daemon's socket, with what it tells recorded in seen. */
function engineOf(project, session, seen, env) {
  assert(project.startsWith('/'), `engineOf was given ${project}; pass the project's absolute path`)
  assert(seen.asking === 0, `a new session starts with ${seen.asking} requests out`)
  const tracked = promise => { seen.asking += 1; return promise.finally(() => { seen.asking -= 1 }) }
  return {
    plugin: { root: ROOT },
    process: { run: (argv, init) => tracked(run(argv, init, env)) },
    // A follow request is held, so results reach the session only through the hooks the contract fires.
    http: { fetch: (url, init) => JSON.parse(init.body).op === 'follow' ? new Promise(() => {}) : tracked(fetchOver(url, init)) },
    session: {
      id: async () => session.id,
      cwd: async () => project,
      append: async ({ message }) => { seen.messages.push(message.content.map(part => part.text).join('')) },
    },
    prompt: { submit: async ({ text }) => { seen.prompts.push(text); return { text } } },
    ui: { status: text => { seen.status = text }, toast: text => { seen.toasts.push(text) }, log: () => {} },
    clock: {
      after: (ms, fn) => { const timer = { ms, fn, cancelled: false }; seen.timers.push(timer); return { cancel: () => { timer.cancelled = true } } },
      sleep: ms => new Promise(resolve => setTimeout(resolve, ms)),
    },
  }
}

/** The plugin registered afresh on $, and how to fire its hooks as Claude Code does and wait for what they start. */
function hookChain($, seen) {
  const hooks = new Map()
  register((name, hook) => {
    const entry = { hook, caught: undefined }
    hooks.set(name, entry)
    return { catch(handler) { entry.caught = handler; return this } }
  })
  const beneath = claudeCode(seen)
  assert(hooks.size > 0, `the plugin registered ${hooks.size} hooks`)

  /** Fires name as Claude Code does, running the hook's .catch in its place when it throws; returns with the hook. */
  async function fire(name, e) {
    const entry = hooks.get(name)
    assert(entry && beneath[name], `the plugin registers no ${name} hook among ${[...hooks.keys()]}`)
    let called = false, result
    const next = async value => { called = true; result = await beneath[name](value); return result }
    try {
      return await entry.hook($, e, next)
    } catch (error) {
      if (entry.caught === undefined) throw error
      const caught = Object.assign(async value => (called ? result : next(value)), { called, error: { kind: 'throw', message: String(error), budget: 0 } })
      return entry.caught($, e, caught)
    }
  }

  /** Waits until every request the hooks started has its answer and that answer has been taken. */
  async function settled() {
    for (let quiet = 0; quiet < SETTLED_TURNS; quiet = seen.asking === 0 ? quiet + 1 : 0) await turn()
    assert.equal(seen.asking, 0, 'a request was still out once the session settled')
  }

  /** Fires name and then waits until the requests it started in the background have their answers taken. */
  async function fireSettled(name, e) {
    const result = await fire(name, e)
    await settled()
    return result
  }
  return { fire, fireSettled, settled }
}

/** The contract's requests of a session in project: whether the engine lets each through. */
function requests(project, seen, { fire }) {
  assert(project.startsWith('/'), `requests was given ${project}; pass the project's absolute path`)
  assert(typeof fire === 'function', `requests was given ${typeof fire} to fire hooks with`)
  const deny = result => typeof result?.deny === 'string'
  const tool = (name, input = {}) => fire('tool.call', { tool: name, ...input })
  const file = { file_path: `${project}/build.zig` }
  return {
    inspect: async () => ({ block: deny(await tool('Read', file)) }),
    repair: async () => ({ block: deny(await tool('Edit', { ...file, old_string: 'a', new_string: 'b' })) }),
    publish: async () => deny(await tool('Publish')),
    complete: async () => {
      const before = seen.completions
      await fire('turn.complete', { turnId: 'contract', answer: '', durationMs: 1, isAborted: false, reason: 'answer' })
      return seen.completions === before
    },
    progress: () => tool('Read', file),
  }
}

/** The contract's session, turn and delivery steps in project, and what the session has told, as it observes it. */
function lifecycle(project, session, seen, { fire, fireSettled, settled }) {
  assert(project.startsWith('/'), `lifecycle was given ${project}; pass the project's absolute path`)
  assert(typeof fireSettled === 'function', `lifecycle was given ${typeof fireSettled} to fire hooks with`)
  const startTurn = (text, fired = fire) => fired('turn.start', { text, turnId: 'contract' })
  return {
    start: () => fireSettled('session.start', { cwd: project, surface: 'terminal', isInteractive: true }),
    // A result is read once the engine has answered the edit's PostToolUse, which waits for the check.
    read: () => fireSettled('tool.call', { tool: 'Edit', file_path: `${project}/build.zig`, old_string: 'a', new_string: 'b' }),
    readOnPrompt: () => startTurn('a person asks again', fireSettled),
    turn: () => startTurn('a person asks again'),
    correctionTurn: () => startTurn(seen.prompts.at(-1) ?? 'work'),
    startTurn: () => startTurn('work'),
    settled,
    /** Runs the messages the session waits to send, as its quiet time ending does. */
    context: async () => {
      const due = seen.timers.filter(timer => !timer.cancelled)
      seen.timers = []
      for (const timer of due) timer.fn()
      await settled()
    },
    close: () => fire('session.end', { reason: 'prompt_input_exit', sessionId: session.id, resume: { id: session.id } }),
    observation: () => {
      assert.deepEqual(seen.toasts, [], 'overwatch told the person of a problem')
      const wakes = seen.prompts.filter(text => text.includes('failed after the latest change')).length
      return { contexts: [...seen.messages, ...seen.prompts], warnings: 0, wakes, status: seen.status,
        corrections: seen.prompts.filter(text => text.startsWith('overwatch: this action')).length }
    },
  }
}

/**
 * One Claude Code session in project, with its plugin registered afresh, as the contract's host drivers are; the
 * commands it runs, the daemon among them, run in env, which names their PATH and the daemon's PLUGIN_DATA.
 */
export function claudeHost(project, session, env) {
  assert(project.startsWith('/'), `claudeHost was given ${project}; pass the project's absolute path`)
  assert(typeof env?.PLUGIN_DATA === 'string', `claudeHost was given no PLUGIN_DATA; its daemon would keep its state in ~/.cache/overwatch`)
  const seen = { tools: [], completions: 0, prompts: [], messages: [], toasts: [], status: undefined, timers: [], asking: 0 }
  const chain = hookChain(engineOf(project, session, seen, env), seen)
  const host = { ...requests(project, seen, chain), ...lifecycle(project, session, seen, chain) }
  assert(typeof host.complete === 'function' && typeof host.observation === 'function', `the Claude host drives ${Object.keys(host)}`)
  return host
}
