-- Reads a watch command's work from `ps`: the CPU time of the processes below it, and whether any gained enough
-- between two samples to show a run began.
local M = {}

-- How often the watch command's process tree is read for work.
M.SAMPLE_MS = 1000

-- The CPU seconds a process must gain between two samples to count as work, so a banner's few milliseconds do not.
M.WORK_SECONDS = 0.25

M.PROCESS_TABLE = { 'ps', '-A', '-o', 'pid=,ppid=,time=' }

local SECONDS_PER_MINUTE = 60
local SECONDS_PER_DAY = 86400

--- The number a part of a ps CPU time gives, such as 05.50 or 09.
local function part_value(part, time)
  local whole, fraction = part:match('^(%d+)%.?(%d*)$')
  assert(whole ~= nil, ('ps gave CPU time %s, whose part %s is no number'):format(time, part))
  local value = tonumber(whole, 10) + (fraction == '' and 0 or tonumber(fraction, 10) / 10 ^ #fraction)
  assert(value >= 0, ('ps gave CPU time %s, whose part %s is %s; it is at least zero'):format(time, part, value))
  return value
end

--- The CPU seconds a ps time such as 1:05.50, 00:09:59 or 1-02:03:04 gives.
local function cpu_seconds_of(time)
  assert(type(time) == 'string' and time ~= '', ('ps gave CPU time %s; read its time column'):format(vim.inspect(time)))
  local days, clock = time:match('^(%d+)%-(.+)$')
  local clock_seconds = 0
  for part in (clock or time):gmatch('[^:]+') do clock_seconds = clock_seconds * SECONDS_PER_MINUTE + part_value(part, time) end
  local seconds = (days and tonumber(days, 10) or 0) * SECONDS_PER_DAY + clock_seconds
  assert(seconds >= clock_seconds, ('ps gave CPU time %s of %s seconds; it is at least zero'):format(time, seconds))
  return seconds
end

--- The CPU seconds of each process at or below root in a `ps -o pid=,ppid=,time=` table, by pid.
function M.cpu_of_tree(table_text, root)
  assert(type(table_text) == 'string', ('the process table is %s, not text'):format(type(table_text)))
  assert(type(root) == 'number' and root > 0, ('the tree of pid %s was asked for; give the positive pid of the watch command'):format(vim.inspect(root)))
  local rows, included = {}, { [root] = true }
  for line in table_text:gmatch('[^\n]+') do
    local pid, parent, time = line:match('^%s*(%d+)%s+(%d+)%s+(%S+)%s*$')
    if pid then rows[#rows + 1] = { pid = tonumber(pid, 10), parent = tonumber(parent, 10), seconds = cpu_seconds_of(time) } end
  end
  local grew = true
  while grew do
    grew = false
    for _, row in ipairs(rows) do
      if not included[row.pid] and included[row.parent] then
        included[row.pid] = true
        grew = true
      end
    end
  end
  local tree = {}
  for _, row in ipairs(rows) do
    if included[row.pid] then tree[row.pid] = row.seconds end
  end
  assert(vim.tbl_count(tree) <= #rows, ('the tree of %d holds more processes than the table'):format(root))
  return tree
end

--- Whether any process in after gained WORK_SECONDS of CPU since before; one new since before counts all its time.
function M.did_work(before, after)
  assert(type(before) == 'table' and type(after) == 'table', ('did_work compares two readings of a process tree, not %s and %s'):format(type(before), type(after)))
  for pid, seconds in pairs(after) do
    if seconds - (before[pid] or 0) >= M.WORK_SECONDS then return true end
  end
  assert(next(after) == nil or vim.tbl_count(after) > 0, ('a tree of %s processes did no work'):format(vim.tbl_count(after)))
  return false
end

return M
