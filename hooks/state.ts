/**
 * The state a Claude Code session keeps: its project's daemon, the messages waiting to reach the agent, and the turn.
 */
import type { Timer } from 'claude-code'
import { assert } from './assert'

/** Where the session's project's daemon answers: the git repository it checks and the Unix socket it listens on. */
export type Link = { project: string; socket: string }

/**
 * A message for the agent, waiting to go with the others that arrive with it; one that wakes may start a turn. Its
 * signature is the engine's for the failures it tells of, undefined for one that tells of none.
 */
export type Message = { text: string; isWaking: boolean; signature?: string | null }

export type State = {
  /** The session's directory, once it starts; undefined before and after. */
  cwd: string | undefined
  /** The project's daemon, once the session is connected to it; undefined outside a git repository. */
  link: Link | undefined
  /** Counts session starts and ends, so work begun for an earlier session drops what it finds. */
  epoch: number
  isTurnRunning: boolean
  isPromptQueued: boolean
  isToldThisTurn: boolean
  /** The correction the agent was last sent for a guarded completion, while it stands. */
  completionCorrection: string | undefined
  isCorrectionTurn: boolean
  isEditedSinceCorrection: boolean
  outbox: Message[]
  flushing: Timer | undefined
  /** The session's events after the agent's edits, asked one at a time, so the engine reads each after the last. */
  asking: Promise<unknown>
}

/** A session's state before it starts: not connected, with no messages and no turn running. */
export function initialState(): State {
  const state: State = {
    cwd: undefined,
    link: undefined,
    epoch: 0,
    isTurnRunning: false,
    isPromptQueued: false,
    isToldThisTurn: false,
    completionCorrection: undefined,
    isCorrectionTurn: false,
    isEditedSinceCorrection: false,
    outbox: [],
    flushing: undefined,
    asking: Promise.resolve(),
  }
  assert(state.cwd === undefined && state.link === undefined && state.epoch === 0, `a new session starts in ${String(state.cwd)}, connected to ${String(state.link)}`)
  assert(state.outbox.length === 0 && !state.isTurnRunning, `a new session starts with ${state.outbox.length} messages and a turn running: ${state.isTurnRunning}`)
  return state
}
