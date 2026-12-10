import type { EngineInterface, Timer } from 'claude-code'
import { assert } from './assert'
import { pidOf, watchWork } from './activity'
import { QUIET_MS, deliver } from './delivery'
import { isTimedOut, lastBuild, readReport, readStreamed, timeoutMs, timeoutReport, type Report, type Watcher } from './watchers'
import type { LiveWatcher, Run } from './state'

export function startDeadline($: EngineInterface, { live, watcher }: Run, expired: () => void) {
  const previous = live.deadline
  previous?.cancel()
  live.deadline = $.clock.after(timeoutMs(watcher), () => {
    live.deadline = undefined
    expired()
  })
  assert(live.deadline !== undefined, `the clock gave ${typeof live.deadline} for ${live.key}'s deadline; $.clock.after must return a timer`)
  assert(live.deadline !== previous, `${live.key}'s deadline ${typeof previous} was not replaced; start a new timer each time`)
}

export function stopDeadline(live: LiveWatcher) {
  const stopped = live.deadline
  stopped?.cancel()
  live.deadline = undefined
  assert(live.deadline === undefined, `${live.key} still has a deadline after it stopped waiting`)
  assert(stopped === undefined || typeof stopped.cancel === 'function', `${live.key}'s deadline ${typeof stopped} cannot be cancelled; keep the timer the clock gave`)
}

export type Stream = { add: (text: string) => void; track: (pid: number) => void; output: () => string; stop: () => void }

function expired(watcher: Watcher, output: string): { output: string; timedOut: Report } {
  const unfinished = lastBuild(watcher, output).remaining
  const timedOut = timeoutReport(watcher, unfinished)
  assert(unfinished.length <= output.length, `${watcher.name}'s unfinished build of ${unfinished.length} characters is longer than its ${output.length} of output`)
  assert(isTimedOut(timedOut), `${watcher.name}'s report ${timedOut.summary} for an expired deadline is no timeout; build it with timeoutReport`)
  return { output: unfinished, timedOut }
}

function completeLines(unscanned: string, text: string): { lines: string; partial: string } {
  const joined = unscanned + text
  const end = joined.lastIndexOf('\n') + 1
  const split = { lines: joined.slice(0, end), partial: joined.slice(end) }
  assert(split.lines + split.partial === joined, `splitting ${joined.length} characters lost some; keep every one`)
  assert(!split.partial.includes('\n'), `the partial line ${JSON.stringify(split.partial)} holds a complete line; split after the last new line`)
  return split
}

/** Gives the stream each piece a watch command writes, taking the pid the wrapper prints first for the stream to track. */
export async function feed(child: AsyncIterable<{ stream: string; text: string }>, stream: Stream) {
  assert(typeof child[Symbol.asyncIterator] === 'function', `${typeof child} gives no pieces to read; pass the stream $.process.spawn returned`)
  assert(stream.output() === '', `the stream holds ${JSON.stringify(stream.output())} before the command wrote; give it a fresh stream`)
  let isFirst = true
  for await (const piece of child) {
    const { pid, text } = isFirst ? pidOf(piece) : { pid: undefined, text: piece.text }
    isFirst = false
    if (pid !== undefined) stream.track(pid)
    if (text !== '') stream.add(text)
  }
  assert(!isFirst || stream.output() === '', `the command wrote nothing but the stream holds ${stream.output().length} characters; hand it only the command's own`)
}

type Work = { changed: (isMoved?: boolean) => void; track: (pid: number) => void; clear: () => void; stop: () => void }

/**
 * Restarts the deadline once the watch command's work shows a run began: the first work with no deadline running, or
 * the first after a change has gone quiet. A change nobody told the plugin of shows as work alone.
 */
