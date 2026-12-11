import { expect, mock, test } from 'claude-code/testing'
import { unwrapped } from './fixtures/watchers'
import { CHECKERS } from '../hooks/watchers'

const start = { cwd: '/repo', surface: 'terminal' as const, isInteractive: true }
const PASSING = 'Build Summary: 4/4 steps succeeded; 48/48 tests passed\n'

test('.overwatch.json settings under watchers configure each entry by name', async ($, on) => {
  const clock = mock.clock(on)
  mock.env(on, { PATH: '/usr/bin' })
  const override = {
    watchers: {
      zanity: { enabled: false },
      git: { env: { OVERWATCH_GIT_INTERVAL: '300' } },
      zig: { argv: ['zig', 'build', 'test', '--watch'], env: { ZIG_GLOBAL_CACHE_DIR: '/tmp/zig' } },
    },
  }
  const spawned: { argv: string[]; env?: Record<string, string> }[] = []
  on('fs.read', ($, e) => (e.path === '/repo/.overwatch.json' ? { value: JSON.stringify(override) } : { deny: 'no such file' }))
  on('fs.exists', ($, e) => ({ value: ['/repo/.git', '/repo/build.zig', '/usr/bin/zanity', '/usr/bin/git'].includes(e.path) }))
  on('process.spawn', async function* ($, e) {
    spawned.push({ argv: unwrapped(e.argv), ...(e.env === undefined ? {} : { env: { ...e.env } }) })
    yield { stream: 'stdout' as const, text: unwrapped(e.argv)[0] === 'sh' ? 'up to date with origin/main\n' : PASSING }
    await clock.sleep(600_000)
    return { value: { code: 0, signal: null } }
  })
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  await $.session.start(start)
  await clock.advance(1000)
  const git = CHECKERS.find(checker => checker.name === 'git')!
  expect(spawned.find(each => each.argv[0] === 'zig')).toEqual({ argv: ['zig', 'build', 'test', '--watch'], env: { ZIG_GLOBAL_CACHE_DIR: '/tmp/zig' } })
  expect(spawned.find(each => each.argv[0] === 'sh')).toEqual({ argv: [...git.argv!], env: { OVERWATCH_GIT_INTERVAL: '300' } })
  expect(spawned.map(each => each.argv[0]).sort()).toEqual(['sh', 'zig'])
})

test('a watchers entry turned off gives way to the next alternative of its language', async ($, on) => {
  const clock = mock.clock(on)
  mock.env(on, { PATH: '/usr/bin' })
  const spawned: string[][] = []
  on('fs.read', ($, e) => (e.path === '/repo/.overwatch.json' ? { value: JSON.stringify({ watchers: { vitest: { enabled: false } } }) } : { deny: 'no such file' }))
  on('fs.exists', ($, e) => ({ value: ['/repo/.git', '/repo/node_modules/.bin/vitest', '/repo/bun.lock'].includes(e.path) }))
  on('process.spawn', async function* ($, e) {
    spawned.push(unwrapped(e.argv))
    yield { stream: 'stdout' as const, text: ' 0 fail\n' }
    await clock.sleep(600_000)
    return { value: { code: 0, signal: null } }
  })
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  await $.session.start(start)
  await clock.advance(1000)
  expect(spawned).toEqual([['bun', 'test', '--watch']])
})

const OVERRIDE_FILE = '/repo/.overwatch.json'
const NAME = ".overwatch.json"
const SETTINGS_LIST = 'enabled, argv, baseline, summary, failed, env, timeout, settle'
const AS_SECONDS = 'as a positive number'
const TIMEOUT_SECONDS = `give the seconds a check may run ${AS_SECONDS}`
const SETTLE_SECONDS = `give the seconds a watch command must stay inactive to have settled ${AS_SECONDS}`
const PATTERN_ERROR = `invalid regular expression in ${NAME}: `
const NOT_A_BOOLEAN = ', not a boolean; set it to true or false'

