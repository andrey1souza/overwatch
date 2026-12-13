/**
 * A Claude Code session connected to a scripted overwatch daemon, for the tests of what the session does with the
 * engine's answers. The daemon answers as engine/daemon.py does, in shape: a check fails while its report is not
 * its passing one, a Stop is blocked while any check fails, Publish is denied while zanity fails, and follow hands
 * on each failure once a session start, a standing one in the session start's own answer, and each recovery,
 * waking the agent for a failure when the session edited since the last result. Each check's watcher first reports
 * its passing result, then a second later its current one, and again a second after each change the test makes and
 * each edit of the session's, as a watcher rerunning on a change does. engine/daemon.py's own tests hold the engine
 * to what it decides.
 */
import type { On } from 'claude-code'
import { mock } from 'claude-code/testing'
import { assert } from '../../hooks/assert'

export const start = { cwd: '/repo', surface: 'terminal' as const, isInteractive: true }
export const ended = { turnId: 't1', answer: '', durationMs: 1, isAborted: false, reason: 'answer' as const }
export const SOCKET = '/data/daemon-0123456789abcdef0123.sock'
const ZANITY_CLEAN = 'zanity: checked 1 file, no issues found.\n'
const ZIG_PASSING = 'Build Summary: 3/3 steps succeeded; 1/1 tests passed\n'
const REPORT_MS = 1000
const TICK_MS = 100

type ProjectOptions = { withZig?: boolean }
type Check = { name: string; passing: string; output: string; report: string | undefined }
type Event = { hook_event_name: string; tool_name?: string; session_id: string; integration: string }
type Body = { op: string; since?: number; wait?: number; event?: Event }
type Clock = { sleep: (ms: number) => Promise<void> }

/** The daemon of a session in /repo, scripted as the file's comment says, with the events it was asked about. */
class ScriptedDaemon {
  readonly events: Event[] = []
  generation = 0
  output: Record<string, unknown> = {}
  isEdited = false
  isEnded = false
  private readonly told = new Set<string>()
  private readonly checks: Check[]
  private readonly clock: Clock

  constructor(checks: Check[], clock: Clock) {
    assert(checks.length > 0, `a daemon with checks ${JSON.stringify(checks)} has nothing to run; give it one`)
    assert(new Set(checks.map(check => check.name)).size === checks.length, `checks ${checks.map(check => check.name)} must have distinct names`)
    this.checks = checks
    this.clock = clock
  }

  /** The checks whose latest report fails, only the one named only when given. */
  failing(only?: string) {
    const failed = this.checks.filter(check => check.report !== undefined && check.report !== check.passing && (only === undefined || check.name === only))
    assert(only === undefined || failed.length <= 1, `${failed.length} checks are named ${only}`)
    assert(failed.every(check => check.report !== undefined), `failing checks ${failed.map(check => check.name)} have no report`)
    return failed
  }

  /** Why the engine refuses an action while the failed checks fail, as engine/messages.py gate_reason words it. */
  reason(failed: Check[]) {
    assert(failed.length > 0, `a reason was asked for the failures ${JSON.stringify(failed)}; give it the failing checks`)
    const lines = failed.map(check => `- ${check.name}: ${check.report!.trim()}`)
    assert(lines.every(line => !line.includes('\n')), `reason lines ${JSON.stringify(lines)} must give each check one line`)
    return 'overwatch: this action is guarded while relevant checks fail:\n' + lines.join('\n')
      + '\nInspection, edits, and check commands remain available. Rerun the checks after repairing the failure.'
  }

  /** The overwatch part of an answer: the status line and whether a check guards, waking when waking. */
  report(waking = false) {
    const names = this.failing().map(check => check.name)
    assert(typeof waking === 'boolean', `waking ${String(waking)} must be true or false`)
    const report = { status: names.length > 0 ? `overwatch: ${names.join(', ')} failing` : 'overwatch: passing', guarded: names.length > 0, waking }
    assert(report.guarded === names.length > 0, `the report ${JSON.stringify(report)} disagrees with failing ${names}`)
    return report
  }

  /** Takes report as check's latest, handing a failure on once a session start, and a recovery, to the follower. */
  publish(check: Check, report: string) {
    assert(this.checks.includes(check), `${check.name} is no check of this daemon's`)
    assert(report !== '', `${check.name} reported ${JSON.stringify(report)}; a watcher reports a summary`)
    const before = check.report
    check.report = report
    if (before === undefined) return
    const isFailed = report !== check.passing
    const signature = `${check.name}:${report}`
    if (isFailed ? this.told.has(signature) : before === check.passing) return
    if (isFailed) this.told.add(signature)
    else for (const each of [...this.told].filter(each => each.startsWith(`${check.name}:`))) this.told.delete(each)
    const text = isFailed ? `overwatch: ${check.name} fails:\n${report}` : `overwatch: ${check.name} passes again.`
    this.output = { hookSpecificOutput: { hookEventName: 'Follow', additionalContext: text }, overwatch: this.report(isFailed && this.isEdited) }
    this.isEdited = false
    this.generation += 1
  }

  /** Has check's watcher report its current output a second from now. */
  reportLater(check: Check) {
    assert(this.checks.includes(check), `${check.name} is no check of this daemon's`)
    assert(check.output !== '', `${check.name} would report ${JSON.stringify(check.output)}; set a summary`)
    void this.clock.sleep(REPORT_MS).then(() => this.publish(check, check.output))
  }