function workOf($: EngineInterface, { live }: Run, wait: () => void): Work {
  assert(typeof wait === 'function' && live.deadline === undefined, `${live.key} watches for work with ${typeof wait} to start its deadline and ${typeof live.deadline} already running; give a function and no deadline`)
  let isDue = false
  let quiet: Timer | undefined
  let stopSampling: (() => void) | undefined
  const started = () => {
    assert(live.changed !== undefined, `${live.key} saw its watch command work after its stream stopped; stop the sampling with the stream`)
    if (live.deadline === undefined || isDue) {
      isDue = false
      wait()
    }
    assert(live.deadline !== undefined, `${live.key} saw its watch command work and waits for no report; start a deadline`)
  }
  const changed = (isMoved?: boolean) => {
    assert(isMoved === undefined || typeof isMoved === 'boolean', `${live.key} heard of a change with moved ${typeof isMoved}; give true for a moved head or nothing`)
    if (isMoved === true && live.deadline !== undefined) wait()
    quiet?.cancel()
    quiet = $.clock.after(QUIET_MS, () => { isDue = true })
    assert(quiet !== undefined, `the clock gave ${typeof quiet} for ${live.key}'s quiet after a change; $.clock.after must return a timer`)
  }
  const track = (pid: number) => {
    assert(Number.isInteger(pid) && pid > 0, `${live.key} was told to track pid ${pid}; give the positive whole number the wrapper printed`)
    stopSampling?.()
    stopSampling = watchWork($, pid, started)
    assert(stopSampling !== undefined, `${live.key} tracks pid ${pid} with no way to stop; keep what watchWork gave`)
  }
  const clear = () => {
    assert(typeof isDue === 'boolean', `${live.key}'s wait for work is ${typeof isDue}; keep it true or false`)
    isDue = false
    assert(!isDue, `${live.key} still waits for work after its report; clear what a change armed`)
  }
  const stop = () => {
    assert(stopSampling === undefined || typeof stopSampling === 'function', `${live.key} stops sampling with ${typeof stopSampling}; keep the stopper watchWork gave`)
    stopSampling?.()
    quiet?.cancel()
    clear()
    assert(!isDue, `${live.key} still waits for work after its sampling stopped; clear it`)
  }
  assert([changed, track, clear, stop].every(each => typeof each === 'function'), `${live.key}'s watch for work lacks a handler; give changed, track, clear and stop`)
  return { changed, track, clear, stop }
}

export function streamOf($: EngineInterface, run: Run): Stream {
  const { live, watcher } = run
  assert(live.deadline === undefined, `${live.key} starts a stream while it still waits for a report; stop its deadline first`)
  assert(live.changed === undefined, `${live.key} starts a stream while another hears of changes; stop that one first`)
  let output = ''
  let unscanned = ''
  let timedOut: Report | undefined
  let flush: Timer | undefined
  const readSoon = () => {
    const previous = flush
    previous?.cancel()
    flush = $.clock.after(QUIET_MS, () => {
      const { report, rest } = readStreamed(watcher, output)
      output = rest
      const result = timedOut ?? report
      timedOut = undefined
      if (result !== undefined) void deliver($, run, result)
    })
    assert(flush !== undefined, `the clock gave ${typeof flush} for ${live.key}'s read; $.clock.after must return a timer`)
    assert(flush !== previous, `${live.key}'s read timer ${typeof previous} was not replaced; start a new one each time`)
  }
  const wait = () => {
    startDeadline($, run, () => {
      ;({ output, timedOut } = expired(watcher, output))
      readSoon()
    })
    assert(live.deadline !== undefined, `${live.key} began waiting with no deadline; start one`)
    assert(timeoutMs(watcher) > 0, `${live.key} waits ${timeoutMs(watcher)}ms for a report; give the watcher a positive timeout`)
  }
  const work = workOf($, run, wait)
  live.changed = work.changed
  wait()
  const add = (text: string) => {
    output += text
    const { lines, partial } = completeLines(unscanned, text)
    unscanned = partial
    if (readReport(watcher, lines) !== undefined) {
      stopDeadline(live)
      timedOut = undefined
      work.clear()
    }
    readSoon()
    assert(flush !== undefined, `${live.key} took ${text.length} characters but scheduled no read of them; read after each chunk`)
    assert(output.endsWith(text), `${live.key}'s output does not end with the chunk it just took; append each chunk`)
  }
  const stop = () => {
    work.stop()
    flush?.cancel()
    live.changed = undefined
    stopDeadline(live)
    assert(live.changed === undefined, `${live.key} still hears of changes after its stream stopped; clear live.changed`)
    assert(live.deadline === undefined, `${live.key} still waits for a report after its stream stopped; stop its deadline`)
  }
  return { add, track: work.track, output: () => output, stop }
}
