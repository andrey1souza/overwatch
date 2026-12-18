/**
 * How a session tells the agent what the engine found: the status line, and messages sent once each, joined to the
 * running turn or, when one should wake the agent, as a turn of their own.
 */
import type { EngineInterface } from 'claude-code'
import { assert } from './assert'
import type { Output } from './daemon'
import type { State } from './state'

/** How long the session waits for the rest of a burst of answers before it tells the agent of them. */
export const QUIET_MS = 400

/**
 * Shows what output says of the checks: the engine's status line, or a problem that stopped overwatch as a toast;
 * then holds what it adds to the agent's context for the agent, waking it when the engine says the agent's own
 * edit caused what it found. A message still waiting that tells of failures the engine no longer reports is stale
 * and goes: a newer failure takes its place, and a recovery cancels it, needing no telling itself.
 */
export function take($: EngineInterface, state: State, output: Output) {
  assert(output !== null && typeof output === 'object', `take was given ${String(output)}; pass the engine's hook output`)
  const report = output.overwatch
  if (report !== undefined) $.ui.status(report.status ?? undefined)
  else if (output.systemMessage !== undefined) $.ui.toast(output.systemMessage)
  const signature = report?.signature ?? null
  const waiting = state.outbox.length
  if (report !== undefined) state.outbox = state.outbox.filter(message => message.signature === undefined || message.signature === signature)
  const isCancelled = state.outbox.length < waiting && signature === null
  const text = output.hookSpecificOutput?.additionalContext
  if (text === undefined || text === '' || isCancelled) return
  state.outbox = [...state.outbox, { text, isWaking: report?.waking === true, ...(report === undefined || report.reverted ? {} : { signature }) }]
  schedule($, state)
  assert(state.outbox.at(-1)?.text === text, `taking ${JSON.stringify(text)} did not leave it last to send`)
}

/**
 * Gives the agent every waiting message as one: joined to the running turn, at most once a turn, or else as a new
 * turn when one of them should wake the agent. The rest wait for the next turn.
 */
export async function send($: EngineInterface, state: State) {
  // A turn starts with no prompt queued, and the session queues one only while no turn runs.
  assert(!(state.isTurnRunning && state.isPromptQueued), `a turn running (${state.isTurnRunning}) has a prompt still queued (${state.isPromptQueued})`)
  const messages = state.outbox
  if (messages.length === 0) return
  const isHeld = state.isTurnRunning ? state.isToldThisTurn : state.isPromptQueued || !messages.some(({ isWaking }) => isWaking)
  if (isHeld) return
  state.outbox = []
  assert(state.outbox.length === 0 && messages.length > 0, `sending ${messages.length} messages left ${state.outbox.length} waiting`)
  const text = messages.map(({ text }) => text).join('\n\n')
  assert(text !== '', `${messages.length} waiting messages joined to no text`)
  if (state.isTurnRunning) {
    state.isToldThisTurn = true
    await $.session.append({ message: { type: 'user', content: [{ type: 'text', text }] } })
    return
  }
  state.isPromptQueued = true
  await $.prompt.submit({ text })
}

/** Sends the waiting messages once the answers arriving with them are in. */
export function schedule($: EngineInterface, state: State) {
  assert(QUIET_MS > 0, `the quiet time ${QUIET_MS}ms must be positive`)
  state.flushing?.cancel()
  state.flushing = $.clock.after(QUIET_MS, () => void send($, state))
  assert(state.flushing !== undefined, `scheduling left the timer as ${typeof state.flushing}; $.clock.after returns one`)
}
