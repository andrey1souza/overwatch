-- Which watchers a project gets: the table every runtime reads, watchers.json at the repository's root, with the
-- settings .overwatch.json gives them.
local reading = require('overwatch.reading')
local M = {}

M.OVERRIDE_PATH = '.overwatch.json'

-- Patterns are JavaScript regexes, as in .overwatch.json; report.vim_regex translates them. Alternatives of one
-- language are tried in order: the first whose marker, and `requires` if it names one, are present runs.
local ROOT = vim.fn.fnamemodify(debug.getinfo(1, 'S').source:sub(2), ':p:h:h:h')
local TABLE = vim.json.decode(table.concat(vim.fn.readfile(ROOT .. '/watchers.json'), '\n'))
M.WATCHERS = TABLE.watchers

-- A language the project's root lacks is looked for in the directories this many levels down, leaving out hidden
-- ones and these.
local SEARCH_DEPTH = TABLE.search.depth
local SEARCH_SKIP = {}
for _, name in ipairs(TABLE.search.skip) do
  SEARCH_SKIP[name] = true
end

--- The language a watcher runs for: its own, or else its name.
local function language_of(watcher)
  assert(type(watcher) == 'table', ('language_of was given a %s, not a watcher; pass an entry of watchers.json'):format(type(watcher)))
  local language = watcher.language or watcher.name
  assert(type(language) == 'string', ('watcher %s has no language or name; give its watchers.json entry a name'):format(vim.inspect(watcher.marker)))
  return language
end

local SETTINGS = { 'enabled', 'argv', 'baseline', 'summary', 'failed', 'env', 'timeout', 'settle' }
local SETTINGS_LIST = table.concat(SETTINGS, ', ')
local KNOWN_SETTINGS = {}
for _, name in ipairs(SETTINGS) do
  KNOWN_SETTINGS[name] = true
end
local CONFIGURABLE = { 'argv', 'baseline', 'summary', 'failed', 'timeout' }
local PATTERNS = { 'summary', 'result', 'failure', 'failed' }
local SECONDS = { timeout = 'a check may run', settle = 'a watch command must stay inactive to have settled' }
local ENOENT = 2

local INLINE = { newline = ' ', indent = '' }
local FIELD_KINDS = {
  { 'name', 'string' }, { 'summary', 'string' }, { 'failed', 'string' }, { 'argv', 'list' }, { 'baseline', 'list' },
  { 'timeout', 'seconds' }, { 'settle', 'seconds' },
}
local FIELD_MESSAGES = {
  string = '%s field \'%s\' must be a string',
  list = '%s field \'%s\' must be an array of strings',
  seconds = '%s field \'%s\' is %s; give the seconds %s as a positive number',
}

local function is_object(value)
  assert(value ~= nil, 'is_object was given nil; test for an absent field before asking what it is')
  local result = type(value) == 'table' and not vim.islist(value)
  local is_empty_dict = type(value) == 'table' and next(value) == nil and getmetatable(value) ~= nil
  assert(not is_empty_dict or result, 'is_object took the empty JSON object for a list; an empty object is an object')
  return result
end

local function check_fields(fields)
  assert(type(fields) == 'table', ('check_fields was given %s; pass the override or a watchers entry'):format(vim.inspect(fields, INLINE)))
  for _, entry in ipairs(FIELD_KINDS) do
    local field, kind = entry[1], entry[2]
    local value = fields[field]
    local valid = value == nil
      or (kind == 'string' and type(value) == 'string')
      or (kind == 'list' and (value == vim.NIL or (vim.islist(value) and vim.iter(value):all(function(item) return type(item) == 'string' end))))
      or (kind == 'seconds' and type(value) == 'number' and value > 0)
    if not valid then error(FIELD_MESSAGES[kind]:format(M.OVERRIDE_PATH, field, vim.inspect(value, INLINE), SECONDS[field]), 0) end
  end
  assert(fields.name == nil or type(fields.name) == 'string', ('name %s passed check_fields and is not a string'):format(vim.inspect(fields.name, INLINE)))
  assert(fields.timeout == nil or fields.timeout > 0, ('timeout %s passed check_fields and is not positive'):format(vim.inspect(fields.timeout, INLINE)))
