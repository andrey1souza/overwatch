-- nvim --headless -l tests/overwatch_spec.lua
local root = vim.fn.fnamemodify(debug.getinfo(1, 'S').source:sub(2), ':p:h:h')
vim.opt.rtp:prepend(root)
package.path = root .. '/tests/?.lua;' .. package.path
local overwatch = require('overwatch')
local runner = require('runner')
local fake = require('fake_editor')
local it = runner.it
fake.install()

local function eq(actual, expected)
  if not vim.deep_equal(actual, expected) then error(('expected %s, got %s'):format(vim.inspect(expected), vim.inspect(actual)), 2) end
end

local zig, python = overwatch.WATCHERS[1], overwatch.WATCHERS[2]

local MS_PER_SECOND = 1000
local SIGTERM, SIGKILL = 15, 9
local engine_grace_seconds = tonumber(table.concat(vim.fn.readfile(root .. '/engine/running.py'), '\n'):match('TERMINATE_GRACE = (%d+)'), 10)
local BEFORE_GRACE_MS = engine_grace_seconds * MS_PER_SECOND - 1

local PYTEST_FAILING = [[
tests/test_add.py:9: AssertionError
=========================== short test summary info ============================
FAILED tests/test_add.py::test_add - assert 10 == 11
========================= 1 failed, 2 passed in 0.03s ==========================
]]

it('javascript patterns become very magic vim patterns', function()
  eq(overwatch.vim_regex([[\b(?:failed|errors?)\b]]), [[\v%(<|>)%(failed|errors?)%(<|>)]])
  eq(overwatch.vim_regex('a<b>=c [^]<] .+?'), [[\va\<b\>\=c [^]<] .{-1,}]])
end)

it('the pytest summary line decides pass or fail', function()
  local report = overwatch.read_report(python, PYTEST_FAILING)
  eq(report.is_failed, true)
  eq(overwatch.status_line(python, report), 'overwatch python ✗ 1 failed, 2 passed in 0.03s: tests/test_add.py::test_add')
  eq(overwatch.read_report(python, '=== no tests ran in 0.00s ===').is_failed, false)
  eq(overwatch.read_report(python, '=== 1 error in 0.05s ===').is_failed, true)
  eq(overwatch.read_report(python, 'collected 3 items'), nil)
end)

it('the zig summary line decides pass or fail', function()
  local report = overwatch.read_report(zig, 'Build Summary: 4/4 steps succeeded; 48/48 tests passed\n')
  eq(overwatch.status_line(zig, report), 'overwatch zig ✓ 4/4 steps succeeded; 48/48 tests passed')
  eq(overwatch.read_report(zig, 'Build Summary: 3/5 steps succeeded (1 failed)').is_failed, true)
end)

--- Makes dir, a path from vim.fn.tempname, a project with override as its .overwatch.json, and returns it.
local function project(dir, override)
  vim.fn.mkdir(dir, 'p')
  if override then vim.fn.writefile({ vim.json.encode(override) }, dir .. '/.overwatch.json') end
  return dir
end

it('.overwatch.json can turn a marked project off', function()
  local dir = project(vim.fn.tempname(), { enabled = false })
  vim.fn.writefile({}, dir .. '/build.zig')
  eq(overwatch.find_watchers(dir), {})
end)

it('watchers settings configure an entry by name, and one turned off gives way to the next', function()
  local dir = project(vim.fn.tempname(), { watchers = {
    vitest = { enabled = false },
    rust = { baseline = { 'cargo', 'test', '--lib' }, env = { RUST_BACKTRACE = '1' } },
  } })
  vim.fn.writefile({}, dir .. '/Cargo.toml')
  vim.fn.writefile({}, dir .. '/bun.lock')
  vim.fn.mkdir(dir .. '/node_modules/.bin', 'p')
  vim.fn.writefile({}, dir .. '/node_modules/.bin/vitest')
  local found = {}
  for _, watcher in ipairs(overwatch.find_watchers(dir)) do found[watcher.name] = watcher end
  local names = vim.tbl_keys(found)
  table.sort(names)
  eq(names, { 'bun', 'rust' })
  eq(found.rust.baseline, { 'cargo', 'test', '--lib' })
  eq(found.rust.env, { RUST_BACKTRACE = '1' })
end)

