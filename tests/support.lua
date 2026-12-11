-- Helpers the Neovim specs share.
local overwatch = require('overwatch')

local M = {}

--- Raises, naming the two values, unless actual and expected are deeply equal.
function M.eq(actual, expected)
  if not vim.deep_equal(actual, expected) then error(('expected %s, got %s'):format(vim.inspect(expected), vim.inspect(actual)), 2) end
end

--- Makes dir, a path from vim.fn.tempname, a project with override as its .overwatch.json, and returns it.
function M.project(dir, override)
  vim.fn.mkdir(dir, 'p')
  if override then vim.fn.writefile({ vim.json.encode(override) }, dir .. '/.overwatch.json') end
  return dir
end

--- The message find_watchers raises for dir; fails when it raises none.
function M.refusal_of(dir)
  local ok, message = pcall(overwatch.find_watchers, dir)
  M.eq(ok, false)
  return message
end

return M