  /** The daemon's answer to a session start: it runs the checks it has not run yet, and tells of those failing now. */
  start() {
    this.isEnded = false
    this.told.clear()
    // A daemon already running keeps its watchers' results; one started for the session runs them first.
    for (const check of this.checks.filter(check => check.report === undefined)) {
      this.publish(check, check.passing)
      this.reportLater(check)
    }
    const failed = this.failing()
    for (const check of failed) this.told.add(`${check.name}:${check.report}`)
    assert(this.checks.every(check => check.report !== undefined), 'a started daemon has a check that never reported')
    if (failed.length === 0) return { output: { overwatch: this.report() } }
    return { output: { hookSpecificOutput: { hookEventName: 'SessionStart', additionalContext: this.reason(failed) }, overwatch: this.report() } }
  }

  /** The daemon's answer to event, as engine/daemon.py's event op gives it. */
  answer(event: Event) {
    assert(event.session_id === 's1' && event.integration === 'claude', `the event ${JSON.stringify(event)} is not the Claude session's`)
    this.events.push(event)
    assert(this.events.at(-1) === event, 'the event asked was not recorded last')
    switch (event.hook_event_name) {
      case 'SessionStart':
        return this.start()
      case 'PostToolUse':
        this.isEdited = true
        for (const check of this.checks) this.reportLater(check)
        return { output: {} }
      case 'PreToolUse':
        if (event.tool_name !== 'Publish' || this.failing('zanity').length === 0) return { output: {} }
        return { output: { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: this.reason(this.failing('zanity')) } } }
      case 'Stop':
        return { output: this.failing().length > 0 ? { decision: 'block', reason: this.reason(this.failing()), overwatch: this.report() } : { overwatch: this.report() } }
      default:
        return { output: {} }
    }
  }

  /** The daemon's answer to a follow request: the result published after since, or that none came within wait seconds. */
  async follow(since: number, wait: number) {
    assert(since >= 0 && wait >= 0, `follow was asked since ${since} for ${wait}s`)
    assert(since <= this.generation, `follow was asked since ${since}, after the latest generation ${this.generation}`)
    for (let waited = 0; this.generation <= since; waited += TICK_MS) {
      // An ended session's follower is answered after a tick, so it stops with the clock rather than spinning.
      if (waited >= wait * 1000 || (this.isEnded && waited > 0)) return { generation: since, unchanged: true }
      await this.clock.sleep(TICK_MS)
    }
    return { generation: this.generation, output: this.output }
  }
}

/** A session in /repo whose daemon's checks are set by the test, with the prompts and tool calls it records. */
export function gatingProject(on: On, options: ProjectOptions = {}) {
  const { withZig = false } = options
  assert(typeof withZig === 'boolean', `withZig ${String(withZig)} must be true or false`)
  mock.session(on)
  const clock = mock.clock(on)
  const calls: string[] = []
  const prompts: string[] = []
  const zanity: Check = { name: 'zanity', passing: ZANITY_CLEAN, output: 'zanity: 0 errors and 29 warnings in 1 of 1 files\n', report: undefined }
  const zig: Check = { name: 'zig', passing: ZIG_PASSING, output: 'Build Summary: 2/3 steps succeeded (1 failed); 0/1 tests passed (1 failed)\n', report: undefined }
  const daemon = new ScriptedDaemon(withZig ? [zig, zanity] : [zanity], clock)

  on('process.run', ($, e) => {
    assert(e.argv[0] === 'python3' && e.argv[2] === 'connect', `the session ran ${e.argv.join(' ')}; it runs only daemon.py connect`)
    return { value: { exitCode: 0, stdout: JSON.stringify({ project: '/repo', socket: SOCKET }), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  on('http.fetch', async ($, e) => {
    assert(e.init?.socketPath === SOCKET && e.init.method === 'POST', `the session fetched ${e.url} over ${e.init?.socketPath}; it posts to its daemon's socket`)
    const body = JSON.parse(String(e.init.body)) as Body
    const reply = body.op === 'follow' ? await daemon.follow(body.since ?? 0, body.wait ?? 0) : daemon.answer(body.event!)
    return { value: { status: 200, ok: true, headers: { 'content-type': 'application/json' }, text: JSON.stringify(reply) } }
  })
  on('session.id', () => ({ value: 's1' }))
  on('ui.status', () => ({ value: undefined }))
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('session.cwd', () => ({ value: '/repo' }))
  on('session.end', ($, e) => { daemon.isEnded = true; return { sessionId: e.sessionId } })
  on('turn.start', ($, e) => ({ turnId: e.turnId }))
  on('turn.complete', ($, e) => { calls.push('complete'); return { text: e.answer } })
  on('tool.call', ($, e) => { calls.push(e.tool); return { result: 'ok' } })
  on('prompt.submit', ($, e) => { prompts.push(e.text); return { text: e.text } })

  const setReport = (report: string) => { zanity.output = report; daemon.reportLater(zanity) }
  const setZigReport = (report: string) => { zig.output = report; daemon.reportLater(zig) }
  const repair = () => setReport(ZANITY_CLEAN)
  const tell = (output: Record<string, unknown>) => { daemon.output = output; daemon.generation += 1 }
  return { clock, calls, prompts, events: daemon.events, setReport, setZigReport, repair, tell }
}
