-- A git project for a spec to point the Neovim client at, checked by a real overwatch daemon. Its checks are fake
-- commands on PATH that print what the spec last wrote for them, so a spec decides each result.
local M = {}

local BUILD_FAILING = "error: '%s' failed:\nBuild Summary: 2/3 steps succeeded (1 failed)\n"
local BUILD_PASSING = 'Build Summary: 3/3 steps succeeded\n'

--- Writes text to path in one step, as one file a fake command prints or the project holds: a fake command that
--- reads it while the spec writes it sees the old text or the new, never the empty file a truncating write leaves.
local function write(path, text)
  assert(type(path) == 'string' and path ~= '', ('write was given path %s'):format(vim.inspect(path)))
  assert(type(text) == 'string', ('write was given %s for %s, not text'):format(type(text), path))
  vim.fn.writefile(vim.split(text, '\n', { plain = true }), path .. '.next', 'b')
  local renamed, problem = vim.uv.fs_rename(path .. '.next', path)
  assert(renamed, ('could not move %s.next over %s: %s'):format(path, path, tostring(problem)))
end

--- Puts an executable shell script named name in bin that prints the file output.
local function command(bin, name, output)
  assert(vim.fn.isdirectory(bin) == 1, ('%s is not a directory to hold %s'):format(bin, name))
  write(bin .. '/' .. name, ('#!/bin/sh\ncat %s\n'):format(vim.fn.shellescape(output)))
  vim.fn.setfperm(bin .. '/' .. name, 'rwxr-xr-x')
  assert(vim.fn.executable(bin .. '/' .. name) == 1, ('%s/%s is not executable'):format(bin, name))
end

--- A new project and data directory under a short temporary path, since a Unix socket's path is limited to about a
--- hundred bytes. override is its .overwatch.json; is_git makes it a git repository. PATH holds only the fake
--- commands, python3 and the system's, and PLUGIN_DATA names the data directory, for the client and its daemon.
function M.new(override, is_git)
  assert(type(override) == 'table', ('new was given override %s'):format(vim.inspect(override)))
  local root = vim.trim(vim.fn.system({ 'mktemp', '-d', '/tmp/ownvim.XXXXXX' }))
  local project = { root = root, dir = root .. '/project', bin = root .. '/bin', data = root .. '/data' }
  for _, dir in ipairs({ project.dir, project.bin, project.data }) do vim.fn.mkdir(dir, 'p') end
  if is_git ~= false then vim.fn.system({ 'git', 'init', '-q', project.dir }) end
  write(project.dir .. '/.overwatch.json', vim.json.encode(override))
  local python = vim.trim(vim.fn.system({ 'python3', '-c', 'import sys; print(sys.executable)' }))
  vim.uv.fs_symlink(python, project.bin .. '/python3')
  command(project.bin, 'zig', root .. '/zig')
  command(project.bin, 'zanity', root .. '/zanity')
  project.saved = { PATH = vim.env.PATH, PLUGIN_DATA = vim.env.PLUGIN_DATA }
  vim.env.PATH, vim.env.PLUGIN_DATA = project.bin .. ':/usr/bin:/bin', project.data
  assert(vim.fn.isdirectory(project.dir) == 1, ('the project %s was not made'):format(project.dir))
  return setmetatable(project, { __index = M })
end

--- What zanity check . --watch --json prints for a run with one warning, and for a clean run.
local ZANITY_WARNING = '{"findings":[{"path":"build.zig","line":1,"column":1,"severity":"warning","rule":"dead-symbol","message":"Nothing refers to this.","id":"0000000000000000000000000000000000000000000000000000000000000000"}],"totals":{"errors":0,"warnings":1,"files":1,"flagged":1,"skipped":0,"elapsed_ms":1}}\n'
local ZANITY_CLEAN = '{"findings":[],"totals":{"errors":0,"warnings":0,"files":1,"flagged":0,"skipped":0,"elapsed_ms":1}}\n'

