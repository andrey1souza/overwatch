-- Replay generated build/chunk events through the real Neovim watcher callbacks.
local root = vim.fn.fnamemodify(debug.getinfo(1, 'S').source:sub(2), ':p:h:h')
vim.opt.rtp:prepend(root)
package.path = root .. '/tests/?.lua;' .. package.path
local overwatch = require('overwatch')
local fake = require('fake_editor')
local traces = vim.json.decode(table.concat(vim.fn.readfile(root .. '/tests/fixtures/model-traces.json'), '\n'))
for _, walk in ipairs(vim.json.decode(table.concat(vim.fn.readfile(root .. '/tests/fixtures/model-walks.json'), '\n'))) do
  walk.is_walk = true
  traces[#traces + 1] = walk
end
local MODEL_TIMEOUT_TICKS = 2
local TICK_SECONDS = 30
local MS_PER_SECOND = 1000
local replayed, total = 0, 0
fake.install()

--- What zig prints for one of the model's build events: the failures of the workspace's version, then the summary,
--- or the part of them that event stands for after the partial event before it.
local function build_text(names, event, partial)
  local body = ''
  for _, name in ipairs(names) do body = body .. "error: '" .. name .. "' failed:\n" end
  local summary = #names == 0 and 'Build Summary: 3/3 steps succeeded; 1/1 tests passed\n'
    or ('Build Summary: 2/3 steps succeeded (1 failed); 0/%d tests passed (%d failed)\n'):format(#names, #names)
  if event == 'Partial' then return body end
  if event == 'PartialSummary' then return body .. 'Build Summary:' end
  if partial == 'PartialSummary' then return summary:sub(#'Build Summary:' + 1) end
  return (partial == '' and body or '') .. summary
end

--- Checks the status line against the failures the model expects after event, when it knows them.
local function check_status(trace, event, expected)
  if not expected.known then return end
  local status = overwatch.status()
  local where = trace.name .. ': ' .. event .. ': ' .. status
  assert((status:find(' ✗ ', 1, true) ~= nil) == (#expected.failures > 0), where)
  assert(status:match(': (%a+)') == expected.failures[1], where)
  local more = status:match('%+(%d+) more$')
  assert((more and tonumber(more, 10) or 0) == math.max(0, #expected.failures - 1), where)
end

--- Has zig print what event stands for, and gives the partial event that came last.
local function print_build(trace, event, version, partial)
  local stale = event:match('^Build@(%d+)$')
  local build = event == 'Build' or stale
  if not (build or event == 'Partial' or event == 'PartialSummary') then return partial end
  local at = stale and tonumber(stale, 10) + 1 or version
  fake.children.zig.output(nil, build_text(trace.truth[at], build and 'Build' or event, partial))
  return build and '' or event
end

--- Runs the callback of timer as the editor would once its delay passed; why says what the replay needed it for.
local function fire(timer, why)
  assert(timer.callback, why)
  local callback = timer.callback
  timer.callback = nil
  callback()
end

--- The model's clock: a tick is the timeout's share of the time, and its timeout is the plugin's check deadline.
local function pass_time(event)
  if event == 'Tick' then fake.now = fake.now + TICK_SECONDS * MS_PER_SECOND end
  if event ~= 'Timeout' then return end
  local clock = fake.timers[1]
  assert(clock.due == fake.now, ('the model times out at %d ms but the deadline is due at %s'):format(fake.now, tostring(clock.due)))
  fire(clock, 'the model times out a check the plugin has no clock running for')
end

--- The watch command's compiler works for a second, as sampling shows after a first reading for it to compare with.
local function work()
  fake.sample()
  fake.cpu_seconds = fake.cpu_seconds + 1
  fake.sample()
  assert(fake.cpu_seconds > 0, ('the compiler used %s seconds of CPU'):format(fake.cpu_seconds))
end

--- A quiet period ends in a check the compiler starts, or in none: Absorb starts no work and so no clock.
local function end_quiet(event)
  if event == 'Quiet' then work() end
  if event ~= 'Absorb' then return end
  local clock = fake.timers[1]
  assert(clock ~= nil, 'the plugin has no clock to start')
  assert(clock.callback == nil, ('the model starts no check, but the plugin started a clock due at %s'):format(tostring(clock.due)))
end

local function replay_model(trace)
  fake.reset()
  local directory = vim.fn.tempname()
  vim.fn.mkdir(directory, 'p')
  vim.fn.writefile({}, directory .. '/build.zig')
  vim.fn.writefile({ vim.json.encode({ timeout = MODEL_TIMEOUT_TICKS * TICK_SECONDS }) }, directory .. '/.overwatch.json')
  local version, partial = 1, ''
  if trace.is_walk then total = total + #trace.events end
  overwatch.start(directory)
  local ok, err = pcall(function()
    for index, event in ipairs(trace.events) do
      -- Another process's save is a new version too; the editor sees it like any other.
      if event == 'Edit' or event == 'Move' or event == 'Outside' then version = version + 1 end
      if event == 'Edit' then overwatch.changed() end
      end_quiet(event)
      partial = print_build(trace, event, version, partial)
      if event == 'Read' or event == 'Poll' then
        fire(fake.timers[#fake.timers], 'model read has no output callback')
      end
      pass_time(event)
      check_status(trace, event, trace.expected[index + 1])
      if trace.is_walk then replayed = replayed + 1 end
    end
  end)
  overwatch.stop()
  vim.fn.delete(directory, 'rf')
  assert(ok, err)
end

local failures = 0
for _, trace in ipairs(traces) do
  local ok, err = pcall(replay_model, trace)
  if not ok then failures = failures + 1; print('FAIL ' .. trace.name .. ': ' .. tostring(err)) end
end
fake.restore()
print(('%d Neovim model traces, %d failures'):format(#traces, failures))
print(('walk steps replayed: %d/%d'):format(replayed, total))
assert(failures == 0, ('%d of %d Neovim model traces failed'):format(failures, #traces))