end

local function given(fields, field, default)
  assert(type(fields) == 'table' and type(field) == 'string', ('given was asked for %s of %s; pass a table and a field name'):format(vim.inspect(field), vim.inspect(fields, INLINE)))
  local value = fields[field]
  if value == nil then value = default end
  if value == vim.NIL then value = nil end
  assert(value ~= vim.NIL, ('%s is still null; given turns a null into nil'):format(field))
  return value
end

local function check_patterns(watcher)
  assert(type(watcher) == 'table', ('check_patterns was given a %s; pass a watcher'):format(type(watcher)))
  local compiled = 0
  for _, field in ipairs(PATTERNS) do
    if watcher[field] ~= nil then
      local ok, problem = pcall(reading.vim_regex, watcher[field])
      if not ok then error(('invalid regular expression in %s: %s'):format(M.OVERRIDE_PATH, problem), 0) end
      compiled = compiled + 1
    end
  end
  assert(compiled == #vim.tbl_filter(function(field) return watcher[field] ~= nil end, PATTERNS), ('check_patterns compiled %d of the patterns %s has'):format(compiled, vim.inspect(watcher.name)))
end

--- The watcher with the project-wide settings of .overwatch.json, which name, run and judge it in place of its own.
local function apply_override(watcher, override)
  assert(type(override) == 'table', ('apply_override was given a %s override; pass {} for none'):format(type(override)))
  check_fields(override)
  local applied = {
    name = given(override, 'name', watcher.name),
    language = language_of(watcher),
    marker = watcher.marker,
    argv = given(override, 'argv', watcher.argv),
    baseline = given(override, 'baseline', watcher.baseline),
    summary = given(override, 'summary', watcher.summary),
    failed = given(override, 'failed', watcher.failed),
    timeout = given(override, 'timeout', watcher.timeout),
    result = watcher.result,
    failure = watcher.failure,
    dir = watcher.dir,
    env = watcher.env,
  }
  check_patterns(applied)
  assert(applied.name ~= nil and applied.language == language_of(watcher), ('watcher %s lost its name or language %s'):format(vim.inspect(applied.name), applied.language))
  return applied
end

local function settings_of(name, override)
  assert(type(name) == 'string' and type(override) == 'table', ('settings_of was given %s and %s; pass a watchers.json name and what read_override returned'):format(vim.inspect(name), vim.inspect(override, INLINE)))
  local entries = override.watchers
  if entries == nil then return {} end
  if not is_object(entries) then
    error(('%s field \'watchers\' is %s, not an object; key it by watchers.json names'):format(M.OVERRIDE_PATH, vim.inspect(entries, INLINE)), 0)
  end
  local settings = entries[name]
  if settings == nil then return {} end
  if not is_object(settings) then
    error(('%s watchers.%s is %s, not an object; give it %s'):format(M.OVERRIDE_PATH, name, vim.inspect(settings, INLINE), SETTINGS_LIST), 0)
  end
  local unknown = vim.tbl_filter(function(field) return not KNOWN_SETTINGS[field] end, vim.tbl_keys(settings))
  table.sort(unknown)
  if #unknown > 0 then
    error(('%s watchers.%s has unknown fields %s; use %s'):format(M.OVERRIDE_PATH, name, vim.inspect(unknown, INLINE), SETTINGS_LIST), 0)
  end
  if settings.enabled ~= nil and type(settings.enabled) ~= 'boolean' then
    error(('%s watchers.%s.enabled is %s, not a boolean; set it to true or false'):format(M.OVERRIDE_PATH, name, vim.inspect(settings.enabled, INLINE)), 0)
  end
  local env = settings.env
  if env ~= nil and not (is_object(env) and vim.iter(vim.tbl_values(env)):all(function(value) return type(value) == 'string' end)) then
    error(('%s watchers.%s.env is %s; make it an object of string values'):format(M.OVERRIDE_PATH, name, vim.inspect(env, INLINE)), 0)
  end
  assert(vim.iter(vim.tbl_keys(settings)):all(function(field) return KNOWN_SETTINGS[field] end), ('settings_of accepted %s for %s; refuse fields outside SETTINGS'):format(vim.inspect(vim.tbl_keys(settings)), name))
  return settings
end

--- The watcher with the settings .overwatch.json gives its watchers.json name under `watchers`, its env merged over
--- the entry's; nil when they turn it off. A sub-project's watcher takes its entry's settings.
local function configure(watcher, override)
  assert(type(override) == 'table', ('configure was given a %s override; pass {} for none'):format(type(override)))
  local settings = settings_of(watcher.name, override)
  if settings.enabled == false then return nil end
  check_fields(settings)
  local configured = vim.tbl_extend('force', {}, watcher)
  for _, field in ipairs(CONFIGURABLE) do
    configured[field] = given(settings, field, watcher[field])
  end
  if settings.env ~= nil then configured.env = vim.tbl_extend('force', watcher.env or {}, settings.env) end
  check_patterns(configured)
  assert(configured.name == watcher.name and configured.marker == watcher.marker, ('configuring %s renamed it %s or moved its marker; settings change only how it runs'):format(watcher.name, configured.name))
  return configured
end

--- The first of a language's alternatives whose marker is in dir and whose tool, if it needs one, is on PATH.
local function first_present(alternatives, dir)
  assert(vim.startswith(dir, '/'), ('first_present was given %s; pass an absolute directory'):format(dir))
  for _, watcher in ipairs(alternatives) do
    assert(type(watcher.marker) == 'string', ('watcher %s has no marker; give its watchers.json entry one'):format(watcher.name))
    if vim.uv.fs_stat(dir .. '/' .. watcher.marker) and (watcher.requires == nil or vim.fn.executable(watcher.requires) == 1) then
      return watcher
    end
  end
  return nil
end

--- The directories SEARCH_DEPTH levels down, relative to cwd, nearest and then alphabetically first.
local function find_subprojects(cwd)
  assert(vim.startswith(cwd, '/'), ('find_subprojects was given %s; pass the project\'s absolute directory'):format(cwd))
  local found, parents = {}, { '' }
  for depth = 1, SEARCH_DEPTH do
    local level = {}
    for _, parent in ipairs(parents) do
      for name, kind in vim.fs.dir(parent == '' and cwd or (cwd .. '/' .. parent)) do
        if kind == 'directory' and not vim.startswith(name, '.') and not SEARCH_SKIP[name] then
          level[#level + 1] = parent == '' and name or (parent .. '/' .. name)
        end
      end
    end
    table.sort(level)
    for _, dir in ipairs(level) do
      assert(select(2, dir:gsub('/', '')) == depth - 1, ('%s was found at depth %d; each level must go one directory down'):format(dir, depth))
    end
    vim.list_extend(found, level)
    parents = level
  end
  return found
end

--- The project's .overwatch.json, or {} when it has none; one that cannot be read or is not a JSON object is refused.
local function read_override(cwd)
  assert(vim.startswith(cwd, '/'), ('read_override was given %s; pass the project\'s absolute directory'):format(cwd))
  local path = cwd .. '/' .. M.OVERRIDE_PATH
  local file, problem, code = io.open(path)
  if not file and code == ENOENT then return {} end
  local text, read_problem = nil, problem
  if file then
    text, read_problem = file:read('*a')
    file:close()
  end
  local ok, override = false, read_problem
  if text then ok, override = pcall(vim.json.decode, text) end
  if not ok then error(('could not read %s: %s; fix the JSON in it'):format(path, override), 0) end
  if not is_object(override) then error(('%s must contain a JSON object'):format(path), 0) end
  assert(type(override) == 'table', ('%s/%s read as a %s, not a table'):format(cwd, M.OVERRIDE_PATH, type(override)))
  return override
end

--- The watchers.json entries for language, in order, with the override's settings; the ones it turns off left out.
local function alternatives_of(language, override)
  local alternatives = {}
  for _, each in ipairs(M.WATCHERS) do
    local configured = language_of(each) == language and configure(each, override) or nil
    if configured then alternatives[#alternatives + 1] = configured end
  end
  assert(#alternatives <= #M.WATCHERS, ('%s has %d alternatives among %d watchers'):format(language, #alternatives, #M.WATCHERS))
  assert(vim.iter(alternatives):all(function(each) return language_of(each) == language end), ('an alternative for %s runs another language'):format(language))
  return alternatives
end

--- The language's watcher in each sub-project whose directory has it, one not inside another that does, each named
--- and run from its directory.
local function in_subprojects(alternatives, language, subprojects, cwd)
  local found, claimed = {}, {}
  for _, dir in ipairs(subprojects) do
    local is_inside = vim.iter(claimed):any(function(parent) return vim.startswith(dir, parent .. '/') end)
    local present = not is_inside and first_present(alternatives, cwd .. '/' .. dir)
    if present then
      claimed[#claimed + 1] = dir
      found[#found + 1] = vim.tbl_extend('force', present, { language = language, name = present.name .. ' ' .. dir, dir = dir })
    end
  end
  assert(#found == #claimed, ('%d %s watchers for %d sub-projects'):format(#found, language, #claimed))
  assert(vim.iter(found):all(function(each) return each.dir ~= nil end), ('a %s sub-project watcher has no directory to run in'):format(language))
  return found
end

--- The watcher .overwatch.json is alone, when it gives a command, a summary and a failure pattern; else none.
local function project_watchers(override)
  check_fields({ argv = override.argv, baseline = override.baseline })
  local argv, baseline = given(override, 'argv'), given(override, 'baseline')
  local has_command = argv ~= nil or (baseline ~= nil and #baseline > 0)
  if not has_command or type(override.summary) ~= 'string' or type(override.failed) ~= 'string' then return {} end
  local watchers = { apply_override({ name = 'project', language = 'project', marker = M.OVERRIDE_PATH }, override) }
  assert(watchers[1].summary == override.summary, ('the project watcher reads %s, not %s'):format(watchers[1].summary, override.summary))
  assert(watchers[1].argv ~= nil or watchers[1].baseline ~= nil, 'the project watcher has no command; give .overwatch.json argv or baseline')
  return watchers
end

local function check_found(found, override)
  assert(type(found) == 'table' and type(override) == 'table', ('check_found was given %s and %s; pass the watchers found and the override'):format(type(found), type(override)))
  for _, checker in ipairs(TABLE.checkers) do
    configure(checker, override)
  end
  for _, watcher in ipairs(found) do
    local name, dir = watcher.name, watcher.dir
    if name:find('\0', 1, true) or (dir or ''):find('\0', 1, true) then
      error(('check %s in %s holds a NUL character; remove it from its name in %s'):format(vim.inspect(name, INLINE), vim.inspect(dir, INLINE), M.OVERRIDE_PATH), 0)
    end
  end
  assert(vim.iter(found):all(function(each) return not each.name:find('\0', 1, true) end), ('%d watchers passed check_found, one with a NUL in its name'):format(#found))
end

--- The project's watchers, one for each language it has, or else for each sub-project that has it, one not inside
--- another that does; empty when it has none or its override turns overwatch off. The override applies to the first
--- watcher found, and is the watcher when none is.
function M.find_watchers(cwd)
  local override = read_override(cwd)
  if override.enabled == false then return {} end
  if override.enabled ~= nil and type(override.enabled) ~= 'boolean' then
    error(('%s field \'enabled\' is %s, not a boolean; set it to true or false'):format(M.OVERRIDE_PATH, vim.inspect(override.enabled, INLINE)), 0)
  end
  local found, languages, subprojects = {}, {}, nil
  for _, watcher in ipairs(M.WATCHERS) do
    local language = language_of(watcher)
    if not languages[language] then
      languages[language] = true
      local alternatives = alternatives_of(language, override)
      local at_root = first_present(alternatives, cwd)
      subprojects = subprojects or (not at_root and find_subprojects(cwd)) or nil
      for _, each in ipairs(at_root and { at_root } or in_subprojects(alternatives, language, subprojects, cwd)) do
        found[#found + 1] = apply_override(each, #found == 0 and override or {})
      end
    end
  end
  assert(vim.iter(found):all(function(each) return each.name ~= nil end), ('a watcher found in %s has no name'):format(cwd))
  if #found == 0 then
    found = project_watchers(override)
    assert(#found <= 1, ('%s gave %d project watchers; .overwatch.json makes at most one'):format(cwd, #found))
  end
  check_found(found, override)
  return found
end

return M
