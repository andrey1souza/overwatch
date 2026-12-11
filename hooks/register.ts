/**
 * Overwatch for Claude Code: hands each session, tool and turn event to the project's daemon, which runs the
 * project's watchers and answers each event as the engine does, and follows the daemon between turns for the
 * results the watchers find on their own. The engine decides what the checks say and what they guard; this
 * session decides when the agent is told, as Claude Code lets it be.
 */
import type { EngineInterface, HookFailure, Register } from 'claude-code'
import { assert } from './assert'
import { FOLLOW_SECONDS, answer, ask, connect, eventOf, type Output } from './daemon'
import { schedule, take } from './delivery'
import { completeTurn } from './completion'
import { initialState, type State } from './state'

/** The tools the engine counts as an edit of the project's files, engine.py's EDITING_TOOLS as Claude Code names them. */
const EDITING_TOOLS = new Set(['Bash', 'Edit', 'MultiEdit', 'NotebookEdit', 'Write'])

/** How much longer than a follow request's wait the session gives its fetch, before it takes the daemon as gone. */
const FOLLOW_GRACE_MS = 30_000

/**
 * Asks the daemon about event after the events already asked, so the engine reads each against the state the last
 * one left, and takes what it says for the agent; the turn does not wait for it.
 */
function askInTurn($: EngineInterface, state: State, event: Promise<Record<string, unknown>>) {
  const { epoch } = state
  assert(state.link !== undefined, `an event was asked of the daemon ${String(state.link)}; connect the session first`)
  state.asking = state.asking.then(async () => {
    const output = await answer($, state, await event)
    if (state.epoch === epoch) take($, state, output)
  }).catch(error => $.ui.toast(`overwatch: ${String(error)}`))
  assert(state.asking instanceof Promise, 'asking lost its chain of events')
}

/**
 * Follows the daemon for the session's results until the session ends: each answer is taken for the agent as a
 * hook's is. A problem the daemon names is told once and asked again after a wait; a daemon that stopped is
 * connected to again.
 */
async function follow($: EngineInterface, state: State) {
  const { epoch } = state
  assert(state.link !== undefined, `a session connected to the daemon ${String(state.link)} was followed; connect it first`)
  let since = 0
  let told: string | undefined
  while (state.epoch === epoch && state.link !== undefined) {
    const request = { op: 'follow', event: await eventOf($, state, 'Follow'), since, wait: FOLLOW_SECONDS }
    const reply = await ask($, state.link, request, FOLLOW_SECONDS * 1000 + FOLLOW_GRACE_MS).catch(() => undefined)
    if (state.epoch !== epoch) return
    if (reply === undefined) {
      if (!await reconnect($, state, epoch)) return
      // A daemon started afresh counts its watchers' reports from none again.
      since = 0
      continue
    }
    if (typeof reply.error === 'string') {
      if (reply.error !== told) take($, state, { systemMessage: `overwatch: ${reply.error}` })
      told = reply.error
      await $.clock.sleep(FOLLOW_SECONDS * 1000)
      continue
    }
    told = undefined
    assert(typeof reply.generation === 'number' && reply.generation >= since, `the daemon answered generation ${String(reply.generation)} after ${since}`)
    since = reply.generation
    if (reply.output !== undefined) take($, state, reply.output as Output)
  }
}

/** Connects the session to its daemon again, as one that ran out of clients stops; whether it is connected. */
async function reconnect($: EngineInterface, state: State, epoch: number): Promise<boolean> {
  assert(state.cwd !== undefined, `a session in ${String(state.cwd)} was connected again; start it first`)
  const link = await connect($, state.cwd)
  if (state.epoch !== epoch) return false
  if (link === undefined || 'error' in link) {
    state.link = undefined
    if (link !== undefined) $.ui.toast(`overwatch: ${link.error}`)
    return false
  }
  assert(link.socket.startsWith('/'), `connecting named socket ${link.socket}; daemon.py connect names an absolute path`)
  state.link = link
  return true
}

/** Tells the person why overwatch could not answer an event, which Claude Code then handles as it would without it. */
function tellFailure($: EngineInterface, event: string, error: HookFailure) {
  assert(event !== '', `a failed hook was told with the event name ${JSON.stringify(event)}; name the event it failed on`)
  assert(error.kind === 'throw' || error.kind === 'timeout', `the ${event} hook failed as ${String(error.kind)}`)
  $.ui.toast(`overwatch: could not check ${event}: ${error.message ?? `${error.kind} after ${error.budget}ms`}`)
}

/** Starts the session in cwd: connects it to its project's daemon, tells it the session started, and follows it. */
async function begin($: EngineInterface, state: State, cwd: string) {
  assert(cwd.startsWith('/'), `the session started in ${cwd}; Claude Code gives its absolute directory`)
  state.epoch += 1
  state.cwd = cwd
  const { epoch } = state
  if (!await reconnect($, state, epoch)) return
  askInTurn($, state, eventOf($, state, 'SessionStart'))
  void follow($, state)
  assert(state.cwd === cwd, `the session started in ${cwd} moved to ${state.cwd}`)
}

/** Ends the session: stops following, forgets what waits for the agent, and clears the status line. */
function end($: EngineInterface, state: State) {
  const before = state.epoch
  state.epoch += 1
  state.cwd = undefined
  state.link = undefined
  state.completionCorrection = undefined
  state.isCorrectionTurn = false
  state.isEditedSinceCorrection = false
  state.isTurnRunning = false
  state.isPromptQueued = false
  state.isToldThisTurn = false
  state.flushing?.cancel()
  state.outbox = []
  $.ui.status(undefined)
  assert(state.outbox.length === 0 && state.link === undefined, `an ended session kept ${state.outbox.length} messages or the daemon ${String(state.link)}`)
  assert(state.epoch === before + 1, `ending the session moved it from epoch ${before} to ${state.epoch}; end it once`)
}

