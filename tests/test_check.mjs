/**
 * The shared checker of the in-process integrations hands each event to the project's watcher daemon, which
 * answers it, so no event starts the engine.
 *
 * Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
 */
import assert from "node:assert/strict"
import test from "node:test"
import { execFileSync } from "node:child_process"
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync } from "node:fs"
import { join } from "node:path"
import { daemonCheck, serialChecker } from "../engine/check.js"
import { stopDaemons } from "./fixtures/daemons.mjs"

/**
 * A git project whose only watcher is a full suite that writes the process id of whatever started it to parent, and
 * the OVERWATCH_INJECTED its environment holds to injected, and passes, and a short private data directory, since the daemon's Unix socket lives in it. Both go when t ends, after
 * the daemons serving the data directory stop.
 */
function project(t) {
  const root = realpathSync(mkdtempSync(join("/tmp", "ow-check-")))
  const directory = join(root, "project"), data = join(root, "data"), parent = join(root, "parent.pid"), injected = join(root, "injected")
  execFileSync("git", ["init", "-q", directory])
  mkdirSync(data, { mode: 0o700 })
  const suite = `import os\nopen(${JSON.stringify(parent)}, "w").write(str(os.getppid()))\n`
    + `open(${JSON.stringify(injected)}, "w").write(os.environ.get("OVERWATCH_INJECTED", ""))\nprint("RESULT: PASS", flush=True)\n`
  writeFileSync(join(directory, ".overwatch.json"), JSON.stringify({
    name: "fixture", baseline: ["python3", "-c", suite], summary: "^RESULT:.*$", failed: "FAIL",
    watchers: { zanity: { enabled: false }, git: { enabled: false } },
  }))
  const saved = process.env.PLUGIN_DATA
  process.env.PLUGIN_DATA = data
  t.after(async () => {
    if (saved === undefined) delete process.env.PLUGIN_DATA
    else process.env.PLUGIN_DATA = saved
    if (readdirSync(data).some(name => name.endsWith(".lock"))) await stopDaemons(data)
    rmSync(root, { recursive: true, force: true })
  })
  assert(existsSync(join(directory, ".git")), `git init made no repository in ${directory}`)
  assert(readdirSync(data).length === 0, `data directory ${data} does not start empty`)
  return { root, directory, data, parent, injected }
}

/** The process id of whatever started the project's suite, which wrote it to parent when it ran. */
function checkParent(parent) {
  assert(existsSync(parent), `the suite never wrote ${parent}; no check ran`)
  const pid = Number(readFileSync(parent, "utf8"))
  assert(pid > 0, `${parent} names no process`)
  return pid
}

/** The OVERWATCH_INJECTED the project's suite found in its environment, which it wrote to injected when it ran. */
function suiteSaw(injected) {
  assert(existsSync(injected), `the suite never wrote ${injected}; no check ran`)
  const seen = readFileSync(injected, "utf8")
  assert(!seen.includes("\n"), `${injected} holds ${JSON.stringify(seen)}, more than the one value the suite writes`)
  return seen
}

/** Makes the project's .overwatch.json something no JSON reader can read, as a half-saved edit would. */
function breakOverride(directory) {
  const override = join(directory, ".overwatch.json")
  writeFileSync(override, "not json")
  assert.equal(readFileSync(override, "utf8"), "not json", `${override} was not replaced`)
}

/** The process id the daemon serving data wrote into the lock it holds. */
function daemonPid(data) {
  const locks = readdirSync(data).filter(name => /^daemon-.*\.lock$/.test(name))
  assert.equal(locks.length, 1, `data directory ${data} holds locks ${locks}; one project's checks start one daemon`)
  const pid = Number(readFileSync(join(data, locks[0]), "utf8").trim())
  assert(pid > 0, `the lock ${locks[0]} names no daemon`)
  return pid
}

test("the checker hands each event to the project's daemon, which runs its checks", async t => {
  const { directory, data, parent } = project(t)
  const output = await serialChecker()({ hook_event_name: "SessionStart", session_id: "s1", cwd: directory })
  assert.equal(output.systemMessage, undefined)
  assert.equal(checkParent(parent), daemonPid(data))
  assert.notEqual(daemonPid(data), process.pid)
})

test("a check given its own data directory and environment starts its daemon with them, not the process's", async t => {
  // Its own temporary directory, whose daemon stops before project's cleanup takes the project away.
  const own = realpathSync(mkdtempSync(join("/tmp", "ow-own-")))
  t.after(async () => {
    await stopDaemons(own)
    rmSync(own, { recursive: true, force: true })
  })
  const { directory, data, injected } = project(t)
  assert.equal(process.env.OVERWATCH_INJECTED, undefined, "the test's own environment must not hold the variable it injects")
  const check = serialChecker(daemonCheck({ data: own, env: { ...process.env, OVERWATCH_INJECTED: "given" } }))
  const output = await check({ hook_event_name: "SessionStart", session_id: "s1", cwd: directory })
  assert.equal(output.systemMessage, undefined)
  assert.equal(suiteSaw(injected), "given", "the daemon's suite ran without the environment the check was given")
  assert(daemonPid(own) > 0, `no daemon holds a lock in the data directory ${own} the check was given`)
  assert.deepEqual(readdirSync(data), [], `the daemon used PLUGIN_DATA ${data} instead of the data directory it was given`)
})

test("an event from outside any git repository gets no answer and starts no daemon", async t => {
  const { root, data } = project(t)
  const output = await serialChecker()({ hook_event_name: "SessionStart", session_id: "s1", cwd: root })
  assert.deepEqual(output, {})
  assert.deepEqual(readdirSync(data), [])
})

test("a project whose override cannot be read is told why by its daemon", async t => {
  const { directory, data } = project(t)
  breakOverride(directory)
  const output = await serialChecker()({ hook_event_name: "SessionStart", session_id: "s1", cwd: directory })
  assert.match(output.systemMessage, /^overwatch: .*\.overwatch\.json/)
  assert(daemonPid(data) > 0, `the broken project's event went to no daemon serving ${data}`)
})
