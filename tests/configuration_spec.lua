-- nvim --headless -l tests/configuration_spec.lua
local root = vim.fn.fnamemodify(debug.getinfo(1, 'S').source:sub(2), ':p:h:h')
vim.opt.rtp:prepend(root)
package.path = root .. '/tests/?.lua;' .. package.path
local overwatch = require('overwatch')
local runner = require('runner')
local support = require('support')
local it = runner.it
local eq, project, refusal_of = support.eq, support.project, support.refusal_of

--- A project whose .overwatch.json holds text as it is, with a Cargo.toml when marked.
local function project_with_text(text, marked)
  local dir = project(vim.fn.tempname())
  vim.fn.writefile({ text }, dir .. '/' .. overwatch.OVERRIDE_PATH)
  if marked then vim.fn.writefile({}, dir .. '/Cargo.toml') end
  return dir
end

local SETTINGS_LIST = 'enabled, argv, baseline, summary, failed, env, timeout, settle'
local NOT_A_STRING = '.overwatch.json field \'%s\' must be a string'
local NOT_A_LIST = '.overwatch.json field \'%s\' must be an array of strings'

local CONFIGURATION_ERRORS = {
  { '[]', '%s/.overwatch.json must contain a JSON object', false },
  { '"x"', '%s/.overwatch.json must contain a JSON object', false },
  { 'null', '%s/.overwatch.json must contain a JSON object', false },
  { '[{"enabled": false}]', '%s/.overwatch.json must contain a JSON object', true },
  { '{"name": 5}', NOT_A_STRING:format('name'), true },
  { '{"summary": true}', NOT_A_STRING:format('summary'), true },
  { '{"failed": null}', NOT_A_STRING:format('failed'), true },
  { '{"argv": "cargo"}', NOT_A_LIST:format('argv'), true },
  { '{"argv": ["cargo", 1]}', NOT_A_LIST:format('argv'), true },
  { '{"baseline": {}}', NOT_A_LIST:format('baseline'), true },
  { '{"argv": "cargo"}', NOT_A_LIST:format('argv'), false },
  { '{"baseline": [1], "summary": "x"}', NOT_A_LIST:format('baseline'), false },
  { '{"watchers": {"rust": {"summary": 5}}}', NOT_A_STRING:format('summary'), true },
  { '{"watchers": {"rust": {"baseline": [1]}}}', NOT_A_LIST:format('baseline'), true },
  { '{"enabled": "no"}', '.overwatch.json field \'enabled\' is "no", not a boolean; set it to true or false', true },
  { '{"watchers": "x"}', '.overwatch.json field \'watchers\' is "x", not an object; key it by watchers.json names', true },
  { '{"watchers": []}', '.overwatch.json field \'watchers\' is {}, not an object; key it by watchers.json names', true },
  { '{"watchers": {"rust": 5}}', '.overwatch.json watchers.rust is 5, not an object; give it ' .. SETTINGS_LIST, true },
  { '{"watchers": {"git": 5}}', '.overwatch.json watchers.git is 5, not an object; give it ' .. SETTINGS_LIST, true },
  { '{"watchers": {"rust": {"nope": 1, "also": 2}}}', '.overwatch.json watchers.rust has unknown fields { "also", "nope" }; use ' .. SETTINGS_LIST, true },
  { '{"watchers": {"rust": {"enabled": "yes"}}}', '.overwatch.json watchers.rust.enabled is "yes", not a boolean; set it to true or false', true },
  { '{"watchers": {"rust": {"env": {"A": 1}}}}', '.overwatch.json watchers.rust.env is { A = 1 }; make it an object of string values', true },
  { '{"watchers": {"rust": {"env": ["x"]}}}', '.overwatch.json watchers.rust.env is { "x" }; make it an object of string values', true },
  { '{"watchers": {"rust": {"settle": 0}}}', '.overwatch.json field \'settle\' is 0; give the seconds a watch command must stay inactive to have settled as a positive number', true },
  { '{"settle": "5"}', '.overwatch.json field \'settle\' is "5"; give the seconds a watch command must stay inactive to have settled as a positive number', true },
}

for _, case in ipairs(CONFIGURATION_ERRORS) do
  local text, message, marked = unpack(case)
  it(('%s is refused%s'):format(text, marked and '' or ' in a project with no marker'), function()
    local dir = project_with_text(text, marked)
    eq(refusal_of(dir), message:find('%%s') and message:format(dir) or message)
  end)
end

it('a .overwatch.json that is not valid JSON, is empty, or is a directory is refused with its path', function()
  for _, text in ipairs({ '{', '', '{"enabled": }' }) do
    local dir = project_with_text(text, true)
    local message = refusal_of(dir)
    eq(vim.startswith(message, ('could not read %s/.overwatch.json: '):format(dir)) and vim.endswith(message, '; fix the JSON in it'), true)
  end
  local dir = project(vim.fn.tempname())
  project(dir .. '/' .. overwatch.OVERRIDE_PATH)
  eq(vim.startswith(refusal_of(dir), ('could not read %s/.overwatch.json: '):format(dir)), true)
end)

it('a summary or failure pattern the plugin cannot compile is refused', function()
  local prefix = 'invalid regular expression in .overwatch.json: '
  for _, text in ipairs({ '{"summary": "("}', '{"failed": "[a"}', '{"watchers": {"rust": {"summary": "("}}}', '{"watchers": {"rust": {"failed": "[a"}}}' }) do
    eq(vim.startswith(refusal_of(project_with_text(text, true)), prefix), true)
  end
end)

it('a field that apply_override reads is checked only when a watcher takes it', function()
  eq(overwatch.find_watchers(project_with_text('{"name": 5}', false)), {})
  eq(overwatch.find_watchers(project_with_text('{"argv": ["a"], "summary": 5, "failed": "x"}', false)), {})
  eq(overwatch.find_watchers(project_with_text('{"watchers": {"rust": {"enabled": false, "timeout": "x"}}}', true)), {})
  eq(overwatch.find_watchers(project_with_text('{"enabled": false, "watchers": 5}', true)), {})
end)

it('a settle that is a positive number and a null baseline are accepted', function()
  local settled = overwatch.find_watchers(project_with_text('{"watchers": {"rust": {"settle": 2.5, "enabled": true}}}', true))
  eq(settled[1].baseline, { 'cargo', 'test' })
  local nulled = overwatch.find_watchers(project_with_text('{"watchers": {"rust": {"baseline": null}}}', true))
  eq(nulled[1].baseline, nil)
  eq(overwatch.find_watchers(project_with_text('{"baseline": null, "argv": ["a"], "summary": "x", "failed": "y"}', false))[1].baseline, nil)
end)

it('a check name that holds a NUL is refused with its name', function()
  local message = refusal_of(project_with_text('{"name": "a\\u0000b"}', true))
  eq(message, ('check %s in nil holds a NUL character; remove it from its name in .overwatch.json'):format(vim.inspect('a\0b')))
end)

runner.finish("Neovim configuration specs")