/** Notes whether a starting turn is overwatch's own correction, submitted with that correction's text. */
function startTurn(state: State, text: string) {
  assert(typeof text === 'string', `a turn started with ${JSON.stringify(text)}, not its prompt text; pass turn.start's text`)
  state.isCorrectionTurn = state.completionCorrection !== undefined && text === state.completionCorrection
  assert(!state.isCorrectionTurn || text.startsWith('overwatch: '), `the turn ${JSON.stringify(text)} was taken for overwatch's correction; only its own text starts one`)
}

/**
 * A tool that ran is work, so the same correction may be told again, except in the correction's own turn, where
 * inspecting it is the answer to it. An editing tool's call is handed to the engine, which checks what it changed.
 */
function afterTool($: EngineInterface, state: State, tool: string, input: Record<string, unknown>) {
  assert(tool !== '', `a tool call named the tool ${JSON.stringify(tool)}; pass the name of the tool the agent called`)
  if (!state.isCorrectionTurn) state.completionCorrection = undefined
  if (!EDITING_TOOLS.has(tool)) return
  state.isEditedSinceCorrection = true
  askInTurn($, state, eventOf($, state, 'PostToolUse', { tool_name: tool, tool_input: input }))
  assert(state.isEditedSinceCorrection, `an edit with ${tool} was not noted as work since the correction`)
}

/** Why the engine refuses the tool call, or undefined when it allows it. */
async function refusal($: EngineInterface, state: State, tool: string, input: Record<string, unknown>): Promise<string | undefined> {
  assert(tool !== '', `a tool call named the tool ${JSON.stringify(tool)}; pass the name of the tool the agent called`)
  assert(state.link !== undefined, `the ${tool} call was asked of the daemon ${String(state.link)}; connect the session first`)
  const output = await answer($, state, await eventOf($, state, 'PreToolUse', { tool_name: tool, tool_input: input }))
  const decision = output.hookSpecificOutput
  if (output.systemMessage !== undefined && decision === undefined) $.ui.toast(output.systemMessage)
  return decision?.permissionDecision === 'deny' ? decision.permissionDecisionReason ?? 'overwatch: relevant checks block this action' : undefined
}

/** Why the engine refuses to let the turn end, or undefined when it may, once the events before it are answered. */
async function stopRefusal($: EngineInterface, state: State): Promise<string | undefined> {
  assert(state.link !== undefined, `a turn was ended with the daemon ${String(state.link)} to ask; connect the session first`)
  const { epoch } = state
  await state.asking
  // A session that ended while the events before this one were answered has no turn left to hold.
  if (state.epoch !== epoch) return undefined
  assert(state.cwd !== undefined, `the session still in epoch ${epoch} has the directory ${String(state.cwd)}; only ending it clears it`)
  const output = await answer($, state, await eventOf($, state, 'Stop'))
  if (output.overwatch !== undefined) $.ui.status(output.overwatch.status ?? undefined)
  return output.decision === 'block' ? output.reason ?? 'overwatch: relevant checks fail' : undefined
}

export const register: Register = on => {
  // Without Claude Code's own file edits among them, every failure would be taken for another process's change.
  assert(EDITING_TOOLS.has('Edit') && EDITING_TOOLS.has('Write'), `the tools counted as edits, ${[...EDITING_TOOLS]}, leave out Edit or Write`)
  const state = initialState()
  assert(state.cwd === undefined && state.link === undefined, 'overwatch registered with a session already started')

  on('session.start', async ($, e, next) => {
    const started = await next(e)
    if (e.isInteractive) await begin($, state, e.cwd)
    return started
  }).catch(($, e, next) => {
    tellFailure($, 'the session start', next.error)
    return next(e)
  })

  on('tool.call', async ($, e, next) => {
    const { tool, ...input } = e
    const reason = state.link === undefined ? undefined : await refusal($, state, tool, input)
    if (reason !== undefined) return { deny: reason }
    const result = await next(e)
    if (state.link !== undefined) afterTool($, state, tool, input)
    return result
  }).catch(($, e, next) => {
    // The tool runs as it would without overwatch; one that already ran keeps its result and does not run again.
    tellFailure($, `${e.tool}'s call`, next.error)
    return next(e)
  })

  on('turn.start', ($, e, next) => {
    startTurn(state, e.text)
    state.isTurnRunning = true
    state.isToldThisTurn = state.isPromptQueued
    state.isPromptQueued = false
    schedule($, state)
    if (state.link !== undefined) askInTurn($, state, eventOf($, state, 'UserPromptSubmit'))
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined && state.link !== undefined) {
      const isAnswered = !e.isAborted && e.reason === 'answer'
      const reason = await completeTurn($, state, isAnswered, () => stopRefusal($, state))
      if (reason !== undefined) return { text: reason }
    }
    return next(e)
  }).catch(($, e, next) => {
    tellFailure($, 'the end of the turn', next.error)
    return next(e)
  })

  on('session.end', async ($, e, next) => {
    if (e.reason === 'clear') return next(e)
    end($, state)
    if (e.reason === 'resume') {
      const cwd = await $.session.cwd()
      $.clock.after(0, () => void begin($, state, cwd))
    }
    return next(e)
  })
}
