/** How a Claude Code session talks to its project's overwatch daemon: what it sends, and what it does when it cannot. */
import type { On } from 'claude-code'
import { expect, mock, test } from 'claude-code/testing'
import { assert } from '../hooks/assert'
import { SOCKET, ended, gatingProject, start } from './fixtures/gating'

type Ran = { exitCode: number; stdout: string }
type Body = { op: string; event?: { hook_event_name: string } }
/** Whether the daemon fails the request body, the count-th it has been sent of its kind. */
type Fails = (body: Body, count: number) => boolean

/**
 * A session whose connect answers ran, and whose daemon fails the requests fails picks and answers the rest with
 * nothing to say, holding each follow request for the whole wait, as engine/daemon.py does when nothing changes.
 */
function session(on: On, ran: Ran, fails: Fails = () => false) {
  assert(typeof fails === 'function', `fails ${typeof fails} must say which requests fail`)
  assert(ran.stdout === '' || JSON.parse(ran.stdout) !== null, `connect output ${ran.stdout} must be JSON`)
  const clock = mock.clock(on)
  const connected: string[][] = []
  const asked: Body[] = []
  const toasts: string[] = []
  const calls: string[] = []
  on('process.run', ($, e) => {
    connected.push([...e.argv])
    return { value: { ...ran, stderr: ran.exitCode === 0 ? '' : 'python3: no such file', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  on('http.fetch', async ($, e) => {
    const body = JSON.parse(String(e.init?.body)) as Body
    asked.push(body)
    if (fails(body, asked.filter(each => each.op === body.op).length)) return { deny: 'connect ENOENT' }
    if (body.op === 'follow') await clock.sleep(30_000)
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(body.op === 'follow' ? { generation: 0, unchanged: true } : { output: {} }) } }
  })
  on('session.id', () => ({ value: 's1' }))
  on('ui.status', () => ({ value: undefined }))
  on('ui.toast', ($, e) => { toasts.push(e.text); return { value: undefined } })
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('session.end', ($, e) => ({ sessionId: e.sessionId }))
  on('tool.call', ($, e) => { calls.push(e.tool); return { result: 'ok' } })
  on('turn.complete', ($, e) => { calls.push('complete'); return { text: e.answer } })
  return { clock, connected, asked, toasts, calls }
}

const LINKED = { exitCode: 0, stdout: JSON.stringify({ project: '/repo', socket: SOCKET }) }

test('a session outside a git repository asks no daemon and leaves every tool to run', async ($, on) => {
  const { clock, connected, asked, calls } = session(on, { exitCode: 0, stdout: '{}' })
  await $.session.start(start)
  await $.tool.call({ tool: 'Edit', file_path: '/repo/a.py', old_string: 'a', new_string: 'b' })
  await $.turn.complete(ended)
  await clock.advance(1000)
  expect(connected).toEqual([['python3', expect.stringMatching(/\/engine\/daemon\.py$/), 'connect', '/repo']])
  expect(asked).toEqual([])
  expect(calls).toEqual(['Edit', 'complete'])
})

test('each event names the session, its directory and Claude, and only an edit is sent after it runs', async ($, on) => {
  const { clock, events } = gatingProject(on)
  await $.session.start(start)
  await $.tool.call({ tool: 'Read', file_path: '/repo/a.py' })
  await $.tool.call({ tool: 'Edit', file_path: '/repo/a.py', old_string: 'a', new_string: 'b' })
  await clock.advance(100)
  expect(events.map(event => [event!.hook_event_name, event!.tool_name])).toEqual([
    ['SessionStart', undefined], ['PreToolUse', 'Read'], ['PreToolUse', 'Edit'], ['PostToolUse', 'Edit'],
  ])
  expect(events.every(event => event!.session_id === 's1' && event!.integration === 'claude')).toBe(true)
  expect(events[3]).toMatchObject({ cwd: '/repo', tool_input: { file_path: '/repo/a.py', old_string: 'a', new_string: 'b' } })
  const ending = $.session.end({ reason: 'prompt_input_exit', sessionId: 's1', resume: { id: 's1' } })
  await clock.advance(1000)
  await ending
})

test('a daemon that stopped is connected to again and asked once more', async ($, on) => {
  const { clock, connected, asked, toasts, calls } = session(on, LINKED, (body, count) => body.op === 'event' && count === 1)
  await $.session.start(start)
  await clock.advance(100)
  expect(connected.length).toBe(2)
  expect(asked.filter(body => body.op === 'event').length).toBe(2)
  await $.tool.call({ tool: 'Read', file_path: '/repo/a.py' })
  expect(calls).toEqual(['Read'])
  expect(toasts).toEqual([])
  const ending = $.session.end({ reason: 'prompt_input_exit', sessionId: 's1', resume: { id: 's1' } })
  await clock.advance(1000)
  await ending
})

test('a daemon that cannot be started is told, and the session goes on without it', async ($, on) => {
  const { clock, asked, toasts, calls } = session(on, { exitCode: 1, stdout: '' })
  await $.session.start(start)
  await $.tool.call({ tool: 'Edit', file_path: '/repo/a.py', old_string: 'a', new_string: 'b' })
  await clock.advance(1000)
  expect(toasts).toEqual([expect.stringContaining('python3: no such file')])
  expect(asked).toEqual([])
  expect(calls).toEqual(['Edit'])
})

test('a tool call the daemon cannot answer is told and runs as it would without overwatch', async ($, on) => {
  const { clock, toasts, calls } = session(on, LINKED, body => body.event?.hook_event_name === 'PreToolUse')
  await $.session.start(start)
  await clock.advance(100)
  await $.tool.call({ tool: 'Read', file_path: '/repo/a.py' })
  expect(calls).toEqual(['Read'])
  expect(toasts).toEqual([expect.stringContaining("could not check Read's call")])
  const ending = $.session.end({ reason: 'prompt_input_exit', sessionId: 's1', resume: { id: 's1' } })
  await clock.advance(1000)
  await ending
})

test('an ended session stops following its daemon', async ($, on) => {
  const { clock, asked } = session(on, LINKED)
  await $.session.start(start)
  await clock.advance(100)
  await $.session.end({ reason: 'prompt_input_exit', sessionId: 's1', resume: { id: 's1' } })
  await clock.advance(1000)
  const follows = asked.filter(body => body.op === 'follow').length
  await clock.advance(120_000)
  expect(follows).toBeGreaterThan(0)
  expect(asked.filter(body => body.op === 'follow').length).toBe(follows)
})

const DISCARDED = 'overwatch: TCR discarded your last edit'
const REVERT_ANSWER = { hookSpecificOutput: { hookEventName: 'PostToolUse', additionalContext: DISCARDED }, overwatch: { status: 'overwatch: failing', guarded: true, waking: true, signature: 'red', reverted: true } }
const GREEN_ANSWER = { overwatch: { status: 'overwatch: passing', guarded: false, waking: false, signature: null } }

test('a notice that TCR discarded the edit reaches the agent when a green answer follows within the quiet time', async ($, on) => {
  const clock = mock.clock(on)
  const appended: string[] = []
  let edits = 0
  on('process.run', () => ({ value: { ...LINKED, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }))
  on('http.fetch', async ($, e) => {
    const body = JSON.parse(String(e.init?.body)) as Body
    if (body.op === 'follow') await clock.sleep(30_000)
    const answer = body.op === 'event' && body.event?.hook_event_name === 'PostToolUse' ? (edits++ === 0 ? REVERT_ANSWER : GREEN_ANSWER) : {}
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(body.op === 'follow' ? { generation: 0, unchanged: true } : { output: answer }) } }
  })
  on('session.id', () => ({ value: 's1' }))
  on('ui.status', () => ({ value: undefined }))
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('session.end', ($, e) => ({ sessionId: e.sessionId }))
  on('turn.start', ($, e) => ({ turnId: e.turnId }))
  on('tool.call', () => ({ result: 'ok' }))
  on('session.append', ($, e, next) => { appended.push(JSON.stringify(e.message)); return next(e) })
  await $.session.start(start)
  await $.turn.start({ text: 'edit', turnId: 't1' })
  await $.tool.call({ tool: 'Edit', file_path: '/repo/a.py', old_string: 'a', new_string: 'b' })
  await $.tool.call({ tool: 'Edit', file_path: '/repo/a.py', old_string: 'b', new_string: 'c' })
  await clock.advance(1000)
  expect(appended).toEqual([expect.stringContaining(DISCARDED)])
  const ending = $.session.end({ reason: 'prompt_input_exit', sessionId: 's1', resume: { id: 's1' } })
  await clock.advance(1000)
  await ending
})
