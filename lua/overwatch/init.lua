-- overwatch for Neovim: a client of the project's overwatch daemon, which runs its test watchers. It shows each
-- check's latest result in the status line, loads each failing build into the quickfix list, and asks the daemon to
-- check again after each save. python3 runs the daemon.
local M = {}

-- How long saves must go quiet before the daemon is asked to check again.
local QUIET_MS = 400
-- How often the client looks at what it has to ask the daemon next.
local TICK_MS = 100
-- How long one changed request waits for a watcher to publish before the daemon answers that none has.
local FOLLOW_SECONDS = 30
-- How long to wait before asking again after the daemon could not be reached or could not read the watchers.
M.RETRY_MS = 30000

local ROOT = vim.fn.fnamemodify(debug.getinfo(1, 'S').source:sub(2), ':p:h:h:h')

-- epoch counts starts and stops, so a reply to a request made before the latest one is dropped. reports holds each
-- check's latest report and status line by key, in the order keys holds them. Each tick asks what is due: connecting
-- until link is known, following from generation, and checking once saved_at is QUIET_MS past. A request the daemon
-- did not answer clears link, so the next tick connects again, which starts a daemon; after failures in a row, it
-- waits RETRY_MS first, as it does after the daemon says the watchers cannot be read.
local state = {
  epoch = 0, cwd = nil, timer = nil, reports = {}, keys = {}, error = nil,
  link = nil, connecting = false, connect_at = 0, failures = 0,
  following = false, follow_at = 0, generation = 0, asking = false, saved_at = nil,
  -- Counted across starts: the checks the daemon has answered, and the replies dropped as a stop made them stale.
  checks = 0, dropped = 0,
}

--- What the client is doing: whether it found a daemon, whether the directory is outside any git repository, whether
--- a request waits for the watchers to publish, how many checks the daemon has answered, and how many replies were
--- dropped because a stop made them stale.
function M.info()
  local outside = state.link == nil and not state.connecting and state.connect_at == math.huge and state.error == nil
  local info = { connected = state.link ~= nil, outside = outside, following = state.following, checks = state.checks, dropped = state.dropped }
  assert(not (info.connected and info.outside), ('the client is connected to %s outside any git repository'):format(vim.inspect(state.link)))
  assert(info.checks >= 0 and info.dropped >= 0, ('the client counts %d checks and %d dropped replies'):format(info.checks, info.dropped))
  return info
end

