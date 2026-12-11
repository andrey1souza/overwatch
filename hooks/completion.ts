/**
 * Whether a turn may end while checks fail, as the engine decides, and the correction the agent is sent when it may
 * not: once, and again only after the agent has worked on it or the failures it names change.
 */
import type { EngineInterface } from 'claude-code'
import { assert } from './assert'
import { schedule } from './delivery'
import type { State } from './state'

/**
 * The correction for a guarded completion, reason being why the engine refuses it, or undefined when it does not;
 * submitted as a prompt of its own once, and again only for a different reason or after the agent edited since.
 */
export async function completionGuard($: EngineInterface, state: State, reason: string | undefined): Promise<string | undefined> {
  assert(reason === undefined || reason !== '', `the engine refused a completion with the reason ${JSON.stringify(reason)}; it always gives one`)
  if (reason === undefined) {
    state.completionCorrection = undefined
    return undefined
  }
  if (state.completionCorrection === reason) return reason
  if (state.completionCorrection !== undefined && !state.isEditedSinceCorrection) return reason
  state.completionCorrection = reason
  state.isEditedSinceCorrection = false
  state.isTurnRunning = false
  if (!state.isPromptQueued) {
    state.isPromptQueued = true
    await $.prompt.submit({ text: reason })
  }
  assert(state.completionCorrection === reason, `the correction ${JSON.stringify(state.completionCorrection)} is not the reason given`)
  return reason
}

/**
 * Ends the main agent's turn, unless refuse, which asks the engine, gives a reason: then the turn goes on and this
 * returns the correction for it. A cancelled or unsuccessful turn cannot carry out a correction pass, so it ends.
 */
export async function completeTurn($: EngineInterface, state: State, isAnswered: boolean, refuse: () => Promise<string | undefined>): Promise<string | undefined> {
  assert(typeof refuse === 'function', `completeTurn was given ${typeof refuse}; pass the function that asks the engine`)
  if (!isAnswered) {
    state.isTurnRunning = false
    // Hold automatic wakeups until the next turn starts, including queued results.
    state.isPromptQueued = true
    return undefined
  }
  const reason = await completionGuard($, state, await refuse())
  if (reason !== undefined) return reason
  state.isTurnRunning = false
  schedule($, state)
  assert(!state.isTurnRunning, 'a turn that may end is still marked running')
  return undefined
}
