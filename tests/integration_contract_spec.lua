-- The editor profile has reports and quickfix, but never permission or completion gates.
local root = vim.fn.fnamemodify(debug.getinfo(1, 'S').source:sub(2), ':p:h:h')
vim.opt.rtp:prepend(root)
package.path = root .. '/tests/?.lua;' .. package.path
local overwatch = require('overwatch')
local daemon_project = require('daemon_project')
local traces = vim.json.decode(table.concat(vim.fn.readfile(root .. '/tests/fixtures/integration-contract.json'), '\n'))
-- The zig watcher and the zanity checker stand for the contract's primary and secondary checks, as in the agent hosts' replay.
local OVERRIDE = { baseline = { 'zig', 'full' }, settle = 0.05, watchers = { git = { enabled = false }, zanity = { settle = 0.05 } } }
local NAMES = { { 'primary', 'zig' }, { 'secondary', 'zanity' } }
local real_notify = vim.notify
daemon_project.listen()

--- Whether the status line shows each check failing exactly when snapshot says it fails.
local function shows_snapshot(snapshot)
  local status = overwatch.status()
  for _, mapping in ipairs(NAMES) do
    local part = status:match('overwatch ' .. mapping[2] .. ' ([^·]+)')
    if not part or (part:find('✗', 1, true) ~= nil) ~= (#snapshot[mapping[1]] > 0) then return false end
  end
  return true
end

--- Makes the checks give snapshot, as an edit would, saves, and waits until the editor shows it.
local function report(replay, snapshot)
  replay.project:set(snapshot.primary, snapshot.secondary)
  overwatch.changed()
  daemon_project.until_true(function() return shows_snapshot(snapshot) end,
    function() return ('%s: status %q for %s'):format(replay.trace.name, overwatch.status(), vim.inspect(snapshot)) end)
end

--- Checks that the status line shows each check failing exactly when the contract expects it to.
local function check_report(trace, expected)
  local failures = { primary = {}, secondary = {} }
  for _, name in ipairs(expected.failures) do failures[name] = { name } end
  assert(shows_snapshot(failures), trace.name .. ': ' .. overwatch.status())
end

--- Stops the editor, then checks that a result its daemon publishes after, for another client, changes nothing.
local function check_stop(replay)
  daemon_project.until_true(function() return overwatch.info().following end,
    function() return ('%s: no follow request waited before stop: %s'):format(replay.trace.name, vim.inspect(overwatch.info())) end)
  overwatch.stop()
  vim.fn.setqflist({}, 'r', { title = 'user list', items = { { text = 'keep this' } } })
  local count, dropped = #daemon_project.notices, overwatch.info().dropped
  replay.project:set({ 'stale' }, {})
  replay.project:ask({ op = 'check' })
  daemon_project.until_true(function() return overwatch.info().dropped > dropped end,
    function() return ('%s: the follow request still waiting at stop never came back: %s'):format(replay.trace.name, vim.inspect(overwatch.info())) end)
  assert(overwatch.status() == '', 'stopped editor retained status')
  assert(vim.fn.getqflist({ title = 1 }).title == 'user list', 'stale callback overwrote user quickfix')
  assert(#daemon_project.notices == count, 'stale callback notified after stop')
end

-- What each event of a contract trace does to the editor, given the replay's state and what the trace expects next.
local EVENTS = {
  RequestInspect = function(replay)
    local first = vim.fn.readfile(replay.directory .. '/build.zig')[1]
    assert(first, ('%s: build.zig in %s has no first line to inspect'):format(replay.trace.name, replay.directory))
    replay.response = 'allow'
  end,
  RequestRepair = function(replay)
    vim.fn.writefile({ 'repaired' }, replay.directory .. '/build.zig')
    replay.response = 'allow'
  end,
  RequestPublish = function(replay)
    vim.cmd('let g:overwatch_contract_action = 1')
    replay.response = 'allow'
  end,
  Respond = function(replay, expected) assert(replay.response == expected.decision, replay.trace.name .. ': ' .. replay.response) end,
  -- An editor cannot tell a person's save from another process's, so either finish is read the same way.
  Finish = function(replay)
    replay.failed = replay.trace.next
    report(replay, replay.failed)
  end,
  Report = function(replay, expected)
    if replay.stopped then return end
    report(replay, replay.failed or replay.trace.reports)
    check_report(replay.trace, expected)
  end,
  Stop = function(replay)
    replay.stopped = true
    check_stop(replay)
  end,
  Restart = function(replay)
    replay.stopped = false
    overwatch.start(replay.directory)
    report(replay, replay.trace.reports)
  end,
}
EVENTS.RequestComplete, EVENTS.Poll, EVENTS.OutsideFinish = EVENTS.RequestPublish, EVENTS.Respond, EVENTS.Finish

local function replay_contract(trace)
  daemon_project.notices = {}
  local project = daemon_project.new(OVERRIDE)
  local replay = { trace = trace, project = project, directory = project.dir, stopped = false, response = 'none', failed = nil }
  local ok, err = pcall(function()
    project:set(trace.baseline.primary, trace.baseline.secondary)
    overwatch.start(project.dir)
    report(replay, trace.baseline)
    report(replay, trace.reports)
    for index, event in ipairs(trace.events) do
      local expected = trace.expected[index + 1]
      if EVENTS[event] then EVENTS[event](replay, expected) end
      assert(expected.decision ~= 'deny' and expected.decision ~= 'block', 'editor contract must not invent an agent gate')
    end
  end)
  overwatch.stop(); project:remove()
  assert(ok, err)
end
local failures, count = 0, 0
for _, trace in ipairs(traces) do
  if trace.host == 'neovim' then
    count = count + 1
    local ok, err = pcall(replay_contract, trace)
    if not ok then failures = failures + 1; print('FAIL ' .. trace.name .. ': ' .. tostring(err)) end
  end
end
vim.notify = real_notify
print(('%d editor contracts, %d failures'):format(count, failures))
assert(failures == 0, ('%d of %d editor contracts failed'):format(failures, count))
