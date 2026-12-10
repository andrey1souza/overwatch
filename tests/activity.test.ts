/** Reading a watch command's work from `ps`: the pid it prints first, the tree below it, and what counts as work. */
import { expect, test } from 'claude-code/testing'
import { WORK_SECONDS, cpuOfTree, didWork, pidOf, wrapped } from '../hooks/activity'

const MAC_TABLE = `    1     0 233:02.71
  100     1   0:00.04
  101   100   1:05.50
  202     1   9:59.99
`

const LINUX_TABLE = `    1     0 00:00:09
  100     1 00:00:00
  101   100 1-02:03:04
  202     1 00:09:59
`

test('the tree below the watch command holds its descendants and no other process', () => {
  expect(cpuOfTree(MAC_TABLE, 100)).toEqual(new Map([[100, 0.04], [101, 65.5]]))
  expect(cpuOfTree(LINUX_TABLE, 100)).toEqual(new Map([[100, 0], [101, 93_784]]))
})

test('a few milliseconds of CPU, a banner, is no work and a compile is', () => {
  const idle = cpuOfTree(MAC_TABLE, 100)
  const banner = new Map(idle).set(100, 0.04 + WORK_SECONDS / 10)
  const compile = new Map(idle).set(101, 65.5 + WORK_SECONDS)
  const started = new Map(idle).set(102, WORK_SECONDS)
  expect([didWork(idle, idle), didWork(idle, banner), didWork(idle, compile), didWork(idle, started)]).toEqual([false, false, true, true])
})

test('the pid line is split off the first piece of standard error only', () => {
  expect(pidOf({ stream: 'stderr', text: '4242\nwarning: slow\n' })).toEqual({ pid: 4242, text: 'warning: slow\n' })
  expect(pidOf({ stream: 'stdout', text: '4242\n' })).toEqual({ pid: undefined, text: '4242\n' })
  expect(pidOf({ stream: 'stderr', text: 'error: no pid\n' })).toEqual({ pid: undefined, text: 'error: no pid\n' })
})

test('the wrapper keeps the whole command', () => {
  expect(wrapped(['zig', 'build', '--watch']).slice(-3)).toEqual(['zig', 'build', '--watch'])
})
