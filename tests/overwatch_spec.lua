-- nvim --headless -l tests/overwatch_spec.lua
-- The Neovim client against a real overwatch daemon: what it shows, and how it asks.
local root = vim.fn.fnamemodify(debug.getinfo(1, 'S').source:sub(2), ':p:h:h')
vim.opt.rtp:prepend(root)
package.path = root .. '/tests/?.lua;' .. package.path
local overwatch = require('overwatch')
local runner = require('runner')
local daemon_project = require('daemon_project')
local it = runner.it

daemon_project.listen()

local function eq(actual, expected)
  if not vim.deep_equal(actual, expected) then error(('expected %s, got %s'):format(vim.inspect(expected), vim.inspect(actual)), 2) end
end

--- Waits until the status line is expected.
local function shows(expected)
  daemon_project.until_true(function() return overwatch.status() == expected end,
    function() return ('status %q, expected %q'):format(overwatch.status(), expected) end)
end

-- A check of the project's own, with no watch command: it prints the file result, and fails on a nonzero count.
local SH = { name = 'sh', baseline = { 'sh', '-c', 'cat result' }, summary = [[^ \d+ fail$]], failed = [[^[1-9]\d* fail$]],
  watchers = { git = { enabled = false }, zanity = { enabled = false } } }
-- The zig watcher and the zanity checker, as the integration contract runs them.
local ZIG_ZANITY = { baseline = { 'zig', 'full' }, settle = 0.05, watchers = { git = { enabled = false }, zanity = { settle = 0.05 } } }

--- Runs body with the client started on a new project, then stops both, whether body passed or not.
local function with_project(override, body, is_git)
  daemon_project.notices = {}
  local project = daemon_project.new(override, is_git)
  local ok, err = pcall(body, project)
  overwatch.stop()
  project:remove()
  assert(ok, err)
end

it('a failing check shows in the status line, fills the quickfix list and is told', function()
  with_project(SH, function(project)
    project:file('result', 'result:3: adds broke\n 1 pass\n 1 fail\n')
    overwatch.start(project.dir)
    shows('overwatch sh ✗ 1 fail')
    local qf = vim.fn.getqflist()
    eq({ qf[1].lnum, qf[1].text }, { 3, ' adds broke' })
    eq(vim.fn.getqflist({ title = 1 }).title, 'overwatch sh')
    eq(#daemon_project.told('overwatch sh: '), 1)
  end)
end)

it('a save asks the daemon to check again, and green again empties overwatch\'s list', function()
  with_project(SH, function(project)
    project:file('result', 'result:3: adds broke\n 1 fail\n')
    overwatch.start(project.dir)
    shows('overwatch sh ✗ 1 fail')
    project:file('result', ' 2 pass\n 0 fail\n')
    overwatch.changed()
    shows('overwatch sh ✓ 0 fail')
    eq(#vim.fn.getqflist(), 0)
    eq(#daemon_project.told('green again'), 1)
  end)
end)

it('two checks failing at once share the quickfix list, and one back to green leaves it', function()
  with_project(ZIG_ZANITY, function(project)
    project:set({ 'a' }, { 'w' })
    overwatch.start(project.dir)
    daemon_project.until_true(function() return vim.fn.getqflist({ title = 1 }).title == 'overwatch zig, zanity' end,
      function() return ('quickfix title %q'):format(vim.fn.getqflist({ title = 1 }).title) end)
    project:set({ 'a' }, {})
    overwatch.changed()
    daemon_project.until_true(function() return vim.fn.getqflist({ title = 1 }).title == 'overwatch zig' end,
      function() return ('quickfix title %q'):format(vim.fn.getqflist({ title = 1 }).title) end)
  end)
end)

it('a list that is not overwatch\'s is left alone while the checks pass', function()
  with_project(SH, function(project)
    project:file('result', ' 0 fail\n')
    vim.fn.setqflist({}, 'r', { title = 'user list', items = { { text = 'keep this' } } })
    overwatch.start(project.dir)
    shows('overwatch sh ✓ 0 fail')
    eq(vim.fn.getqflist({ title = 1 }).title, 'user list')
  end)
end)

it('a directory outside git shows nothing and starts no daemon', function()
  with_project(SH, function(project)
    overwatch.start(project.dir)
    daemon_project.until_true(function() return overwatch.info().outside end, function() return vim.inspect(overwatch.info()) end)
    eq(overwatch.status(), '')
    eq(daemon_project.notices, {})
    eq(project:daemon_pid(), nil)
  end, false)
end)

it('a check that gives no summary says why, once', function()
  with_project(SH, function(project)
    project:file('result', 'error: Failed to parse uv.lock\n')
    overwatch.start(project.dir)
    daemon_project.until_true(function() return vim.startswith(overwatch.status(), 'overwatch error: ') end,
      function() return ('status %q'):format(overwatch.status()) end)
    local checks = overwatch.info().checks
    overwatch.changed()
    daemon_project.until_true(function() return overwatch.info().checks > checks end, function() return vim.inspect(overwatch.info()) end)
    eq(#daemon_project.told('uv.lock'), 1)
  end)
end)

it('a daemon that stopped is started again on the next save', function()
  with_project(SH, function(project)
    project:file('result', ' 1 fail\n')
    overwatch.start(project.dir)
    shows('overwatch sh ✗ 1 fail')
    project:stop_daemon()
    project:file('result', ' 0 fail\n')
    overwatch.changed()
    shows('overwatch sh ✓ 0 fail')
    eq(project:daemon_pid() ~= nil, true)
  end)
end)

it('stop clears the status, and a reply still on its way changes nothing', function()
  -- The check marks that it started, then takes a second, so the save's check is still running when the editor stops.
  local slow = vim.tbl_extend('force', SH, { baseline = { 'sh', '-c', 'touch started; sleep 1; cat result' } })
  with_project(slow, function(project)
    project:file('result', ' 1 fail\n')
    overwatch.start(project.dir)
    shows('overwatch sh ✗ 1 fail')
    project:remove_file('started')
    project:file('result', ' 0 fail\n')
    overwatch.changed()
    daemon_project.until_true(function() return vim.fn.filereadable(project.dir .. '/started') == 1 end, function() return 'the save\'s check never started' end)
    overwatch.stop()
    local count, dropped = #daemon_project.notices, overwatch.info().dropped
    daemon_project.until_true(function() return overwatch.info().dropped > dropped end, function() return vim.inspect(overwatch.info()) end)
    eq(overwatch.status(), '')
    eq(#daemon_project.notices, count)
  end)
end)

runner.finish('overwatch specs')