const INVALID_OVERRIDES: [string, string, ...string[]][] = [
  ['invalid JSON', 'not json', `could not read ${OVERRIDE_FILE}: `, '; fix the JSON in it'],
  ['an array', '[]', `${OVERRIDE_FILE} must contain a JSON object`],
  ['null', 'null', `${OVERRIDE_FILE} must contain a JSON object`],
  ['argv of a string', '{"argv": "zig"}', `${NAME} field 'argv' must be an array of strings`],
  ['argv with a number', '{"argv": ["zig", 1]}', `${NAME} field 'argv' must be an array of strings`],
  ['baseline of a string', '{"baseline": "zig"}', `${NAME} field 'baseline' must be an array of strings`],
  ['a name that is a number', '{"name": 1}', `${NAME} field 'name' must be a string`],
  ['a summary that is a number', '{"summary": 1}', `${NAME} field 'summary' must be a string`],
  ['a failed that is a list', '{"failed": []}', `${NAME} field 'failed' must be a string`],
  ['a boolean timeout', '{"timeout": true}', `${NAME} field 'timeout' is true`, TIMEOUT_SECONDS],
  ['a zero timeout', '{"timeout": 0}', `${NAME} field 'timeout' is 0`, TIMEOUT_SECONDS],
  ['a negative timeout', '{"timeout": -1}', `${NAME} field 'timeout' is -1`, TIMEOUT_SECONDS],
  ['a string timeout', '{"timeout": "1s"}', `${NAME} field 'timeout' is "1s"`, TIMEOUT_SECONDS],
  ['a boolean settle', '{"settle": true}', `${NAME} field 'settle' is true`, SETTLE_SECONDS],
  ['an enabled that is a string', '{"enabled": "no"}', `${NAME} field 'enabled' is "no"${NOT_A_BOOLEAN}`],
  ['watchers that is a list', '{"watchers": []}', `${NAME} field 'watchers' is [], not an object; key it by watchers.json names`],
  ['a watchers entry that is a list', '{"watchers": {"zig": []}}', `${NAME} watchers.zig is [], not an object; give it ${SETTINGS_LIST}`],
  ['an unknown field', '{"watchers": {"zig": {"interval": 5}}}', `${NAME} watchers.zig has unknown fields ["interval"]; use ${SETTINGS_LIST}`],
  ['an entry enabled that is a string', '{"watchers": {"zig": {"enabled": "no"}}}', `${NAME} watchers.zig.enabled is "no"${NOT_A_BOOLEAN}`],
  ['an env value that is a number', '{"watchers": {"zig": {"env": {"A": 1}}}}', `${NAME} watchers.zig.env is `, '; make it an object of string values'],
  ['an env that is a list', '{"watchers": {"zig": {"env": []}}}', `${NAME} watchers.zig.env is []; make it an object of string values`],
  ['an entry argv that is a string', '{"watchers": {"zig": {"argv": "zig"}}}', `${NAME} field 'argv' must be an array of strings`],
  ['an entry summary that is a number', '{"watchers": {"zig": {"summary": 1}}}', `${NAME} field 'summary' must be a string`],
  ['an entry boolean timeout', '{"watchers": {"zig": {"timeout": true}}}', `${NAME} field 'timeout' is true`, TIMEOUT_SECONDS],
  ['an entry zero timeout', '{"watchers": {"zig": {"timeout": 0}}}', `${NAME} field 'timeout' is 0`, TIMEOUT_SECONDS],
  ['an entry string settle', '{"watchers": {"zig": {"settle": "1s"}}}', `${NAME} field 'settle' is "1s"`, SETTLE_SECONDS],
  ['a summary that is no pattern', '{"summary": "("}', PATTERN_ERROR],
  ['an entry failed that is no pattern', '{"watchers": {"zig": {"failed": "("}}}', PATTERN_ERROR],
]

const VALID_OVERRIDE = '{"timeout": 0.5, "settle": 2, "enabled": true, "watchers": {"zig": {"timeout": 1, "settle": 1.5, "enabled": true, "env": {"A": "1"}}}}'

const NO_MARKER_OVERRIDES: [string, string, ...string[]][] = [
  ['argv of a string in a project with no marker', '{"argv": "zig"}', `${NAME} field 'argv' must be an array of strings`],
  ['baseline of a string in a project with no marker', '{"baseline": [1]}', `${NAME} field 'baseline' must be an array of strings`],
]

test('a .overwatch.json the Python engine refuses is told to the user with its message', async ($, on) => {
  const clock = mock.clock(on)
  mock.env(on, { PATH: '/usr/bin' })
  let text = ''
  let markers = ['/repo/.git', '/repo/build.zig']
  const toasts: string[] = []
  const spawned: string[] = []
  on('fs.read', ($, e) => (e.path === OVERRIDE_FILE ? { value: text } : { deny: 'no such file' }))
  on('fs.exists', ($, e) => ({ value: markers.includes(e.path) }))
  on('ui.status', () => ({ value: undefined }))
  on('ui.toast', ($, e) => {
    toasts.push(e.text)
    return { value: undefined }
  })
  on('process.spawn', async function* ($, e) {
    spawned.push(unwrapped(e.argv)[0] ?? '')
    yield { stream: 'stdout' as const, text: PASSING }
    await clock.sleep(600_000)
    return { value: { code: 0, signal: null } }
  })
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  const told = async (content: string) => {
    text = content
    toasts.length = 0
    await $.session.start(start)
    await clock.advance(1)
    return toasts.join('\n')
  }
  const untold: string[] = []
  const tellEach = async (cases: typeof INVALID_OVERRIDES) => {
    for (const [label, content, ...fragments] of cases) {
      const message = await told(content)
      if (!fragments.every(fragment => message.includes(fragment))) untold.push(`${label}: told "${message}"`)
    }
  }
  await tellEach(INVALID_OVERRIDES)
  markers = ['/repo/.git']
  await tellEach(NO_MARKER_OVERRIDES)
  expect(untold).toEqual([])
  expect(spawned).toEqual([])
  markers = ['/repo/.git', '/repo/build.zig']
  expect(await told(VALID_OVERRIDE)).toEqual('')
  expect(spawned).toContain('zig')
})
