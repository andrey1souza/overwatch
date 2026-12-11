-- Stands in for the parts of Neovim that start processes, time builds and notify, so a spec can replay a trace
-- through overwatch's real callbacks one event at a time.
local M = { children = {}, timers = {}, notices = {}, starts = {}, now = 0, cpu_seconds = 0 }

-- The pids of the watch command and of the compiler below it in the process table the fake gives.
local WATCH_PID = 100
local COMPILER_PID = 101
local SECONDS_PER_MINUTE = 60

-- A timer due within this long is one the editor waits for of itself; a check's default timeout is further off.
local FLUSH_HORIZON_MS = 120000

local real = { system = vim.system, new_timer = vim.uv.new_timer, now = vim.uv.now, schedule = vim.schedule, schedule_wrap = vim.schedule_wrap, notify = vim.notify }

--- Forgets the children, timers, notices, starts and time of the last replay.
function M.reset()
  M.children, M.timers, M.notices, M.starts, M.now, M.cpu_seconds = {}, {}, {}, {}, 0, 0
  assert(vim.tbl_isempty(M.children) and vim.tbl_isempty(M.timers), ('reset left children %s and %d timers of the last replay'):format(vim.inspect(vim.tbl_keys(M.children)), #M.timers))
  assert(#M.notices == 0 and vim.tbl_isempty(M.starts), ('reset left %d notices and starts %s'):format(#M.notices, vim.inspect(M.starts)))
end

--- Replaces process starts, timers, the clock, scheduling and notices with fakes: a child is kept by its program's
--- name with how often it started and the signal it was killed with, a timer keeps its callback until the spec runs
--- it, the clock reads M.now, and scheduled work runs at once.
function M.install()
  assert(vim.system == real.system, 'the fake editor is already installed; restore it first')
  vim.schedule = function(fn) fn() end
  vim.schedule_wrap = function(fn) return fn end
  vim.notify = function(text) M.notices[#M.notices + 1] = text end
  vim.system = function(argv, options, exit)
    if argv[1] == 'ps' then
      exit({ code = 0, stdout = M.process_table(), stderr = '' })
      return { pid = 1 }
    end
    local child = { output = options.stdout, exit = exit, ended = false }
    M.children[argv[1]] = child
    M.starts[argv[1]] = (M.starts[argv[1]] or 0) + 1
    return { pid = WATCH_PID, kill = function(_, signal) child.killed = signal end }
  end
  vim.uv.new_timer = function()
    local timer = {
      start = function(self, delay, every, fn) self.callback, self.fn, self.every, self.due = fn, fn, every, M.now + delay end,
      stop = function(self) self.callback, self.fn, self.every = nil, nil, 0 end,
      close = function(self) self.callback = nil end,
      is_closing = function() return false end,
    }
    M.timers[#M.timers + 1] = timer
    return timer
  end
  vim.uv.now = function() return M.now end
  assert(vim.system ~= real.system and vim.uv.new_timer ~= real.new_timer, 'the fake editor did not replace vim.system and vim.uv.new_timer')
end

--- Runs the callback of every timer due within horizon_ms, FLUSH_HORIZON_MS unless given, until none is left, as the
--- editor would once each delay passed.
function M.flush(horizon_ms)
  horizon_ms = horizon_ms or FLUSH_HORIZON_MS
  for _ = 1, 20 do
    local ran = 0
    for _, timer in ipairs(M.timers) do
      if timer.callback and (timer.every or 0) == 0 and timer.due - M.now <= horizon_ms then
        local fn = timer.callback
        timer.callback = nil
        fn()
        ran = ran + 1
      end
    end
    if ran == 0 then return end
  end
  assert(false, ('editor callbacks did not quiesce after 20 rounds of %d timers'):format(#M.timers))
end

--- What ps prints for the watch command and the compiler below it, which has used as much CPU as the spec gave it.
function M.process_table()
  local minutes = math.floor(M.cpu_seconds / SECONDS_PER_MINUTE)
  local seconds = M.cpu_seconds % SECONDS_PER_MINUTE
  local table_text = ('1 0 0:00.00\n%d 1 0:00.00\n%d %d %d:%05.2f\n'):format(WATCH_PID, COMPILER_PID, WATCH_PID, minutes, seconds)
  assert(table_text:find(tostring(WATCH_PID), 1, true) ~= nil, 'the fake process table lacks the watch command')
  return table_text
end

--- Runs the sampler of a watch command once, as its repeating timer would each time its period passed.
function M.sample()
  local ran = 0
  for _, timer in ipairs(M.timers) do
    if timer.fn and (timer.every or 0) > 0 then
      timer.fn()
      ran = ran + 1
    end
  end
  assert(ran == 1, ('the replay sampled %d watch commands; it runs one'):format(ran))
end

--- Puts the real process starts, timers, scheduling and notices back.
function M.restore()
  vim.system, vim.uv.new_timer, vim.uv.now, vim.schedule, vim.schedule_wrap, vim.notify = real.system, real.new_timer, real.now, real.schedule, real.schedule_wrap, real.notify
  assert(vim.system == real.system and vim.uv.new_timer == real.new_timer, 'restore left the fake vim.system or timer in place')
  assert(vim.notify == real.notify and vim.uv.now == real.now, 'restore left the fake vim.notify or clock in place')
end

return M
