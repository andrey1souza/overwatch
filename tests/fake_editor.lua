-- Stands in for the parts of Neovim that start processes, time builds and notify, so a spec can replay a trace
-- through overwatch's real callbacks one event at a time.
local M = { children = {}, timers = {}, notices = {}, starts = {}, now = 0 }

local real = { system = vim.system, new_timer = vim.uv.new_timer, now = vim.uv.now, schedule = vim.schedule, schedule_wrap = vim.schedule_wrap, notify = vim.notify }

--- Forgets the children, timers, notices, starts and time of the last replay.
function M.reset()
  M.children, M.timers, M.notices, M.starts, M.now = {}, {}, {}, {}, 0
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
    local child = { output = options.stdout, exit = exit, ended = false }
    M.children[argv[1]] = child
    M.starts[argv[1]] = (M.starts[argv[1]] or 0) + 1
    return { kill = function(_, signal) child.killed = signal end }
  end
  vim.uv.new_timer = function()
    local timer = {
      start = function(self, _, _, fn) self.callback = fn end,
      stop = function(self) self.callback = nil end,
      close = function(self) self.callback = nil end,
      is_closing = function() return false end,
    }
    M.timers[#M.timers + 1] = timer
    return timer
  end
  vim.uv.now = function() return M.now end
  assert(vim.system ~= real.system and vim.uv.new_timer ~= real.new_timer, 'the fake editor did not replace vim.system and vim.uv.new_timer')
end

--- Runs every timer's callback until none is left, as the editor would once each delay passed.
function M.flush()
  for _ = 1, 20 do
    local ran = 0
    for _, timer in ipairs(M.timers) do
      if timer.callback then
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

--- Puts the real process starts, timers, scheduling and notices back.
function M.restore()
  vim.system, vim.uv.new_timer, vim.uv.now, vim.schedule, vim.schedule_wrap, vim.notify = real.system, real.new_timer, real.now, real.schedule, real.schedule_wrap, real.notify
  assert(vim.system == real.system and vim.uv.new_timer == real.new_timer, 'restore left the fake vim.system or timer in place')
  assert(vim.notify == real.notify and vim.uv.now == real.now, 'restore left the fake vim.notify or clock in place')
end

return M