--- Sets what the fake zig and zanity print next: zig fails naming each of primary, zanity warns when secondary has
--- any, and writes build.zig, which marks the project as zig's, changed as the edit they check would change it.
function M:set(primary, secondary)
  assert(type(primary) == 'table' and type(secondary) == 'table', ('set was given %s and %s'):format(vim.inspect(primary), vim.inspect(secondary)))
  local failing = vim.tbl_map(function(name) return BUILD_FAILING:format(name) end, primary)
  write(self.root .. '/zig', #primary > 0 and table.concat(failing) or BUILD_PASSING)
  write(self.root .. '/zanity', #secondary > 0 and ZANITY_WARNING or ZANITY_CLEAN)
  self.version = (self.version or 0) + 1
  write(self.dir .. '/build.zig', 'version ' .. self.version)
  assert(self.version >= 1, ('set counted version %d'):format(self.version))
end

--- Writes text to the file name in the project, for a check that reads it.
function M:file(name, text)
  assert(not name:find('/', 1, true), ('file was given %s; name a file at the project root'):format(name))
  write(self.dir .. '/' .. name, text)
  assert(vim.fn.filereadable(self.dir .. '/' .. name) == 1, ('%s was not written'):format(name))
end

--- Removes the file name from the project, for a check that marks it.
function M:remove_file(name)
  assert(not name:find('/', 1, true), ('remove_file was given %s; name a file at the project root'):format(name))
  vim.fn.delete(self.dir .. '/' .. name)
  assert(vim.fn.filereadable(self.dir .. '/' .. name) == 0, ('%s is still there'):format(name))
end

--- The process id of the project's daemon, from the lock it holds; nil when none has started.
function M:daemon_pid()
  local locks = vim.fn.glob(self.data .. '/daemon-*.lock', false, true)
  assert(#locks <= 1, ('%d daemons hold locks in %s'):format(#locks, self.data))
  local pid = #locks == 1 and tonumber((vim.fn.readfile(locks[1])[1] or ''), 10) or nil
  assert(pid == nil or pid > 0, ('the lock names process %s'):format(vim.inspect(pid)))
  return pid
end

--- Asks the project's daemon request over its socket, as another client would, and gives its reply.
function M:ask(request)
  local sockets = vim.fn.glob(self.data .. '/daemon-*.sock', false, true)
  assert(#sockets == 1, ('%d daemon sockets in %s; ask once one daemon runs'):format(#sockets, self.data))
  local script = 'import socket, sys; s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); '
    .. 's.sendall(sys.argv[2].encode() + b"\\n"); print(s.makefile().readline())'
  local reply = vim.json.decode(vim.fn.system({ 'python3', '-c', script, sockets[1], vim.json.encode(request) }))
  assert(type(reply) == 'table', ('the daemon replied %s to %s'):format(vim.inspect(reply), vim.json.encode(request)))
  return reply
end

--- Stops the project's daemon, as one that ran out of clients does, and waits until its socket is gone.
function M:stop_daemon()
  local pid = self:daemon_pid()
  assert(pid ~= nil, ('no daemon runs for %s'):format(self.dir))
  vim.uv.kill(pid, 'sigterm')
  local gone = vim.wait(5000, function() return #vim.fn.glob(self.data .. '/daemon-*.sock', false, true) == 0 end, 20)
  assert(gone, ('the daemon %d for %s kept its socket'):format(pid, self.dir))
end

--- Stops the daemon if one runs, puts PATH and PLUGIN_DATA back, and removes the project.
function M:remove()
  if self:daemon_pid() and #vim.fn.glob(self.data .. '/daemon-*.sock', false, true) > 0 then self:stop_daemon() end
  vim.env.PATH, vim.env.PLUGIN_DATA = self.saved.PATH, self.saved.PLUGIN_DATA
  vim.fn.delete(self.root, 'rf')
  assert(vim.fn.isdirectory(self.root) == 0, ('%s was not removed'):format(self.root))
end

--- Records each notice the editor gives in M.notices instead of showing it, from now on.
function M.listen()
  M.notices = {}
  vim.notify = function(text) M.notices[#M.notices + 1] = text end
  assert(#M.notices == 0, ('listen began with %d notices'):format(#M.notices))
  assert(vim.notify ~= nil, 'listen left no vim.notify')
end

--- The notices recorded since listen that contain text.
function M.told(text)
  assert(type(text) == 'string' and text ~= '', ('told was given %s; pass text a notice holds'):format(vim.inspect(text)))
  local found = vim.tbl_filter(function(notice) return notice:find(text, 1, true) ~= nil end, M.notices)
  assert(#found <= #M.notices, ('found %d of %d notices'):format(#found, #M.notices))
  return found
end

--- Waits up to five seconds for condition, running the editor's loop meanwhile; raises with what describe says
--- when it never holds.
function M.until_true(condition, describe)
  assert(type(condition) == 'function', 'until_true was given no condition')
  local ok = vim.wait(5000, condition, 20)
  assert(ok, 'timed out waiting: ' .. describe())
end

return M
