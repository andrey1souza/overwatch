/**
 * The project's `.overwatch.json`: its fields, and the checks the Python engine makes of them, with its messages.
 *
 * Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
 */
import { assert } from './assert'
import type { GatePolicy } from './gating'

export const OVERRIDE_PATH = '.overwatch.json'

/** One watchers.json entry's settings in `.overwatch.json`, under `watchers` and its name; `env` is merged over the entry's. */
export type WatcherSettings = {
  enabled?: boolean
  argv?: string[]
  baseline?: string[]
  summary?: string
  failed?: string
  env?: Record<string, string>
  timeout?: number
  /** Read and checked as the Python engine does; Claude Code has no watch command to settle. */
  settle?: number
}

/** The project's own `.overwatch.json`, shared with the Neovim plugin, every field optional. */
export type Override = {
  gate?: GatePolicy
  enabled?: boolean
  name?: string
  argv?: string[]
  baseline?: string[]
  summary?: string
  failed?: string
  timeout?: number
  settle?: number
  watchers?: Record<string, WatcherSettings>
}

/** The project's `.overwatch.json` cannot be used; the message says what to change. */
export class ConfigurationError extends Error {}

/** The settings in seconds, each with what it times. */
const SECONDS: Readonly<Record<string, string>> = { timeout: 'a check may run', settle: 'a watch command must stay inactive to have settled' }

/** What a project's `.overwatch.json` may set on one watchers.json entry. */
const SETTINGS = ['enabled', 'argv', 'baseline', 'summary', 'failed', 'env', ...Object.keys(SECONDS)]

const NOT_A_BOOLEAN = ', not a boolean; set it to true or false'

/** Whether a value is of a kind; `typeof` leaves out booleans as seconds, as the Python engine does. */
const KINDS: Readonly<Record<string, (value: unknown) => boolean>> = {
  object: value => typeof value === 'object' && value !== null && !Array.isArray(value),
  boolean: value => typeof value === 'boolean',
  string: value => typeof value === 'string',
  strings: value => Array.isArray(value) && value.every(each => typeof each === 'string'),
  seconds: value => typeof value === 'number' && value > 0,
}

/** What to tell the user about a field whose value is not of its kind. */
const PROBLEMS: Readonly<Record<string, (field: string, value: unknown) => string>> = {
  string: field => `field '${field}' must be a string`,
  strings: field => `field '${field}' must be an array of strings`,
  seconds: (field, value) => `field '${field}' is ${JSON.stringify(value)}; give the seconds ${SECONDS[field]} as a positive number`,
}

const FIELD_KINDS: Readonly<Record<string, string>> = { name: 'string', summary: 'string', failed: 'string', argv: 'strings', baseline: 'strings', timeout: 'seconds', settle: 'seconds' }

/** Whether `value` is of `kind`, one of KINDS. */
export function isKind(kind: string, value: unknown): boolean {
  const isOfKind = KINDS[kind]
  assert(isOfKind !== undefined, `isKind was asked for ${kind}; ask for one of ${Object.keys(KINDS)}`)
  const is = isOfKind(value)
  assert(kind !== 'seconds' || !is || (typeof value === 'number' && value > 0), `isKind accepted ${JSON.stringify(value)} as seconds; accept only a positive number`)
  return is
}

/** Throws what is wrong with the first of `fields` that `settings` sets to a value its kind refuses; every field of FIELD_KINDS by default. */
export function checkFields(settings: Readonly<Record<string, unknown>>, fields: readonly string[] = Object.keys(FIELD_KINDS)) {
  assert(fields.every(field => field in FIELD_KINDS), `checkFields was asked for ${fields}; ask for fields in ${Object.keys(FIELD_KINDS)}`)
  for (const field of fields.filter(each => each in settings)) {
    const kind = FIELD_KINDS[field] ?? ''
    const problem = PROBLEMS[kind]
    assert(problem !== undefined, `${field} has kind ${kind}, which PROBLEMS lacks; add it`)
    if (!isKind(kind, settings[field])) throw new ConfigurationError(`${OVERRIDE_PATH} ${problem(field, settings[field])}`)
  }
}

/** The pattern `source` compiled with `flags`, or an error saying the project's `.overwatch.json` holds a bad one. */
export function compiled(source: string, flags: 'm' | ''): RegExp {
  assert(typeof source === 'string' && ['m', ''].includes(flags), `compiled was given ${JSON.stringify(source)} and flags ${flags}; pass a string and m or nothing`)
  let pattern: RegExp
  try {
    pattern = new RegExp(source, flags)
  } catch (error) {
    throw new ConfigurationError(`invalid regular expression in ${OVERRIDE_PATH}: ${(error as Error).message}`)
  }
  assert(pattern.source !== '' && pattern.flags === flags, `compiled ${source} to ${pattern}, not with flags ${flags}; pass them to new RegExp`)
  return pattern
}

/** The settings `.overwatch.json` gives the watchers.json entry `name`, each checked; none when it gives none. */
export function settingsOf(name: string, override: Override): WatcherSettings | undefined {
  assert(name !== '' && isKind('object', override), `settingsOf was given ${JSON.stringify(name)} and ${JSON.stringify(override)}; pass an entry's name and what readOverride returned`)
  const entries: unknown = override.watchers === undefined ? {} : override.watchers
  if (!isKind('object', entries)) throw new ConfigurationError(`${OVERRIDE_PATH} field 'watchers' is ${JSON.stringify(entries)}, not an object; key it by watchers.json names`)
  const settings: unknown = (entries as Record<string, unknown>)[name]
  if (settings === undefined) return undefined
  if (!isKind('object', settings)) throw new ConfigurationError(`${OVERRIDE_PATH} watchers.${name} is ${JSON.stringify(settings)}, not an object; give it ${SETTINGS.join(', ')}`)
  const given = settings as Record<string, unknown>
  const unknown = Object.keys(given).filter(field => !SETTINGS.includes(field)).sort()
  if (unknown.length > 0) throw new ConfigurationError(`${OVERRIDE_PATH} watchers.${name} has unknown fields ${JSON.stringify(unknown)}; use ${SETTINGS.join(', ')}`)
  if ('enabled' in given && !isKind('boolean', given.enabled)) throw new ConfigurationError(`${OVERRIDE_PATH} watchers.${name}.enabled is ${JSON.stringify(given.enabled)}${NOT_A_BOOLEAN}`)
  const env = 'env' in given ? given.env : {}
  if (!isKind('object', env) || !Object.values(env as object).every(value => isKind('string', value))) throw new ConfigurationError(`${OVERRIDE_PATH} watchers.${name}.env is ${JSON.stringify(env)}; make it an object of string values`)
  assert(Object.keys(given).every(field => SETTINGS.includes(field)), `settingsOf accepted ${Object.keys(given)} for ${name}; refuse fields outside SETTINGS`)
  return given as WatcherSettings
}

/** Throws when the top level's `enabled` is neither true nor false. */
export function checkEnabled(override: Override) {
  assert(isKind('object', override), `checkEnabled was given ${JSON.stringify(override)}; pass what readOverride returned`)
  const { enabled }: { enabled?: unknown } = override
  if (enabled !== undefined && !isKind('boolean', enabled)) throw new ConfigurationError(`${OVERRIDE_PATH} field 'enabled' is ${JSON.stringify(enabled)}${NOT_A_BOOLEAN}`)
  assert(enabled === undefined || typeof enabled === 'boolean', `enabled is ${JSON.stringify(enabled)} after its check; refuse any value but a boolean`)
}