local BAD_TIMEOUTS = { { '"60"', '60' }, { '0', 0 }, { '-1', -1 }, { 'true', true } }

local function refusal_of(dir)
  local ok, message = pcall(overwatch.find_watchers, dir)
  eq(ok, false)
  return message
end

it('a timeout that is not a positive number is refused with its field and value', function()
  for _, bad in ipairs(BAD_TIMEOUTS) do
    local at_top = project(vim.fn.tempname(), { baseline = { 'sh', '-c', 'true' }, summary = 'x', failed = 'y', timeout = bad[2] })
    eq(refusal_of(at_top), ('.overwatch.json field \'timeout\' is %s; give the seconds a check may run as a positive number'):format(bad[1]))
    local by_name = project(vim.fn.tempname(), { watchers = { rust = { timeout = bad[2] } } })
    vim.fn.writefile({}, by_name .. '/Cargo.toml')
    eq(refusal_of(by_name), ('.overwatch.json field \'timeout\' is %s; give the seconds a check may run as a positive number'):format(bad[1]))
  end
end)

it(':OverwatchStart with a bad timeout shows the message and starts nothing', function()
  overwatch.stop()
  fake.reset()
  local dir = project(vim.fn.tempname(), { baseline = { 'sh', '-c', 'true' }, summary = 'x', failed = 'y', timeout = '60' })
  local previous = vim.fn.getcwd()
  vim.cmd.cd(dir)
  vim.cmd.runtime('plugin/overwatch.lua')
  local ok, message = pcall(vim.cmd, 'OverwatchStart')
  vim.cmd.cd(previous)
  eq(ok, false)
  eq(message:find('.overwatch.json field \'timeout\' is "60"; give the seconds a check may run as a positive number', 1, true) ~= nil, true)
  eq(#fake.timers, 0)
  eq(fake.starts, {})
  eq(overwatch.status(), '')
end)

it('a positive number timeout applies to the project watcher and to a named entry', function()
  local at_top = project(vim.fn.tempname(), { baseline = { 'sh', '-c', 'true' }, summary = 'x', failed = 'y', timeout = 120 })
  eq(overwatch.find_watchers(at_top)[1].timeout, 120)
  local by_name = project(vim.fn.tempname(), { watchers = { rust = { timeout = 2.5 } } })
  vim.fn.writefile({}, by_name .. '/Cargo.toml')
  eq(overwatch.find_watchers(by_name)[1].timeout, 2.5)
end)

it('a project with no marker and no command has no watcher', function()
  eq(overwatch.find_watchers(project(vim.fn.tempname(), { summary = 'x', failed = 'y' })), {})
  eq(overwatch.find_watchers(project(vim.fn.tempname())), {})
end)

local function named(name, marker)
  for _, watcher in ipairs(overwatch.WATCHERS) do
    if watcher.name == name and (marker == nil or watcher.marker == marker) then return watcher end
  end
end

it('each language reads its runner’s report and names what failed', function()
  local function read(watcher, output, code)
    local report = overwatch.read_report(watcher, output, code)
    return { overwatch.status_line(watcher, report), report.failures }
  end
  eq(read(python, PYTEST_FAILING), { 'overwatch python ✗ 1 failed, 2 passed in 0.03s: tests/test_add.py::test_add', { 'tests/test_add.py::test_add' } })
  eq(read(named('vitest'), ' FAIL  calc.test.js > adds\n Test Files  1 failed (1)\n FAIL  Tests failed. Watching for file changes...'),
    { 'overwatch vitest ✗ 1 failed (1): calc.test.js > adds', { 'calc.test.js > adds' } })
  eq(read(named('jest'), 'FAIL ./calc.test.js\n  ● adds\nTest Suites: 1 failed, 1 total'),
    { 'overwatch jest ✗ 1 failed, 1 total: ./calc.test.js +1 more', { './calc.test.js', 'adds' } })
  eq(read(named('bun'), '(fail) adds [0.53ms]\n\n 1 pass\n 1 fail\n'), { 'overwatch bun ✗ 1 fail: adds', { 'adds' } })
  local deno = 'adds \27[0m\27[38;5;245m=> ./calc_test.ts:1:6\27[0m\n\27[0m\27[31mFAILED\27[0m | 1 passed | 1 failed (2ms)\n'
    .. '\27[0m\27[38;5;12mWatcher\27[0m Test failed. Restarting on file change...'
  eq(read(named('deno'), deno), { 'overwatch deno ✗ 1 passed | 1 failed (2ms): adds => ./calc_test.ts:1:6', { 'adds => ./calc_test.ts:1:6' } })
  eq(read(named('go', 'go.mod'), '=== FAIL: . TestAdd (0.00s)\n\nDONE 2 tests, 1 failure in 0.184s'),
    { 'overwatch go ✗ 2 tests, 1 failure in 0.184s: . TestAdd', { '. TestAdd' } })
  local go = vim.iter(overwatch.WATCHERS):find(function(watcher) return watcher.name == 'go' and watcher.requires == nil end)
  eq(overwatch.read_report(go, '--- FAIL: TestAdd (0.00s)\nFAIL'), nil)
  eq(read(go, '--- FAIL: TestAdd (0.00s)\nFAIL', 1), { 'overwatch go ✗ 1 failed: TestAdd', { 'TestAdd' } })
  eq(read(go, './calc_test.go:5:1: expected declaration, found syntax', 1)[2], { './calc_test.go:5:1: expected declaration, found syntax' })
  eq(read(named('rust'), 'test tests::adds ... FAILED\ntest result: FAILED.', 101), { 'overwatch rust ✗ 1 failed: tests::adds', { 'tests::adds' } })
  eq(read(named('rust'), 'test result: ok.', 0), { 'overwatch rust ✓ passed', {} })
  local swift = '✘ Test adds() failed after 0.001 seconds with 1 issue.\n✘ Test "Adds negatives" failed after 0.001 seconds with 1 issue.\n'
    .. "Test Case '-[CalcTests.CalcTests testAdd]' failed (0.002 seconds).\n✘ Test run with 3 tests in 1 suite failed after 0.003 seconds with 3 issues."
  eq(read(named('swift'), swift, 1), { 'overwatch swift ✗ 3 failed: adds() +2 more', { 'adds()', '"Adds negatives"', '-[CalcTests.CalcTests testAdd]' } })
  eq(read(named('swift'), "/p/Sources/Calc/Calc.swift:1:50: \27[1;31merror: \27[1;39mcannot convert value of type 'String' to expected argument type 'Int'\27[0;0m", 1)[2],
    { "/p/Sources/Calc/Calc.swift:1:50: error: cannot convert value of type 'String' to expected argument type 'Int'" })
  eq(read(named('swift'), 'Smoke/Smoke.swift:18: Precondition failed: lost records\nSmoke/Smoke.swift:38: Fatal error: Fixture must use 16 kHz', 133)[2],
    { 'Smoke/Smoke.swift:18: Precondition failed: lost records', 'Smoke/Smoke.swift:38: Fatal error: Fixture must use 16 kHz' })
end)

it('a failure is named by every group its pattern matched, joined by a space', function()
  local watcher = { name = 'lint', argv = { 'lint' }, summary = '^lint: .*$', failed = '[1-9] findings?', failure = '^(\\S+):\\d+ \\[(\\S+)\\]' }
  local report = overwatch.read_report(watcher, 'calc.py:4 [unused] x is never read\nlint: 1 finding\n')
  eq(report.failures, { 'calc.py unused' })
end)

it('every language in a polyglot project gets its own watcher', function()
  local dir = project(vim.fn.tempname())
  for _, marker in ipairs({ 'go.mod', 'Cargo.toml', 'deno.json' }) do vim.fn.writefile({}, dir .. '/' .. marker) end
  local names = vim.tbl_map(function(watcher) return watcher.name end, overwatch.find_watchers(dir))
  eq(names, { 'deno', 'go', 'rust' })
end)

it('a language the root lacks is watched in each sub-project that has it', function()
  local dir = project(vim.fn.tempname())
  for _, path in ipairs({ 'services/api/go.mod', 'tools/Cargo.toml', 'tools/nested/Cargo.toml', 'node_modules/pad/go.mod', '.git/x/go.mod' }) do
    vim.fn.mkdir(dir .. '/' .. vim.fs.dirname(path), 'p')
    vim.fn.writefile({}, dir .. '/' .. path)
  end
  local found = vim.tbl_map(function(watcher) return { watcher.name, watcher.dir } end, overwatch.find_watchers(dir))
  eq(found, { { 'go services/api', 'services/api' }, { 'rust tools', 'tools' } })
  vim.fn.writefile({}, dir .. '/go.mod')
  eq(vim.tbl_map(function(watcher) return watcher.name end, overwatch.find_watchers(dir)), { 'go', 'rust tools' })
end)

it('a JS project runs the test runner it has installed, ahead of bun', function()
  local dir = project(vim.fn.tempname())
  vim.fn.mkdir(dir .. '/node_modules/.bin', 'p')
  vim.fn.writefile({}, dir .. '/bun.lock')
  eq(vim.tbl_map(function(watcher) return watcher.name end, overwatch.find_watchers(dir)), { 'bun' })
  vim.fn.writefile({}, dir .. '/node_modules/.bin/vitest')
  eq(vim.tbl_map(function(watcher) return watcher.name end, overwatch.find_watchers(dir)), { 'vitest' })
end)

--- Starts watching dir with only the system's own tools on PATH, so a tool installed here, such as gotestsum, does
--- not choose another watcher than the spec expects.
local function start(dir)
  local path = vim.env.PATH
  vim.env.PATH = '/usr/bin:/bin'
  overwatch.start(dir)
  vim.env.PATH = path
end

--- What the child the fake editor started for program prints, followed by its exit with code.
local function run_to_end(program, output, code)
  local child = fake.children[program]
  assert(child ~= nil, ('%s was never started; start the watcher that runs it first'):format(program))
  child.output(nil, output)
  child.exit({ code = code })
end

it('each watcher in a polyglot project shows in the status line', function()
  fake.reset()
  local dir = project(vim.fn.tempname())
  vim.fn.writefile({}, dir .. '/Cargo.toml')
  vim.fn.writefile({}, dir .. '/go.mod')
  start(dir)
  run_to_end('go', '--- FAIL: TestAdd (0.00s)\n', 1)
  run_to_end('cargo', 'test result: ok.\n', 0)
  eq(overwatch.status(), 'overwatch go ✗ 1 failed: TestAdd · overwatch rust ✓ passed')
  overwatch.stop()
  eq(overwatch.status(), '')
end)

it('a project with no watch command reruns its suite after each save', function()
  fake.reset()
  local dir = project(vim.fn.tempname(), { name = 'sh', baseline = { 'sh', '-c', 'cat result' }, summary = [[^ \d+ fail$]], failed = [[^[1-9]\d* fail$]] })
  overwatch.start(dir)
  run_to_end('sh', ' 2 pass\n 0 fail\n', 0)
  eq(overwatch.status(), 'overwatch sh ✓ 0 fail')
  overwatch.changed()
  fake.flush()
  eq(fake.starts.sh, 2)
  run_to_end('sh', 'result:3: adds broke\n 1 pass\n 1 fail\n', 0)
  eq(overwatch.status(), 'overwatch sh ✗ 1 fail')
  local qf = vim.fn.getqflist()
  eq(qf[1].lnum, 3)
  eq(qf[1].text, ' adds broke')
  overwatch.stop()
  eq(overwatch.status(), '')
end)

it('a command that gives no summary shows what it printed', function()
  fake.reset()
  local dir = project(vim.fn.tempname(), { name = 'sh', baseline = { 'sh', '-c', 'echo error: Failed to parse uv.lock' }, summary = 'x', failed = 'y' })
  overwatch.start(dir)
  run_to_end('sh', 'error: Failed to parse uv.lock\n', 0)
  eq(overwatch.status(), 'overwatch sh: sh -c echo error: Failed to parse uv.lock gave no summary')
  eq(fake.notices[1]:find('error: Failed to parse uv.lock', 1, true) ~= nil, true)
  overwatch.stop()
end)

it('a command that gives no summary and exits nonzero fails', function()
  fake.reset()
  local dir = project(vim.fn.tempname(), { name = 'sh', baseline = { 'sh', '-c', 'echo x.py:4: error: Failed to parse uv.lock; exit 2' }, summary = '^SUMMARY$', failed = 'y' })
  overwatch.start(dir)
  run_to_end('sh', 'x.py:4: error: Failed to parse uv.lock\n', 2)
  eq(overwatch.status(), 'overwatch sh ✗ exited with code 2')
  eq(vim.fn.getqflist()[1].lnum, 4)
  overwatch.stop()
end)

it('two languages failing at once share the quickfix list, and one back to green leaves it', function()
  fake.reset()
  local dir = project(vim.fn.tempname())
  vim.fn.writefile({}, dir .. '/Cargo.toml')
  vim.fn.writefile({}, dir .. '/go.mod')
  local function files()
    local names = {}
    for _, item in ipairs(vim.fn.getqflist()) do
      if item.valid == 1 then names[#names + 1] = vim.fn.fnamemodify(vim.fn.bufname(item.bufnr), ':t') end
    end
    table.sort(names)
    return names
  end
  local go_failing = 'calc_test.go:3: Add(3, 7) = 10\n--- FAIL: TestAdd (0.00s)\n'
  start(dir)
  run_to_end('go', go_failing, 1)
  run_to_end('cargo', 'src/lib.rs:4:5: assertion failed\ntest tests::adds ... FAILED\n', 101)
  eq(files(), { 'calc_test.go', 'lib.rs' })
  eq(vim.fn.getqflist({ title = 1 }).title, 'overwatch go, rust')
  overwatch.changed()
  fake.flush()
  run_to_end('go', go_failing, 1)
  run_to_end('cargo', 'test result: ok.\n', 0)
  eq(files(), { 'calc_test.go' })
  overwatch.stop()
end)

it('a watcher that keeps exiting backs off, then is left stopped', function()
  fake.reset()
  local dir = project(vim.fn.tempname(), { name = 'sh', argv = { 'sh', '-c', 'exit 1' }, baseline = {}, summary = '^SUMMARY$', failed = 'y' })
  overwatch.start(dir)
  for _ = 1, 3 do
    fake.children.sh.exit({ code = 1 })
    fake.flush()
  end
  eq(overwatch.status(), 'overwatch sh: sh -c exit 1 exited with code 1 3 times in a row; :OverwatchStart to retry')
  eq(fake.starts.sh, 3)
  local waits = vim.tbl_map(function(text) return text:match('restarting (.*)$') end, vim.list_slice(fake.notices, 1, 2))
  eq(waits, { 'in 30s', 'in 60s' })
  overwatch.stop()
end)

it('a watcher that ran a while is restarted at once, every time', function()
  fake.reset()
  local dir = project(vim.fn.tempname(), { name = 'sh', argv = { 'sh', '-c', 'exec sleep 60' }, baseline = {}, summary = '^SUMMARY$', failed = 'y' })
  overwatch.start(dir)
  for _ = 1, 3 do
    fake.now = fake.now + overwatch.RETRY_MS
    fake.children.sh.exit({ code = 0 })
    fake.flush()
  end
  eq(fake.starts.sh, 4)
  eq(vim.tbl_map(function(text) return text:match('restarting (.*)$') end, fake.notices), { 'now', 'now', 'now' })
  eq(overwatch.status(), 'overwatch sh: starting sh -c exec sleep 60')
  overwatch.stop()
end)

it('a save made while the suite reruns stops that run and starts another', function()
  fake.reset()
  local dir = project(vim.fn.tempname(), { name = 'sh', baseline = { 'sh', '-c', 'cat result' }, summary = '^result: .*$', failed = 'FAILED' })
  overwatch.start(dir)
  run_to_end('sh', 'result: ok\n', 0)
  eq(overwatch.status(), 'overwatch sh ✓ result: ok')
  overwatch.changed()
  fake.flush()
  local stale = fake.children.sh
  stale.output(nil, 'result: FAILED stale\n')
  overwatch.changed()
  fake.flush(BEFORE_GRACE_MS)
  eq(stale.killed, SIGTERM)
  stale.exit({ code = 0, signal = 15 })
  fake.flush()
  eq(fake.starts.sh, 3)
  run_to_end('sh', 'result: FAILED latest\n', 0)
  eq(overwatch.status(), 'overwatch sh ✗ result: FAILED latest')
  eq(vim.tbl_filter(function(text) return text:find('stale', 1, true) ~= nil end, fake.notices), {})
  overwatch.stop()
end)

it('a suite run that outlives its timeout is stopped and fails as a timeout', function()
  fake.reset()
  local timeout = 600
  local dir = project(vim.fn.tempname(), { name = 'sh', baseline = { 'sh', '-c', 'cat result' }, summary = '^result: .*$', failed = 'FAILED', timeout = timeout })
  overwatch.start(dir)
  local clock = fake.timers[1]
  eq(clock.due, timeout * 1000)
  run_to_end('sh', 'result: ok\n', 0)
  eq(overwatch.status(), 'overwatch sh ✓ result: ok')
  eq(clock.callback, nil)
  overwatch.changed()
  fake.flush()
  eq(clock.due, timeout * 1000)
  local hung = fake.children.sh
  fake.now = clock.due
  clock.callback()
  eq(hung.killed, 15)
  eq(overwatch.status(), 'overwatch sh ✗ timed out after 600s: timeout')
  hung.exit({ code = 143, signal = 15 })
  fake.flush()
  eq(overwatch.status(), 'overwatch sh ✗ timed out after 600s: timeout')
  overwatch.changed()
  fake.flush()
  run_to_end('sh', 'result: ok\n', 0)
  eq(overwatch.status(), 'overwatch sh ✓ result: ok')
  overwatch.stop()
end)

--- Starts a timing-out check that ignores the terminate request, and returns it with the timer made for the grace.
local function time_out_a_check(timeout)
  fake.reset()
  local dir = project(vim.fn.tempname(), { name = 'sh', baseline = { 'sh', '-c', 'cat result' }, summary = '^result: .*$', failed = 'FAILED', timeout = timeout })
  overwatch.start(dir)
  local clock = fake.timers[1]
  local hung = fake.children.sh
  fake.now = clock.due
  local before = #fake.timers
  clock.callback()
  eq(hung.killed, SIGTERM)
  eq(#fake.timers, before + 1)
  return hung, fake.timers[#fake.timers]
end

it('a check that ignores the terminate request is killed once the grace passes', function()
  local hung, grace = time_out_a_check(600)
  eq(engine_grace_seconds ~= nil, true)
  eq(grace.due, fake.now + engine_grace_seconds * MS_PER_SECOND)
  grace.callback()
  eq(hung.killed, SIGKILL)
  overwatch.stop()
end)

it('a check that exits on the terminate request is not killed after the grace', function()
  local hung, grace = time_out_a_check(600)
  hung.exit({ code = 143, signal = SIGTERM })
  grace.callback()
  eq(hung.killed, SIGTERM)
  overwatch.stop()
end)

it('stopping overwatch kills a check that ignores the terminate request once the grace passes', function()
  fake.reset()
  local dir = project(vim.fn.tempname(), { name = 'sh', baseline = { 'sh', '-c', 'cat result' }, summary = '^result: .*$', failed = 'FAILED' })
  overwatch.start(dir)
  local hung = fake.children.sh
  overwatch.stop()
  eq(hung.killed, SIGTERM)
  local grace = fake.timers[#fake.timers]
  eq(grace.due, fake.now + engine_grace_seconds * MS_PER_SECOND)
  grace.callback()
  eq(hung.killed, SIGKILL)
end)

it('the tree below the watch command holds its descendants, and a compile is work where a banner is not', function()
  local activity = require('overwatch.activity')
  local mac = '    1     0 233:02.71\n  100     1   0:00.04\n  101   100   1:05.50\n  202     1   9:59.99\n'
  local linux = '    1     0 00:00:09\n  100     1 00:00:00\n  101   100 1-02:03:04\n  202     1 00:09:59\n'
  eq(activity.cpu_of_tree(mac, 100), { [100] = 0.04, [101] = 65.5 })
  eq(activity.cpu_of_tree(linux, 100), { [100] = 0, [101] = 93784 })
  local idle = activity.cpu_of_tree(mac, 100)
  local banner = vim.tbl_extend('force', idle, { [100] = 0.04 + activity.WORK_SECONDS / 10 })
  local compile = vim.tbl_extend('force', idle, { [101] = 65.5 + activity.WORK_SECONDS })
  local started = vim.tbl_extend('force', idle, { [102] = activity.WORK_SECONDS })
  eq({ activity.did_work(idle, idle), activity.did_work(idle, banner), activity.did_work(idle, compile), activity.did_work(idle, started) }, { false, false, true, true })
end)

fake.restore()
runner.finish("Neovim specs")
