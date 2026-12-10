import type { EngineInterface, Timer } from 'claude-code'
import { assert } from './assert'

/** How often the watch command's process tree is read for work. */
export const SAMPLE_MS = 1000

/** The CPU seconds a process must gain between two samples to count as work, so a banner's few milliseconds do not. */
export const WORK_SECONDS = 0.25

const PROCESS_TABLE = ['ps', '-A', '-o', 'pid=,ppid=,time=']

const WRAPPER_NAME = 'overwatch'

/** Prints the shell's own pid to standard error, then becomes the watch command, so the tree below that pid is the command's. */
export const PID_WRAPPER = ['sh', '-c', 'echo $$ >&2; exec "$@"', WRAPPER_NAME]

const PID_LINE = /^(\d+)\n/

const SECONDS_PER_MINUTE = 60

const SECONDS_PER_DAY = 86_400

export type Cpu = ReadonlyMap<number, number>

export function wrapped(argv: readonly string[]): string[] {
  assert(argv.length > 0, `a watch command of ${argv.length} words cannot be wrapped; give its argv`)
  const result = [...PID_WRAPPER, ...argv]
  assert(result.slice(PID_WRAPPER.length).join('\0') === argv.join('\0'), `wrapping ${argv} changed the command; keep it whole after the wrapper`)
  return result
}

/** Splits the wrapper's pid line off a command's first piece of standard error; no pid when the piece holds none. */
export function pidOf(piece: { stream: string; text: string }): { pid: number | undefined; text: string } {
  const match = piece.stream === 'stderr' ? PID_LINE.exec(piece.text) : null
  if (match === null) return { pid: undefined, text: piece.text }
  const split = { pid: Number(match[1]), text: piece.text.slice(match[0].length) }
  assert(Number.isInteger(split.pid) && split.pid > 0, `the wrapper printed pid ${match[1]}; expect a positive whole number`)
  assert(match[0] + split.text === piece.text, `splitting the pid line off ${JSON.stringify(piece.text)} lost some text; keep every character`)
  return split
}

function secondsOf(time: string): number {
  assert(time.trim() !== '', 'ps gave an empty CPU time; read its time column')
  const [days, clock] = time.includes('-') ? time.split('-') : ['0', time]
  const seconds = Number(days) * SECONDS_PER_DAY + (clock ?? '').split(':').reduce((total, part) => total * SECONDS_PER_MINUTE + Number(part), 0)
  assert(Number.isFinite(seconds) && seconds >= 0, `ps gave CPU time ${time}, which is no time; read each part as a number of at least zero`)
  return seconds
}

/** The CPU seconds of each process at or below root in a `ps -o pid=,ppid=,time=` table. */
export function cpuOfTree(table: string, root: number): Cpu {
  assert(Number.isInteger(root) && root > 0, `the tree of pid ${root} was asked for; give the positive whole number the wrapper printed`)
  const rows = table.split('\n').flatMap(line => {
    const [pid, parent, time] = line.trim().split(/\s+/)
    return pid === undefined || parent === undefined || time === undefined ? [] : [{ pid: Number(pid), parent: Number(parent), seconds: secondsOf(time) }]
  })
  const included = new Set([root])
  let grew = true
  while (grew) {
    grew = false
    for (const { pid, parent } of rows) {
      if (!included.has(pid) && included.has(parent)) {
        included.add(pid)
        grew = true
      }
    }
  }
  const tree = new Map(rows.filter(row => included.has(row.pid)).map(row => [row.pid, row.seconds]))
  assert([...tree.keys()].every(pid => included.has(pid)) && tree.size <= rows.length, `the tree of ${root} holds a process that is not below it, or more than the table`)
  return tree
}

/** Whether any process in after gained WORK_SECONDS of CPU since before; a process new since before counts all its time. */
export function didWork(before: Cpu, after: Cpu): boolean {
  assert(before instanceof Map && after instanceof Map, 'didWork compares two readings of a process tree; read each with cpuOfTree')
  const isWork = [...after].some(([pid, seconds]) => seconds - (before.get(pid) ?? 0) >= WORK_SECONDS)
  assert(!isWork || after.size > 0, `a tree of ${after.size} processes did work (${isWork}); count only the processes that were read`)
  return isWork
}

/** Calls onWork each time the tree below pid does work between two samples; the returned function stops the sampling. */
export function watchWork($: EngineInterface, pid: number, onWork: () => void): () => void {
  let isStopped = false
  let timer: Timer | undefined
  let before: Cpu | undefined
  const sample = async () => {
    assert(Number.isInteger(pid) && pid > 0, `the sampling of pid ${pid} runs; sample only a pid the wrapper printed`)
    try {
      const { stdout } = await $.process.run(PROCESS_TABLE)
      if (isStopped) return
      const after = cpuOfTree(stdout, pid)
      if (before !== undefined && didWork(before, after)) onWork()
      before = after
    } catch (error) {
      if (!isStopped) $.ui.log(`overwatch: could not read the process table: ${String(error)}`, { to: 'debug' })
    }
    if (!isStopped) timer = $.clock.after(SAMPLE_MS, () => void sample())
    assert(isStopped || timer !== undefined, `the sampling of ${pid} is running and scheduled no next sample; ask the clock for one`)
  }
  timer = $.clock.after(SAMPLE_MS, () => void sample())
  assert(timer !== undefined, `the clock gave ${typeof timer} for the sampling of ${pid}; $.clock.after must return a timer`)
  return () => {
    isStopped = true
    timer?.cancel()
    assert(isStopped, `the sampling of ${pid} runs on after it was stopped`)
  }
}