--- The latest results, for a status line component.
function M.status()
  if state.error then return 'overwatch error: ' .. vim.split(state.error, '\n', { plain = true })[1] end
  local parts = vim.tbl_map(function(key) return state.reports[key].status end, state.keys)
  assert(#parts == #state.keys, ('%d status parts for %d checks'):format(#parts, #state.keys))
  local line = table.concat(parts, ' · ')
  assert(#parts == 0 or vim.startswith(line, 'overwatch '), ('the status line %q does not start with overwatch'):format(line))
  return line
end

--- Whether epoch is still the current start, so what was asked under it may be shown.
local function is_current(epoch)
  assert(type(epoch) == 'number', ('is_current was given epoch %s'):format(vim.inspect(epoch)))
  assert(epoch <= state.epoch, ('epoch %d is ahead of the current %d'):format(epoch, state.epoch))
  return epoch == state.epoch
end

--- Whether a reply to a request made under epoch comes too late to show, counting it when it does.
local function is_stale(epoch)
  local stale, before = not is_current(epoch), state.dropped
  if stale then state.dropped = state.dropped + 1 end
  assert(state.dropped == before + (stale and 1 or 0), ('dropping a reply for epoch %d counted %d, from %d'):format(epoch, state.dropped, before))
  assert(state.dropped >= 0, ('the client counts %d dropped replies'):format(state.dropped))
  return stale
end

--- Tells the user once why the daemon gave no reports, and shows it in the status line until it does.
local function tell_error(text)
  assert(type(text) == 'string' and text ~= '', ('tell_error was given %s; pass why there are no reports'):format(vim.inspect(text)))
  if text ~= state.error then vim.notify('overwatch: ' .. text, vim.log.levels.ERROR) end
  state.error = text
  assert(state.error == text, 'tell_error did not keep the error it told')
  vim.cmd.redrawstatus()
end

--- Tells the user when a check starts failing or fails differently, and when it is green again.
local function tell_change(old, new)
  assert(type(new) == 'table' and type(new.name) == 'string', ('tell_change was given report %s'):format(vim.inspect(new)))
  assert(old == nil or old.name == new.name, ('tell_change compared %s with %s'):format(old and old.name, new.name))
  local is_same = old ~= nil and old.failed == new.failed and old.summary == new.summary
  if new.failed and not is_same then
    local failures = new.failures or {}
    local failing = #failures > 0 and (' (%s)'):format(table.concat(vim.list_slice(failures, 1, 3), ', ')) or ''
    vim.notify(('overwatch %s: %s%s; :copen for the report'):format(new.name, new.summary, failing), vim.log.levels.ERROR)
  elseif old and old.failed and not new.failed then
    vim.notify(('overwatch %s: green again. %s'):format(new.name, new.summary), vim.log.levels.INFO)
  end
end

--- Loads every failing check's output into one quickfix list, so two failing at once do not overwrite each
--- other's. When none fails, a list that is still overwatch's is emptied, and anyone else's is left alone.
local function update_quickfix()
  local lines, names = {}, {}
  for _, key in ipairs(state.keys) do
    local report = state.reports[key].report
    if report.failed then
      vim.list_extend(lines, vim.split(report.text or '', '\n', { plain = true }))
      names[#names + 1] = report.name
    end
  end
  assert(#names <= #state.keys, ('%d failing checks of %d'):format(#names, #state.keys))
  assert(#names > 0 or #lines == 0, ('%d quickfix lines from no failing check'):format(#lines))
  if #names == 0 and not vim.startswith(vim.fn.getqflist({ title = 1 }).title, 'overwatch') then return end
  vim.fn.setqflist({}, 'r', { title = 'overwatch ' .. table.concat(names, ', '), lines = lines, efm = vim.o.errorformat })
end

--- Shows the reports a reply gives. A complete reply holds every check, so a check it lacks is no longer shown;
--- any other updates only the checks it holds.
local function deliver(reply, is_complete)
  local reports, statuses = reply.reports or {}, reply.statuses or {}
  assert(#reports == #statuses, ('the daemon gave %d reports with %d status lines'):format(#reports, #statuses))
  local before = state.reports
  if is_complete then state.reports, state.keys = {}, {} end
  for index, report in ipairs(reports) do
    local key = report.name .. '\0' .. (report.dir or '')
    if not state.reports[key] then state.keys[#state.keys + 1] = key end
    state.reports[key] = { report = report, status = statuses[index] }
    tell_change(before[key] and before[key].report, report)
  end
  state.error = nil
  assert(vim.tbl_count(state.reports) == #state.keys, ('%d reports kept under %d keys'):format(vim.tbl_count(state.reports), #state.keys))
  update_quickfix()
  vim.cmd.redrawstatus()
end

--- Sends request to the daemon on link's socket as one JSON line and hands its JSON reply, or why there is none, to
--- on_reply on the main loop, once.
local function ask(link, request, on_reply)
  assert(type(link.socket) == 'string', ('ask was given link %s; pass what connect gave'):format(vim.inspect(link)))
  assert(type(request.op) == 'string', ('ask was given request %s with no op'):format(vim.inspect(request)))
  local pipe, received, is_done = vim.uv.new_pipe(false), '', false
  local function finish(reply, why)
    assert(reply ~= nil or type(why) == 'string', ('%s ended with neither a reply nor why: %s'):format(request.op, vim.inspect(why)))
    assert(reply == nil or type(reply) == 'table', ('the daemon replied to %s with %s, not an object'):format(request.op, vim.inspect(reply)))
    if is_done then return end
    is_done = true
    if not pipe:is_closing() then pipe:close() end
    vim.schedule(function() on_reply(reply, why) end)
  end
  pipe:connect(link.socket, function(connect_error)
    if connect_error then return finish(nil, ('could not reach the daemon at %s: %s'):format(link.socket, connect_error)) end
    pipe:write(vim.json.encode(request) .. '\n')
    pipe:read_start(function(read_error, chunk)
      if read_error or not chunk then return finish(nil, read_error or 'the daemon closed the connection without a reply') end
      received = received .. chunk
      local line = received:match('^(.-)\n')
      if line then finish(vim.json.decode(line, { luanil = { object = true, array = true } }), nil) end
    end)
  end)
end

--- Records that the daemon gave no reply, as when it stopped: the next tick connects again, which starts one, at
--- once the first time and RETRY_MS later after that, telling the user why.
local function lost(why)
  assert(type(why) == 'string', ('lost was given %s; pass why the daemon gave no reply'):format(vim.inspect(why)))
  state.link, state.failures = nil, state.failures + 1
  if state.failures > 1 then
    tell_error(why)
    state.connect_at = vim.uv.now() + M.RETRY_MS
  end
  assert(state.link == nil and state.failures >= 1, ('lost left link %s after %d failures'):format(vim.inspect(state.link), state.failures))
end

--- Finds the project holding the directory and the socket of its daemon, started when none runs; tells the user why
--- when it cannot, and tries again RETRY_MS later. Outside a git repository there is no project, and nothing is asked.
local function connect(epoch)
  assert(state.cwd ~= nil and not state.connecting, ('connect was called with directory %s while connecting is %s'):format(state.cwd, state.connecting))
  local argv = { 'python3', ROOT .. '/engine/daemon.py', 'connect', state.cwd }
  state.connecting = true
  local ok, started = pcall(vim.system, argv, { text = true }, function(result)
    vim.schedule(function()
      if is_stale(epoch) then return end
      state.connecting = false
      local is_read, link = pcall(vim.json.decode, result.stdout or '')
      local problem = (result.code ~= 0 or not is_read or type(link) ~= 'table')
        and ('%s failed: %s'):format(table.concat(argv, ' '), vim.trim((result.stderr or '') .. (result.stdout or '')))
        or link.error
      if problem then
        tell_error(problem)
        state.connect_at = vim.uv.now() + M.RETRY_MS
      elseif link.socket then
        state.link = link
      else
        state.connect_at = math.huge
      end
    end)
  end)
  if not ok then
    state.connecting, state.connect_at = false, math.huge
    tell_error(('python3 is required to run the overwatch daemon: %s'):format(started))
  end
  assert(state.connecting or state.connect_at > 0, ('connect neither started nor said why: %s'):format(vim.inspect(started)))
end

--- Asks the daemon for every check's report as of now, running each suite with no watch command again.
local function check(epoch)
  assert(state.link ~= nil and not state.asking, ('check was asked with link %s while asking is %s'):format(vim.inspect(state.link), state.asking))
  state.asking, state.saved_at = true, nil
  ask(state.link, { op = 'check' }, function(reply, why)
    if is_stale(epoch) then return end
    state.asking = false
    if not reply then
      state.saved_at = state.saved_at or 0
      return lost(why)
    end
    state.failures, state.checks = 0, state.checks + 1
    if reply.error then tell_error(reply.error) else deliver(reply, true) end
  end)
  assert(state.asking, ('check for epoch %d sent no request'):format(epoch))
end

--- Waits for the daemon's watch commands to publish after the generation last seen, and shows their settled reports.
local function follow(epoch)
  assert(state.link ~= nil and not state.following, ('follow was asked with link %s while following is %s'):format(vim.inspect(state.link), state.following))
  state.following = true
  ask(state.link, { op = 'changed', since = state.generation, wait = FOLLOW_SECONDS }, function(reply, why)
    if is_stale(epoch) then return end
    state.following = false
    if not reply then
      state.generation = 0
      return lost(why)
    end
    state.failures = 0
    if reply.error then
      tell_error(reply.error)
      state.follow_at = vim.uv.now() + M.RETRY_MS
      return
    end
    if not reply.unchanged then deliver(reply, false) end
    state.generation = reply.generation or state.generation
  end)
  assert(state.following, ('follow for epoch %d sent no request'):format(epoch))
end

--- Sends whatever is due: a connect until the daemon is found, a follow while none waits, and a check once saves
--- have gone quiet.
local function tick(epoch)
  if not is_current(epoch) then return end
  local now = vim.uv.now()
  assert(now >= 0, ('the clock reads %d'):format(now))
  if state.link == nil then
    if not state.connecting and now >= state.connect_at then connect(epoch) end
    return
  end
  if not state.following and now >= state.follow_at then follow(epoch) end
  if state.saved_at and not state.asking and now - state.saved_at >= QUIET_MS then check(epoch) end
  assert(state.link == nil or state.following or now < state.follow_at, ('tick for epoch %d left the daemon unfollowed'):format(epoch))
end

--- Starts showing the checks of the project holding cwd (default: the current directory), with a check at once.
function M.start(cwd)
  assert(cwd == nil or type(cwd) == 'string', ('start was given directory %s'):format(vim.inspect(cwd)))
  M.stop()
  state.cwd, state.saved_at = cwd or vim.fn.getcwd(), 0
  local epoch = state.epoch
  state.timer = vim.uv.new_timer()
  state.timer:start(0, TICK_MS, vim.schedule_wrap(function() tick(epoch) end))
  assert(state.link == nil and state.timer ~= nil, ('start for epoch %d kept the last daemon or set no timer'):format(epoch))
end

--- Stops showing the checks: replies still on their way are dropped, and the status line is cleared.
function M.stop()
  state.epoch = state.epoch + 1
  if state.timer then
    state.timer:stop()
    state.timer:close()
  end
  state.timer, state.reports, state.keys, state.error = nil, {}, {}, nil
  state.link, state.connecting, state.connect_at, state.failures = nil, false, 0, 0
  state.following, state.follow_at, state.generation, state.asking, state.saved_at = false, 0, 0, false, nil
  assert(vim.tbl_isempty(state.reports), ('stop left %d reports'):format(vim.tbl_count(state.reports)))
  assert(M.status() == '', ('stop left the status %q'):format(M.status()))
  vim.cmd.redrawstatus()
end

--- Called after a buffer is written: the daemon is asked to check again once saves have gone quiet.
function M.changed()
  if state.timer == nil then return end
  state.saved_at = vim.uv.now()
  assert(state.saved_at >= 0, ('changed read the clock as %d'):format(state.saved_at))
  assert(state.timer ~= nil, ('changed for epoch %d found no timer'):format(state.epoch))
end

return M
