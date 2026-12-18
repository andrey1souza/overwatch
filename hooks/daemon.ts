/**
 * How a session reaches its project's overwatch daemon, engine/daemon.py, which runs the project's watchers and
 * answers each event as the engine does: connected once through python3, then asked over its Unix socket, which
 * answers HTTP, so no event starts a process.
 */
import type { EngineInterface } from 'claude-code'
import { assert } from './assert'
import type { Link, State } from './state'

/** The longest an event may wait for its answer: the fetch's own limit, ten minutes, which covers a check's. */
export const ASK_MS = 600_000
/** How long a follow request waits for a new result before the daemon says none came; engine/daemon.py allows 30. */
export const FOLLOW_SECONDS = 30
const CONNECT_MS = 30_000

/** The hook output fields of the engine's answer the session reads. */
export type Output = {
  systemMessage?: string
  decision?: string
  reason?: string
  hookSpecificOutput?: { additionalContext?: string; permissionDecision?: string; permissionDecisionReason?: string }
  overwatch?: { status: string | null; guarded: boolean; waking: boolean; signature?: string | null; reverted?: boolean }
}

/** The daemon of the git repository holding cwd, started when none runs; undefined outside one; why not, when it cannot be reached. */
export async function connect($: EngineInterface, cwd: string): Promise<Link | undefined | { error: string }> {
  assert(cwd.startsWith('/'), `connect was given ${cwd}; pass the session's absolute directory`)
  const daemon = `${$.plugin.root}/engine/daemon.py`
  const ran = await $.process.run(['python3', daemon, 'connect', cwd], { timeoutMs: CONNECT_MS })
  if (ran.exitCode !== 0) return { error: `python3 ${daemon} connect ${cwd} exited with ${ran.exitCode}: ${ran.stderr.trim()}` }
  const found = JSON.parse(ran.stdout) as Partial<Link> & { error?: string }
  if (typeof found.error === 'string') return { error: found.error }
  if (found.project === undefined) return undefined
  assert(typeof found.socket === 'string' && found.socket.startsWith('/'), `daemon.py connect named socket ${found.socket}; it names an absolute path`)
  return { project: found.project, socket: found.socket }
}

/** The daemon's reply to request, sent as the body of an HTTP POST over its socket. */
export async function ask($: EngineInterface, link: Link, request: Record<string, unknown>, timeoutMs = ASK_MS): Promise<Record<string, unknown>> {
  assert(typeof request.op === 'string', `request ${JSON.stringify(request)} names no op; ask for one`)
  assert(timeoutMs > 0 && timeoutMs <= ASK_MS, `ask was given ${timeoutMs}ms; give at most ${ASK_MS}`)
  const response = await $.http.fetch('http://overwatch/', {
    method: 'POST',
    socketPath: link.socket,
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(request),
    timeoutMs,
  })
  if (!response.ok) throw new Error(`the overwatch daemon at ${link.socket} answered ${response.status}: ${response.text}`)
  const reply = JSON.parse(response.text) as unknown
  if (reply === null || typeof reply !== 'object' || Array.isArray(reply)) throw new Error(`the overwatch daemon at ${link.socket} replied ${response.text}, not an object`)
  return reply as Record<string, unknown>
}

/** A hook event of the session's, named name, as the engine reads one from Claude Code, with fields added. */
export async function eventOf($: EngineInterface, state: State, name: string, fields: Record<string, unknown> = {}) {
  assert(state.cwd !== undefined, `the ${name} event comes from a session that has not started; start it first`)
  const event = { hook_event_name: name, session_id: await $.session.id(), cwd: state.cwd, integration: 'claude', ...fields }
  assert(event.session_id !== '', `the ${name} event has no session id; read it from $.session.id()`)
  return event
}

/**
 * The daemon's answer to an event: its hook output, or a system message saying why there is none. A daemon that
 * stopped is connected to again, once, as one that ran out of clients does.
 */
export async function answer($: EngineInterface, state: State, event: Record<string, unknown>): Promise<Output> {
  assert(typeof event.hook_event_name === 'string', `answer was given an event named ${String(event.hook_event_name)}; build it with eventOf`)
  const { link, epoch } = state
  if (link === undefined) return {}
  let reply: Record<string, unknown>
  try {
    reply = await ask($, link, { op: 'event', event })
  } catch {
    // The daemon stopped, or its socket went with it: connecting starts another, which is asked once more.
    const again = await connect($, link.project)
    if (state.epoch !== epoch) return {}
    if (again === undefined || 'error' in again) return { systemMessage: `overwatch: ${again?.error ?? `${link.project} is no longer a git repository`}` }
    state.link = again
    reply = await ask($, again, { op: 'event', event })
  }
  if (typeof reply.error === 'string') return { systemMessage: `overwatch: the overwatch daemon for ${link.project} refused the event: ${reply.error}` }
  const output = reply.output
  assert(output !== null && typeof output === 'object', `the overwatch daemon for ${link.project} answered ${JSON.stringify(reply)} with no hook output`)
  return output as Output
}
